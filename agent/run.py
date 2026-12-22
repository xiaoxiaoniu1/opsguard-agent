"""Task-scoped orchestration: diagnose -> act/propose -> verify -> report."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time

from agent import config
from agent.agents.code_fix import code_fix
from agent.agents.diagnose import clean_alert, diagnose, new_context
from agent.core.run_context import redact
from agent.core.schema import Diagnosis
from agent.evolution.registry import policy_for, policy_hashes
from agent.integrations import memory
from agent.integrations.feishu import send_feishu_card
from agent.integrations.ingest import alert_fingerprint, load_alert, seen_recently
from agent.integrations.ops_tools import observation_record


def _manifest(ctx):
    policy = policy_for(ctx)
    hashes = policy_hashes(policy) if policy else {}
    folders = ('agent',) if policy else ('agent', '.claude/skills')
    for folder in folders:
        for path in sorted((config.REPO_ROOT / folder).rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
                hashes[str(path.relative_to(config.REPO_ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {'run_id': ctx.run_id, 'model': config.MODEL, 'evaluation': ctx.evaluation,
            'role_models': {'diagnose': config.DIAGNOSE_MODEL, 'fix': config.FIX_MODEL},
            'code_and_skills': hashes, 'memory': 'frozen_empty' if ctx.evaluation else 'configured',
            'limits': {'max_turns': ctx.max_turns, 'max_budget_usd': ctx.max_budget_usd},
            'observation_snapshot_sha256': hashlib.sha256(json.dumps(ctx.observation_snapshot,
                sort_keys=True, ensure_ascii=False).encode()).hexdigest()}


async def _route(alert, ctx, dedup_store, verification_policy, publisher, report):
    fp = alert_fingerprint(alert)
    report['meta']['fingerprint'] = fp
    if seen_recently(fp, dedup_store):
        return {**report, 'route': 'skipped_duplicate'}
    dr = await diagnose(alert, ctx=ctx)
    diag = dr['diagnosis']
    report.update(diagnosis=diag.model_dump(by_alias=True))
    report['meta'].update(dr['meta'])
    if dr['meta'].get('degraded') or diag.confidence < config.CONFIDENCE_THRESHOLD:
        report.update(route='feishu_low_confidence', routing_note='诊断证据不足或执行降级，需人工复核。')
    else:
        applicable = [record for record in ctx.actions if record.get('target') == diag.suspect_service]
        latest = applicable[-1] if applicable else {}
        recovered = latest.get('verified') is True and latest.get('status') == 'verified'
        if diag.remediation_type == 'online_op':
            report['route'] = 'auto_remediated' if recovered else 'feishu_online_op'
        else:
            report['route'] = 'info_only'
        if diag.remediation_type == 'code_fix' or diag.also_code_fix:
            fr = await code_fix(report['diagnosis'], ctx=ctx,
                                verification_policy=verification_policy, publisher=publisher)
            fix = fr['fix']
            report['fix'] = fix.model_dump()
            report['meta']['fix_meta'] = fr['meta']
            # FixResult validates both the verification evidence and the published commit.
            verified = fix.verified
            if verified and fix.pr_url:
                suffix = 'code_fix_pr'
            elif verified:
                suffix = 'code_fix_verified'
            else:
                suffix = 'feishu_fix_unverified'
            if diag.remediation_type == 'online_op':
                if verified:
                    prefix = 'auto_remediated' if recovered else 'online_op'
                    report['route'] = prefix + '_and_' + suffix
            else:
                report['route'] = suffix
    if config.NOTIFICATIONS_ENABLED and not ctx.evaluation and report['route'] != 'info_only':
        report['feishu'] = {'sent': None, 'status': 'pending'}
        report['feishu'] = await asyncio.to_thread(send_feishu_card, diag, report['routing_note'],
                                                  timeout_s=min(10, ctx.remaining_seconds()))
    return report


def _preserve_verification(report, ctx):
    # An interrupted publication must not erase already completed test evidence.
    if report.get('fix'):
        return
    from agent.core.schema import FixResult, VerificationResult, PublicationResult
    fix_path = ctx.artifacts_dir / 'fix.json'
    if fix_path.exists():
        try:
            report['fix'] = FixResult.model_validate_json(fix_path.read_text()).model_dump()
            return
        except (ValueError, OSError):
            pass
    path = ctx.artifacts_dir / 'verification.json'
    if path.exists():
        try:
            verification = VerificationResult.model_validate_json(path.read_text())
        except (ValueError, OSError):
            return
        report['fix'] = FixResult(verification=verification,
            publication=PublicationResult(status='unknown', reason='task_interrupted')).model_dump()


async def run(alert, *, ctx=None, evaluation=False, dedup_store=None,
              verification_policy=None, publisher=None, observation_snapshot=None):
    ctx = ctx or new_context(evaluation=evaluation)
    ctx.evaluation = ctx.evaluation or evaluation
    # Each evaluation pair gets its own dedup store; production keeps TTL dedup.
    if ctx.evaluation and dedup_store is None:
        dedup_store = {}
    alert = clean_alert(alert)
    report = {'alert': alert, 'diagnosis': None, 'fix': None, 'feishu': None,
              'routing_note': None, 'route': 'run_failed', 'meta': {}}
    try:
        if observation_snapshot is not None:
            ctx.observation_snapshot = observation_snapshot
        elif ctx.evaluation and ctx.observation_backend is None and config.EVAL_OBSERVATIONS_PATH:
            ctx.observation_snapshot = json.loads(Path(config.EVAL_OBSERVATIONS_PATH).read_text())
        if verification_policy is None and config.VERIFICATION_POLICY_PATH:
            from agent.core.verification import load_policy
            verification_policy = load_policy(Path(config.VERIFICATION_POLICY_PATH))
        ctx.write_artifact('manifest.json', _manifest(ctx))
        async with asyncio.timeout(ctx.remaining_seconds()):
            report = await _route(alert, ctx, dedup_store, verification_policy,
                                  None if ctx.evaluation else publisher, report)
            # Evaluation never writes or reads a live incident store.
            if config.MEMORY_WRITE_ENABLED and not ctx.evaluation:
                report['meta']['memory_write_status'] = 'pending'
                report['actions'] = list(ctx.actions)
                await asyncio.to_thread(memory.store_ticket, report)
                report['meta']['memory_write_status'] = 'completed_or_skipped'
    except asyncio.CancelledError:
        ctx.emit('run_cancelled')
        report.update(route='cancelled', actions=ctx.actions)
        report['meta'].update(run_id=ctx.run_id, observations=[observation_record(o) for o in ctx.observations])
        _preserve_verification(report, ctx)
        ctx.write_artifact('report.json', report)
        raise
    except Exception as exc:
        reason = 'timeout' if isinstance(exc, TimeoutError) else type(exc).__name__
        report['meta'].update(degraded=reason, completion_status='partial')
        if report['diagnosis'] is None:
            report['diagnosis'] = Diagnosis.fallback(reason).model_dump(by_alias=True)
        _preserve_verification(report, ctx)
        if report.get('feishu', {}) and report['feishu'].get('status') == 'pending':
            report['feishu'] = {'sent': None, 'status': 'unknown_after_timeout_or_error'}
        if report['meta'].get('memory_write_status') == 'pending':
            report['meta']['memory_write_status'] = 'unknown_after_timeout_or_error'
        ctx.emit('run_failed', reason=reason)
    report['actions'] = list(ctx.actions)
    cost = ctx.spent_usd if ctx.cost_known else None
    report['meta'].update(run_id=ctx.run_id, evaluation=ctx.evaluation,
                          observations=[observation_record(o) for o in ctx.observations],
                          confidence_threshold=config.CONFIDENCE_THRESHOLD,
                          total_latency_s=time.monotonic() - ctx.started,
                          task_cost_usd=cost, total_cost_usd=cost,
                          task_cost_known=ctx.cost_known, known_cost_subtotal_usd=ctx.spent_usd,
                          task_usage=ctx.usage, task_turns=ctx.used_turns if ctx.turns_known else None,
                          artifacts_dir=str(ctx.artifacts_dir))
    report = redact(report)
    ctx.write_artifact('report.json', report)
    ctx.emit('run_finished', route=report['route'], total_latency_s=report['meta']['total_latency_s'])
    return report


def main():
    parser = argparse.ArgumentParser(description='OpsGuard task-scoped diagnosis and verified repair')
    parser.add_argument('--alert', required=True)
    parser.add_argument('--json-out')
    parser.add_argument('--evaluation', action='store_true')
    parser.add_argument('--publish', action='store_true', help='Explicitly publish a verified repair; requires GitHub credentials')
    parser.add_argument('--verification-policy', help='Trusted local JSON policy; never supplied by the model')
    parser.add_argument('--observation-snapshot', help='Fixed evaluation observation responses JSON')
    args = parser.parse_args()
    policy = None
    if args.verification_policy:
        from agent.core.verification import load_policy
        policy = load_policy(Path(args.verification_policy))
    snapshot = json.loads(Path(args.observation_snapshot).read_text()) if args.observation_snapshot else None
    publisher = None
    if args.publish:
        if args.evaluation:
            parser.error('--publish cannot be used with --evaluation')
        from agent.core.publisher import GitHubPublisher
        publisher = GitHubPublisher(owner=config.GITHUB_UPSTREAM_OWNER, fork_owner=config.GITHUB_FORK_OWNER,
                                    repo=config.GITHUB_REPO, base=config.GITHUB_DEFAULT_BRANCH,
                                    token=config.GITHUB_TOKEN, enabled=True)
    report = asyncio.run(run(load_alert(args.alert), evaluation=args.evaluation, publisher=publisher,
                             verification_policy=policy, observation_snapshot=snapshot))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
