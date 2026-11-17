"""Collect SDK output, preserve the personal return contract and task evidence."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import replace
import time
from typing import Any
from uuid import uuid4

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, ResultMessage, query

from agent.core.run_context import BudgetExceeded, RunContext


def _traced_options(options: ClaudeAgentOptions, ctx: RunContext,
                    role: str, attempt: int) -> ClaudeAgentOptions:
    hooks = {event: list(matchers) for event, matchers in (options.hooks or {}).items()}

    async def trace_hook(data, tool_use_id, hook_context):
        response = data.get("tool_response")
        reference = (ctx.write_artifact(f"artifacts/hook-{uuid4().hex}.json", response)
                     if response is not None else None)
        ctx.emit("tool_hook", role=role, attempt=attempt,
                 hook=data.get("hook_event_name"),
                 tool_use_id=tool_use_id or data.get("tool_use_id"),
                 tool=data.get("tool_name"),
                 input=data.get("tool_input"),
                 response_ref=reference, error=data.get("error"))
        return {}

    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        hooks.setdefault(event, []).append(HookMatcher(hooks=[trace_hook]))
    return replace(options, hooks=hooks)


def _trace_message(message: Any, ctx: RunContext, role: str, attempt: int) -> None:
    ctx.emit("sdk_message", role=role, attempt=attempt,
             message_type=type(message).__name__, subtype=getattr(message, "subtype", None))
    for block in getattr(message, "content", []) or []:
        name = type(block).__name__
        if name == "ToolUseBlock":
            ctx.emit("tool_requested", role=role, attempt=attempt,
                     tool_use_id=block.id, tool=block.name, input=block.input)
        elif name == "ToolResultBlock":
            reference = ctx.write_artifact(f"artifacts/tool-{uuid4().hex}.json", block.content)
            ctx.emit("tool_result", role=role, attempt=attempt,
                     tool_use_id=block.tool_use_id, is_error=block.is_error,
                     output_ref=reference)
        elif name == "TextBlock":
            reference = ctx.write_artifact(f"artifacts/message-{uuid4().hex}.txt", block.text)
            ctx.emit("assistant_text", role=role, attempt=attempt, output_ref=reference)


async def run_sdk(
    prompt: str,
    *,
    options: ClaudeAgentOptions,
    timeout_s: float,
    ctx: RunContext | None = None,
    role: str = "agent",
    attempt: int = 1,
) -> dict[str, Any]:
    started = time.perf_counter()
    result: dict[str, Any] = {
        "raw": None, "structured": None, "degraded": "missing_result",
        "usage": {}, "cost_usd": None, "num_turns": None, "latency_s": 0.0,
    }
    query_started = False

    async def collect(effective_options: ClaudeAgentOptions, effective_timeout: float) -> None:
        nonlocal query_started
        query_started = True
        if ctx:
            ctx.emit("sdk_started", role=role, attempt=attempt,
                     limits={"timeout_s": effective_timeout,
                             "max_turns": effective_options.max_turns,
                             "max_budget_usd": effective_options.max_budget_usd})
        async with asyncio.timeout(effective_timeout):
            async with aclosing(query(prompt=prompt, options=effective_options)) as messages:
                async for message in messages:
                    if ctx:
                        _trace_message(message, ctx, role, attempt)
                    if isinstance(message, ResultMessage):
                        if message.subtype != "success":
                            degraded = message.subtype
                        elif message.is_error:
                            degraded = "result_error"
                        else:
                            degraded = None
                        result.update(
                            raw=message.result,
                            structured=message.structured_output,
                            degraded=degraded,
                            usage=message.usage if message.usage is not None else {},
                            cost_usd=message.total_cost_usd,
                            num_turns=message.num_turns,
                        )
                        # A terminal response is cumulative. Never settle twice or
                        # permit another final message to erase an earlier failure.
                        break

    try:
        if ctx:
            async with asyncio.timeout(ctx.remaining_seconds()):
                async with ctx.sdk_lock:
                    try:
                        limits = ctx.sdk_limits(timeout_s, options.max_turns, options.max_budget_usd)
                        effective = replace(options, max_turns=limits["max_turns"],
                                            max_budget_usd=limits["max_budget_usd"])
                        await collect(_traced_options(effective, ctx, role, attempt), limits["timeout_s"])
                    finally:
                        # Hold the lock through settlement so a second call cannot
                        # take the previous call's unspent budget.
                        if query_started:
                            ctx.settle_sdk(result)
        else:
            await collect(options, timeout_s)
    except BudgetExceeded as exc:
        result["degraded"] = str(exc)
    except TimeoutError:
        result["degraded"] = "timeout"
    except asyncio.CancelledError:
        result["degraded"] = "cancelled"
        raise
    except Exception as exc:
        result["degraded"] = f"sdk_error:{type(exc).__name__}"
    finally:
        result["latency_s"] = time.perf_counter() - started
        if ctx:
            ctx.emit("sdk_finished" if query_started else "sdk_not_started", role=role,
                     attempt=attempt, degraded=result["degraded"],
                     cost_usd=result["cost_usd"], num_turns=result["num_turns"],
                     latency_s=result["latency_s"])
    return result
