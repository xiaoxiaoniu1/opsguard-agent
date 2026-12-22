"""Diagnosis with bounded, tool-free schema repair and preserved evidence."""
from __future__ import annotations

import shutil
from pydantic import ValidationError

from agent import config
from agent.agents import prompts
from agent.core.hooks import make_hooks
from agent.core.options import build_options
from agent.core.run_context import RunContext, redact
from agent.core.schema import Diagnosis, ExecutedAction, DIAGNOSIS_JSON_SCHEMA, model_payload
from agent.core.sdk_runner import run_sdk
from agent.evolution.registry import cheatsheet_prompt, policy_for, write_skills
from agent.integrations import ops_tools


def clean_alert(alert):
    # Evaluation labels are controller inputs, never model context.
    return redact({k: v for k, v in alert.items()
                   if k not in {'scenario_hint', 'expected', 'gold', 'target_test_ids', 'verification_policy'}})


def _coerce(structured, raw):
    try:
        candidate = model_payload(structured, raw)
    except (ValueError, RecursionError):
        return None, [{'loc': [], 'type': 'invalid_json', 'msg': 'Expected one JSON object'}]
    try:
        diag = Diagnosis.model_validate(candidate)
        diag.executed_actions = []
        return diag, []
    except ValidationError as exc:
        return None, exc.errors(include_input=False, include_url=False)


def new_context(*, evaluation=False):
    return RunContext.create(config.RUNS_DIR, timeout_s=config.TASK_TIMEOUT_S,
                             max_turns=config.TASK_MAX_TURNS,
                             max_budget_usd=config.TASK_MAX_BUDGET_USD, evaluation=evaluation)


async def diagnose(alert, *, ctx=None):
    ctx = ctx or new_context()
    alert = clean_alert(alert)
    work = ctx.workspace / 'diagnosis'
    work.mkdir(exist_ok=True)
    skills = work / '.claude' / 'skills'
    policy = policy_for(ctx)
    if policy:
        write_skills(policy.skills, skills)
    else:
        bundled = config.REPO_ROOT / '.claude' / 'skills'
        if bundled.is_dir():
            shutil.copytree(bundled, skills, dirs_exist_ok=True)
    deployments = config.REPO_ROOT / 'deploys.log'
    if not ctx.evaluation and ctx.observation_backend is None and deployments.is_file():
        (work / 'deploys.log').write_text(redact(deployments.read_text()))
    prompt = prompts.diagnose_prompt(alert)
    instructions = prompts.diagnose_append() + cheatsheet_prompt(policy, alert)
    meta = {'attempts': 0, 'usage': {}, 'cost_usd': 0.0, 'cost_known': True,
            'degraded': None, 'latency_s': 0.0}
    diag = None
    for attempt in range(config.SCHEMA_RETRY_MAX + 1):
        tools = []
        servers = {}
        if attempt == 0:
            tools = ['Read', 'Grep', 'Glob', 'Skill', ops_tools.OBSERVE_TOOL]
            if config.REMEDIATION_ENABLED and not ctx.evaluation:
                tools.append(ops_tools.REMEDIATE_TOOL)
            servers['ops'] = ops_tools.make_server(ctx)
            if config.RAG_ENABLED and not ctx.evaluation:
                from agent.integrations import rag_tool
                tools.append(rag_tool.TOOL_NAME)
                servers['aiops_rag'] = rag_tool.server
        options = build_options(
            role='diagnose', cwd=work, tools=tools,
            append_prompt=instructions if attempt == 0 else '仅按校验反馈修正 JSON，沿用已有证据。',
            json_schema=DIAGNOSIS_JSON_SCHEMA, max_turns=config.DIAGNOSE_MAX_TURNS,
            hooks=make_hooks(ctx, role='diagnose', allowed_root=work,
                             mcp_tools=[t for t in tools if t.startswith('mcp__')]),
            mcp_servers=servers, skills=attempt == 0 and skills.exists())
        out = await run_sdk(prompt, options=options, timeout_s=config.DIAGNOSE_TIMEOUT_S,
                            ctx=ctx, role='diagnose', attempt=attempt + 1)
        meta['attempts'] += 1
        meta['latency_s'] += out['latency_s']
        for key, value in out['usage'].items():
            if isinstance(value, (int, float)):
                meta['usage'][key] = meta['usage'].get(key, 0) + value
        if out['cost_usd'] is None:
            meta['cost_known'] = False
            meta['cost_usd'] = None
        elif meta['cost_known']:
            meta['cost_usd'] += out['cost_usd']
        if out['degraded']:
            meta['degraded'] = out['degraded']
            break
        diag, errors = _coerce(out['structured'], out['raw'])
        if diag is not None:
            break
        ctx.emit('schema_invalid', role='diagnose', attempt=attempt + 1, errors=errors)
        prompt = prompts.diagnose_retry_prompt(
            alert, out['structured'] if out['structured'] is not None else out['raw'], errors,
            {'actions': ctx.actions, 'observations': ctx.observations[-8:]})
    if diag is None:
        meta['degraded'] = meta['degraded'] or 'schema_validation_failed'
        diag = Diagnosis.fallback(meta['degraded'])
    diag.executed_actions = [ExecutedAction.model_validate(record) for record in ctx.actions]
    return {'diagnosis': diag, 'meta': meta}
