"""Candidate-only coding Agent followed by independent verification and publication."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

from agent import config
from agent.agents import prompts
from agent.core.hooks import make_hooks
from agent.core.options import build_options
from agent.core.run_context import RunContext
from agent.core.schema import FIX_JSON_SCHEMA, FixProposal, FixResult, PublicationResult, model_payload
from agent.core.sdk_runner import run_sdk
from agent.core.verification import (
    VerificationError, VerificationPolicy, failed_verification, prepare_candidate, verify_candidate,
)
from agent.evolution.registry import cheatsheet_prompt, policy_for
from agent.integrations import fix_tools


def parse_proposal(out: dict[str, Any]) -> FixProposal | None:
    """Parse the model's proposal without accepting any verification claims."""
    try:
        return FixProposal.model_validate(model_payload(out.get("structured"), out.get("raw")))
    except (ValueError, RecursionError):
        return None


def parse_fix(out: dict[str, Any]) -> FixResult:
    """Legacy parse entrypoint deliberately cannot produce a trusted success."""
    return FixResult(proposal=parse_proposal(out), degraded=out.get("degraded") or "verification_required")


async def code_fix(rc: dict, cwd: Optional[str] = None, branch: Optional[str] = None,
                   *, ctx: RunContext | None = None,
                   verification_policy: VerificationPolicy | None = None,
                   publisher=None) -> dict[str, Any]:
    ctx = ctx or RunContext.create(config.RUNS_DIR, timeout_s=config.TASK_TIMEOUT_S,
                                   max_turns=config.TASK_MAX_TURNS,
                                   max_budget_usd=config.TASK_MAX_BUDGET_USD)
    meta = {"usage": {}, "cost_usd": None, "num_turns": None, "degraded": None, "latency_s": 0.0}
    if verification_policy is None:
        verification = failed_verification("missing_verification_policy", ctx)
        return {"fix": FixResult(verification=verification, degraded=verification.reason), "meta": meta}
    if cwd is not None and Path(cwd).resolve() != verification_policy.repo.resolve():
        verification = failed_verification("policy_repository_mismatch", ctx, verification_policy.base_commit)
        return {"fix": FixResult(verification=verification, degraded=verification.reason), "meta": meta}
    try:
        prepared = await prepare_candidate(verification_policy, ctx)
        mcp_tools = fix_tools.tool_names()
        tools = ["Read", "Write", "Grep", "Glob"]
        if not mcp_tools:
            tools.insert(2, "Edit")
        reserve, cost = fix_tools.analyzer_reserve(ctx)
        options = build_options(
            role="fix", cwd=prepared.candidate, tools=tools + mcp_tools,
            append_prompt=prompts.fix_append() + cheatsheet_prompt(policy_for(ctx), rc),
            json_schema=FIX_JSON_SCHEMA,
            max_turns=min(config.FIX_MAX_TURNS, ctx.max_turns - ctx.used_turns - reserve),
            hooks=make_hooks(ctx, role="fix", allowed_root=prepared.candidate, mcp_tools=mcp_tools,
                             write_allowed=lambda name: fix_tools.write_allowed(prepared, name)),
            mcp_servers={"fix": fix_tools.make_fix_server(prepared, ctx)} if mcp_tools else {},
        )
        if reserve and cost is not None and ctx.max_budget_usd is not None:
            options.max_budget_usd = ctx.max_budget_usd - ctx.spent_usd - cost
        out = await run_sdk(prompts.fix_prompt(rc, branch=branch), options=options,
                            timeout_s=config.FIX_TIMEOUT_S, ctx=ctx, role="fix")
        meta.update({key: out.get(key) for key in meta})
        proposal = parse_proposal(out)
        if out.get("degraded") or proposal is None:
            reason = out.get("degraded") or "unparseable_fix_proposal"
            verification = failed_verification(reason, ctx, verification_policy.base_commit)
            return {"fix": FixResult(proposal=proposal, verification=verification, degraded=reason), "meta": meta}
        verification = await verify_candidate(prepared, ctx)

        def save_fix(publication: PublicationResult) -> FixResult:
            """Keep verified evidence available even if publication is interrupted."""
            fix = FixResult(proposal=proposal, verification=verification, publication=publication,
                            changed_files=verification.changed_files, verify_log=verification.report_path,
                            degraded=None if verification.status == "passed" else verification.reason)
            ctx.write_artifact("fix.json", fix.model_dump())
            return fix

        publication = PublicationResult(reason="publication_disabled")
        if verification.status == "passed" and publisher is not None and not ctx.evaluation:
            save_fix(PublicationResult(status="unknown", reason="publication_in_progress"))
            try:
                publication = await publisher.publish(verification, repo=prepared.verification_repo, ctx=ctx)
            except asyncio.CancelledError:
                publication = PublicationResult(status="unknown", reason="publication_cancelled_unconfirmed")
                ctx.write_artifact("publication.json", publication.model_dump())
                save_fix(publication)
                ctx.emit("publication.finished", **publication.model_dump())
                raise
            except Exception as exc:
                publication = PublicationResult(status="unknown", reason="publication_unconfirmed:" + type(exc).__name__)
        ctx.write_artifact("publication.json", publication.model_dump())
        ctx.emit("publication.finished", **publication.model_dump())
        return {"fix": save_fix(publication), "meta": meta}
    except asyncio.CancelledError:
        ctx.emit("fix.cancelled")
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, VerificationError) else "repair_error:" + type(exc).__name__
        verification = failed_verification(reason, ctx, verification_policy.base_commit)
        meta["degraded"] = reason
        return {"fix": FixResult(verification=verification, degraded=reason), "meta": meta}
