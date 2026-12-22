"""Task-scoped repair MCP server. Self-checks never use verifier clones or its test oracle."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, McpSdkServerConfig, create_sdk_mcp_server, tool

from agent import config
from agent.core import code_aci
from agent.core.execution import run_command
from agent.core.hooks import make_hooks
from agent.core.options import build_options
from agent.core.run_context import BudgetExceeded, RunContext, redact
from agent.core.schema import CodeAnalysis, model_payload
from agent.core.sdk_runner import run_sdk
from agent.core.verification import (
    PreparedRepair, VerificationError, VerificationPolicy, _allowed, _candidate_files, _clone, _environment,
)

LOCATE = "mcp__fix__locate"
ANALYZE = "mcp__fix__analyze"


def tool_names() -> list[str]:
    """List only tools enabled for the repair role."""
    if not config.FIX_ENABLE_ACI:
        return []
    names = [LOCATE, "mcp__fix__edit", "mcp__fix__check"]
    if config.FIX_ENABLE_ANALYZER:
        names.append(ANALYZE)
    return names


def analyzer_reserve(ctx: RunContext) -> tuple[int, float | None]:
    """Set aside up to a third of remaining turns and cost without charging the task."""
    empty = (0, None if ctx.max_budget_usd is None else 0.0)
    if ANALYZE not in tool_names():
        return empty
    try:
        remaining = ctx.sdk_limits(config.FIX_TIMEOUT_S, None)
    except BudgetExceeded:
        return empty
    turns = min(8, remaining["max_turns"] // 3)
    budget = remaining["max_budget_usd"]
    return turns, None if budget is None else budget * turns / remaining["max_turns"]


_SMOKE = """import importlib, os, pathlib, sys
root = pathlib.Path.cwd()
def guard(event, args):
    # Stop accidental access to other run files from imported modules. This
    # process guard does not replace an OS sandbox for untrusted repositories.
    if event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn'):
        raise PermissionError("child process outside smoke scope")
    if event in ('open', 'os.listdir', 'os.scandir', 'os.remove', 'os.mkdir', 'os.rmdir',
                 'os.rename', 'os.link', 'os.symlink', 'os.chdir', 'os.chmod',
                 'os.truncate', 'os.utime', 'os.chown', 'os.chflags'):
        for arg in args[:2 if event in ('os.rename', 'os.link', 'os.symlink') else 1]:
            if isinstance(arg, (str, bytes)):
                path = pathlib.Path(os.fsdecode(arg)).resolve()
                if path.is_relative_to(root.parents[1]) and not path.is_relative_to(root):
                    raise PermissionError("outside smoke workspace")
sys.addaudithook(guard)
for name in sys.argv[1:]:
    compile(pathlib.Path(name).read_bytes(), name, 'exec')
if (root / 'tests/test_smoke.py').is_file():
    import pytest, tempfile
    sys.path[:0] = [str(root), str(root / 'src')]
    with tempfile.NamedTemporaryFile(dir=root, suffix='.ini') as config:
        sys.exit(pytest.main(['-q', '-c', config.name, '--rootdir', str(root),
                              '-p', 'no:cacheprovider', 'tests/test_smoke.py']))
sys.path[:0] = [str(root), str(root / 'src')]
for name in sys.argv[1:]:
    module = name.removeprefix('src/').removesuffix('.py').replace('/', '.').removesuffix('.__init__')
    importlib.import_module(module)
"""


def _apply_snapshot(checkout: Path, initial: dict[str, bytes], files: dict[str, bytes]) -> list[str]:
    """Apply the captured diff only to the fresh checkout, returning Python smoke targets."""
    sources = []
    for name in sorted(files.keys() | initial.keys()):
        if files.get(name) == initial.get(name):
            continue
        path = code_aci.resolve_safe_path(checkout, name)
        if name not in files:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(files[name])
        if name.endswith(".py"):
            sources.append(name)
    return sources


async def _run_smoke(policy: VerificationPolicy, ctx: RunContext, sandbox: Path,
                     sources: list[str]) -> dict[str, Any]:
    """Compile changed files and run only the public smoke test or an import check."""
    smoke = code_aci.resolve_safe_path(sandbox, "tests/test_smoke.py").is_file()
    result = await run_command(
        [policy.python_executable, "-I", "-B", "-c", _SMOKE, *sources],
        cwd=sandbox, ctx=ctx, timeout_s=min(15.0, policy.timeout_s),
        env=_environment(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", TMPDIR=str(sandbox)),
    )
    summary = {"status": result.status, "exit_code": result.exit_code,
               "scope": "syntax + test_smoke" if smoke else "syntax + import"}
    if result.status == "failed":
        lines = (result.stderr or result.stdout).strip().splitlines()
        summary["reason"] = lines[-1][:240] if lines else "smoke_failed"
    return summary


async def _sandbox_check(prepared: PreparedRepair, ctx: RunContext,
                         files: dict[str, bytes]) -> dict[str, Any]:
    """Never clone, run commands or clean up inside the candidate or verifier trees."""
    sandbox = ctx.workspace / "repair_sandbox"
    busy = {"status": "unavailable", "reason": "sandbox_busy"}
    if sandbox.is_symlink() or sandbox.exists():
        return busy
    try:
        # A partial clone or a concurrent check must never own the shared sandbox.
        with TemporaryDirectory(dir=ctx.workspace) as staging:
            checkout = Path(staging) / "checkout"
            await _clone(prepared.policy, checkout, ctx)
            sources = _apply_snapshot(checkout, prepared.initial_files, files)
            if not sources:
                return {"status": "unavailable", "reason": "no_python_source"}
            if sandbox.is_symlink() or sandbox.exists():
                return busy
            owned = checkout.stat()
            checkout.rename(sandbox)
            try:
                return await _run_smoke(prepared.policy, ctx, sandbox, sources)
            finally:
                # Return our tree to TemporaryDirectory for cleanup even on cancellation.
                if sandbox.exists() and os.path.samestat(owned, sandbox.lstat()):
                    sandbox.rename(checkout)
    except (VerificationError, OSError, ValueError) as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}


def _reply(value: dict[str, Any]) -> dict[str, Any]:
    """Apply the payload limit after redaction, which can change the encoded size."""
    payload = code_aci.bound_payload(**redact(value))
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def write_allowed(prepared: PreparedRepair, name: str) -> bool:
    """Enforce the same production path policy for Write and the edit tool."""
    return (_allowed(name, prepared.policy) and not code_aci.is_protected_path(name)
            and (name in prepared.initial_files or not code_aci.SCRATCH_FILE_RE.fullmatch(name)))


async def _run_analyzer(ctx: RunContext, prompt: str, options: ClaudeAgentOptions,
                        timeout_s: float) -> dict[str, Any]:
    """Settle one reserved query without re-entering the parent SDK lock."""
    out: dict[str, Any] = {}
    ctx.emit("sdk_started", role="code_analyzer", max_turns=options.max_turns,
             max_budget_usd=options.max_budget_usd)
    try:
        out = await run_sdk(prompt, options=options, role="code_analyzer", timeout_s=timeout_s)
    finally:
        ctx.settle_sdk(out)
        ctx.emit("sdk_finished", role="code_analyzer", cost_usd=out.get("cost_usd"),
                 num_turns=out.get("num_turns"), degraded=out.get("degraded"))
    if out.get("degraded"):
        return {"ok": False, "error": out["degraded"]}
    try:
        data = model_payload(out.get("structured"), out.get("raw"))
        return CodeAnalysis.model_validate(data).model_dump()
    except (ValueError, RecursionError):
        return {"ok": False, "error": "invalid_analysis"}


def make_fix_server(prepared: PreparedRepair, ctx: RunContext) -> McpSdkServerConfig:
    """Bind the repair tools and a single optional analysis call to this candidate."""
    candidate = prepared.candidate
    used = False
    checking = asyncio.Lock()
    turns, cost = analyzer_reserve(ctx)

    @tool("locate", "Rank production files and symbols by identifiers or literal evidence.", {"terms": list[str]})
    async def locate(args: dict[str, Any]) -> dict[str, Any]:
        return _reply(code_aci.locate(candidate, args["terms"]))

    @tool("edit", "Replace one unique production snippet after a syntax check. Use a relative path.",
          {"file_path": str, "old_text": str, "new_text": str})
    async def edit(args: dict[str, Any]) -> dict[str, Any]:
        return _reply(code_aci.smart_edit(candidate, args["file_path"], args["old_text"], args["new_text"],
                                          allowed_predicate=lambda name: write_allowed(prepared, name)))

    @tool("check", "Check the current diff and optionally smoke-test a fresh copy. Advisory only.", {})
    async def check(args: dict[str, Any]) -> dict[str, Any]:
        async with checking:
            try:
                files = _candidate_files(prepared)
            except VerificationError as exc:
                return _reply({"ok": False, "error": str(exc)})
            except OSError as exc:
                return _reply({"ok": False, "error": type(exc).__name__})
            result = code_aci.pre_submit_check(candidate, prepared.initial_files)
            if result["ok"] and config.FIX_ENABLE_SANDBOX_CHECK:
                result["sandbox"] = await _sandbox_check(prepared, ctx, files)
                result["ok"] = result["sandbox"]["status"] == "success"
            return _reply(result)

    @tool("analyze", "Ask a read-only analyst once about an ambiguous location after locate.",
          {"question": str, "candidate_files": list[str]})
    async def analyze(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal used
        exhausted = {"ok": False, "error": "analyzer_budget_exhausted"}
        if used:
            return _reply(exhausted)
        try:
            limits = ctx.sdk_limits(config.FIX_TIMEOUT_S, turns, cost)
        except BudgetExceeded:
            return _reply(exhausted)
        used = True  # Claim before the first await, including failed and concurrent requests.
        names = [n for n in args["candidate_files"] if n in prepared.initial_files][:8]
        prompt = json.dumps({"question": args["question"][:1200], "candidate_files": names}, ensure_ascii=False)
        options = build_options(
            role="fix", cwd=candidate, tools=["Read", "Grep", "Glob", LOCATE],
            append_prompt="只读分析生产代码，用定位、行号与调用证据说明根因和最小修复。证据不足时降低置信度。",
            json_schema=CodeAnalysis.model_json_schema(), max_turns=limits["max_turns"],
            hooks=make_hooks(ctx, role="code_analyzer", allowed_root=candidate, mcp_tools=[LOCATE]),
            mcp_servers={"fix": create_sdk_mcp_server(name="fix", tools=[locate])})
        options.max_budget_usd = limits["max_budget_usd"]
        return _reply(await _run_analyzer(ctx, prompt, options, limits["timeout_s"]))

    offered = [locate, edit, check, analyze]
    enabled = tool_names()
    return create_sdk_mcp_server(name="fix", tools=[t for t in offered if "mcp__fix__" + t.name in enabled])
