"""Real filesystem, Git, MCP dispatcher and verifier. Only the model is scripted."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from claude_agent_sdk import ResultMessage
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
import pytest

from agent import config
from agent.agents.code_fix import code_fix
from agent.core import code_aci as aci
from agent.core.hooks import make_hooks
from agent.core.run_context import RunContext
from agent.core.verification import _candidate_files, prepare_candidate
from agent.integrations import fix_tools
from repair_fixture import APP, FIXED, create_repo


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_graph_and_multi_signal_lookup(tmp_path):
    write(tmp_path, "pkg/core.py", "class Meter:\n    async def measure(self):\n        return round_up()\n")
    write(tmp_path, "pkg/front.py", "from .core import Meter\ndef show(m):\n    return m.measure()\n")
    write(tmp_path, "pkg/api.py", "import pkg.core\n")
    write(tmp_path, "other.py", "def round_up(): return 1\n")
    write(tmp_path, "broken.py", "measure = (\n")
    for name in ["test_bad.py", "tests/x.py", "eval/b.py", "conftest.py", ".venv/x.py", "a_test.py"]:
        write(tmp_path, name, "def measure(): pass\n")
    (tmp_path / "link.py").symlink_to(tmp_path / "pkg/core.py")
    graph = aci.build_repo_graph(tmp_path)
    assert graph.imports["pkg/front.py"] == {"pkg.core", "pkg.core.Meter"}
    assert graph.imports["pkg/api.py"] == {"pkg.core"}
    assert len(graph.symbols) == 5
    cls, method = graph.symbols["pkg/core.py"]
    assert cls.kind == "class" and method == aci.Symbol("Meter.measure", "method", 2, 3, {"round_up"})
    result = aci.locate(tmp_path, ["MEASURE", "meter"])
    assert result["files"][0]["path"] == "pkg/core.py"
    assert {item["path"] for item in result["files"]} == set(graph.symbols)
    assert aci.locate(tmp_path, ["measu"], 1)["files"][0]["symbols"][0]["start"] == 2
    assert not aci.locate(tmp_path, [" "])["ok"]
    assert not aci.locate(tmp_path, ["nonexistent"])["files"]


@pytest.mark.parametrize("old,new,level", [
    ("return 1", "return 2", "exact"),
    ("    x = 0  \n    return 1", "    x = 0\n    return 2", "rstrip"),
    ("x = 0\nreturn 1", "x = 0\nreturn 2", "indent"),
])
def test_edit_levels_and_mode(tmp_path, old, new, level):
    path = write(tmp_path, "app.py", "def f():\r\n    x = 0\r\n    return 1\r\n")
    path.chmod(0o755)
    result = aci.smart_edit(tmp_path, "app.py", old, new)
    assert result["ok"] and result["match"] == level and len(result["diff"].splitlines()) <= 40
    assert path.read_bytes() == b"def f():\r\n    x = 0\r\n    return 2\r\n"
    assert path.stat().st_mode & 0o777 == 0o755


def test_ambiguous_closest_and_syntax_do_not_write(tmp_path):
    path = write(tmp_path, "app.py", "x = 1\nx = 1\ny = 20\n")
    before = path.read_bytes()
    for old, new, error in [("x = 1", "x = 0", "ambiguous_match"), ("y = 21", "y = 0", "no_match"),
                            ("y = 20", "y =", "syntax_error"), ("y = 20", "return 1", "syntax_error"),
                            (" ", "a", "empty_search"), ("y", "y", "no_change")]:
        result = aci.smart_edit(tmp_path, "app.py", old, new)
        assert not result["ok"] and result["error"] == error
        if error == "ambiguous_match":
            assert result["lines"] == [1, 2]
        if error == "no_match":
            assert "3: y = 20" in result["window"]
        if error == "syntax_error":
            assert result["line"] == 3 and result["reason"]
        assert path.read_bytes() == before
    write(tmp_path, "broken.py", "x = (")
    assert aci.smart_edit(tmp_path, "broken.py", "(", "1")["ok"]


@pytest.mark.parametrize("name", ["../a.py", "/a.py", "a_test.py", "tests/a.py", ".h/a.py", "conftest.py",
                                  "pyproject.toml", "a.pyc", "absent.py", "alias.py", "link/a.py", "a.py"])
def test_edit_denies_unsafe_or_unapproved(tmp_path, name):
    path = write(tmp_path, "a.py", "x = 0")
    (tmp_path / "alias.py").symlink_to(path)
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    assert not aci.smart_edit(tmp_path, name, "0", "1", allowed_predicate=lambda n: n != "a.py")["ok"]
    assert path.read_text() == "x = 0"


def test_external_atomic_staging_cleanup(tmp_path):
    root = tmp_path / "repair"
    path = write(root, "app.py", "x = 1")
    def fail(src, dst):
        assert Path(src).parent == tmp_path
        assert list(root.iterdir()) == [path]
        raise OSError()
    with patch.object(os, "replace", side_effect=fail):
        assert not aci.smart_edit(root, "app.py", "1", "2")["ok"]
    assert list(tmp_path.iterdir()) == [root] and path.read_text() == "x = 1"


def test_public_aci_aliases():
    assert aci._bounded is aci.bound_payload
    assert aci._path is aci.resolve_safe_path
    assert aci._protected is aci.is_protected_path
    assert aci._SCRATCH is aci.SCRATCH_FILE_RE


def test_bound_nested_payload_keeps_controls_and_input():
    details = {"sandbox": {"status": "failed", "log": '引号"\n' * 5000, "empty": []}}
    original = json.dumps(details)
    result = aci._bounded(ok=False, error="smoke_failed", details=details, count=42, retry=None)
    assert result["ok"] is False and result["truncated"] is True and result["error"] == "smoke_failed"
    assert result["count"] == 42 and result["retry"] is None
    sandbox = result["details"]["sandbox"]
    assert sandbox["status"] == "failed" and sandbox["empty"] == []
    assert sandbox["log"] and details["sandbox"]["log"].startswith(sandbox["log"])
    assert len(json.dumps(result, ensure_ascii=False)) <= aci._LIMIT
    assert json.dumps(details) == original


@pytest.mark.parametrize("value", [True, 123456, None, [], {}])
def test_bound_many_small_fields_terminates_and_keeps_status(value):
    fields = {f"key_{i}": value for i in range(800)}
    result = aci._bounded(ok=False, error="invalid", **fields)
    assert result["ok"] is False and result["error"] == "invalid" and result["truncated"]
    assert len(json.dumps(result, ensure_ascii=False)) <= aci._LIMIT


def test_bound_preserves_error_when_it_is_the_largest_field():
    error = "diagnostic" * 300
    result = aci.bound_payload(ok=False, error=error, diff="+" * 2000)
    assert result["error"] == error and result["truncated"]
    assert result["diff"] and len(json.dumps(result)) <= aci._LIMIT


def test_bound_does_not_pop_caller_owned_rows():
    rows = [{"message": "x" * 1200} for _ in range(6)]
    result = aci._bounded(ok=True, rows=rows)
    assert result["truncated"] and result["rows"] == rows[:3] and len(rows) == 6


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_nested_indent_uses_shared_margin_and_preserves_blank_lines(tmp_path, indent):
    source = ("def f(flag):\n@while flag:\n@@if flag > 1:\n@@@flag -= 1  \n@@   \n"
              "@@return flag\n@return 0\n").replace("@", indent)
    path = write(tmp_path, "app.py", source.replace("\n", "\r\n"))
    old = f"{indent}flag -= 1\n\nreturn flag"
    new = f"{indent}flag -= 2\n\nif flag:\n{indent}return flag"
    result = aci.smart_edit(tmp_path, "app.py", old, new)
    assert result["ok"] and result["match"] == "indent"
    expected = ("def f(flag):\n@while flag:\n@@if flag > 1:\n@@@flag -= 2\n\n"
                "@@if flag:\n@@@return flag\n@return 0\n").replace("@", indent)
    assert path.read_bytes() == expected.replace("\n", "\r\n").encode()


def test_indented_duplicate_blocks_are_ambiguous(tmp_path):
    source = "def f():\n    x = 1\n    return x\n\ndef g():\n    if True:\n        x = 1\n        return x\n"
    path = write(tmp_path, "app.py", source)
    result = aci.smart_edit(tmp_path, "app.py", "x = 1\nreturn x", "return 2")
    assert result["error"] == "ambiguous_match" and result["lines"] == [2, 7]
    assert path.read_text() == source


def test_reply_and_diff_limits(tmp_path):
    for i in range(30):
        write(tmp_path, f"x{i}.py", "x = 1\n" * 100)
    for result in (aci.locate(tmp_path, ["x"], 30),
                   aci.smart_edit(tmp_path, "x0.py", "x = 1\n" * 100, "x = 2\n" * 100)):
        assert len(json.dumps(result, ensure_ascii=False)) <= 4000
        if "diff" in result:
            assert len(result["diff"].splitlines()) == 40


def test_trace_first_call_exception_and_clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("UNRELATED_SETTING", "discard")
    write(tmp_path, "mod.py", "def a(n): return b(n)\ndef b(n): return 1/n\n")
    code = ("import os, mod, sys\nassert 'UNRELATED_SETTING' not in os.environ\n"
            "assert os.environ['PYTHONDONTWRITEBYTECODE'] == '1' and sys.dont_write_bytecode\nmod.a(2); mod.a(3)")
    result = aci.trace_execution(tmp_path, code)
    assert result["ok"] and result["calls"] == [["mod.py", "a", 1], ["mod.py", "b", 2]]
    script = write(tmp_path, "tests/test_bad.py", "import mod\nmod.a(0)")
    failure = aci.trace_execution(tmp_path, str(script))
    assert "ZeroDivisionError" in failure["error"] and failure["frames"] == result["calls"]
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["mod.py", "test_bad.py", "tests"]


def test_trace_fails_closed(tmp_path):
    assert aci.trace_execution(tmp_path, "while True: pass", timeout_s=0.1)["error"] == "timeout"
    assert aci.trace_execution(tmp_path, "missing.py")["error"] == "script_not_found"
    assert aci.trace_execution(tmp_path, "import os; os._exit(4)")["error"] == "trace_failed"
    assert not aci.trace_execution(tmp_path, "pass", python_executable="/missing/python")["ok"]


def test_precheck_empty_added_deleted_and_junk(tmp_path):
    source = write(tmp_path, "app.py", APP)
    write(tmp_path, "cli.py", "from app import ranking")
    initial = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert aci.pre_submit_check(tmp_path, initial)["error"] == "empty_patch"
    source.write_text(FIXED)
    result = aci.pre_submit_check(tmp_path, initial)
    assert result["related_modules"] == ["cli.py"] and result["stats"] == {"files": 1, "added": 1, "removed": 1}
    source.unlink()
    write(tmp_path, "new.py", "x = (")
    write(tmp_path, ".secret", "")
    (tmp_path / "unsafe").symlink_to(tmp_path)
    result = aci.pre_submit_check(tmp_path, initial)
    assert not result["ok"] and result["changed_files"] == ["app.py", "new.py"]
    assert {i["error"] for i in result["issues"]} == {"syntax_error", "protected_path", "unsafe_path"}


def test_git_default_and_fixed_base(tmp_path):
    policy = create_repo(tmp_path)
    assert aci.pre_submit_check(policy.repo)["error"] == "empty_patch"
    subprocess.run(["git", "branch", "_swegemma_baseline"], cwd=policy.repo, check=True)
    write(policy.repo, "app.py", FIXED)
    write(policy.repo, "extra.py", "x = 2")
    result = aci.pre_submit_check(policy.repo)
    assert result["ok"] and result["changed_files"] == ["app.py", "extra.py"]


async def invoke(server, name, **args):
    handler = server["instance"].request_handlers[CallToolRequest]
    reply = await handler(CallToolRequest(params=CallToolRequestParams(name=name, arguments=args)))
    assert not reply.root.isError, reply
    return json.loads(reply.root.content[0].text)


async def offered(server):
    reply = await server["instance"].request_handlers[ListToolsRequest](ListToolsRequest())
    return [t.name for t in reply.root.tools]


def test_real_mcp_sandbox_isolation_and_ablation(tmp_path):
    async def run():
        ctx = RunContext.create(tmp_path)
        policy = create_repo(tmp_path)
        prepared = await prepare_candidate(policy, ctx)
        server = fix_tools.make_fix_server(prepared, ctx)
        assert await offered(server) == ["locate", "edit", "check", "analyze"]
        assert (await invoke(server, "locate", terms=["ranking"]))["files"][0]["path"] == "app.py"
        assert (await invoke(server, "check"))["error"] == "empty_patch"
        assert (await invoke(server, "edit", file_path="app.py", old_text="[1, 2]", new_text="[2, 1]"))["ok"]
        before = _candidate_files(prepared)
        private = [ctx.artifacts_dir / d for d in ("oracle", "verification")]
        def snapshot():
            return {p: p.stat().st_mtime_ns for d in private for p in d.rglob("*")}
        untouched = snapshot()
        sandbox = ctx.workspace / "repair_sandbox"
        write(policy.repo, "tests/test_smoke.py", "raise AssertionError()")  # outside fixed commit
        result = await invoke(server, "check")
        assert result["ok"] and result["sandbox"]["status"] == "success"
        assert _candidate_files(prepared) == before and not sandbox.exists() and snapshot() == untouched
        with patch.object(config, "FIX_ENABLE_SANDBOX_CHECK", False):
            assert "sandbox" not in await invoke(server, "check")
        with patch.object(config, "FIX_ENABLE_ANALYZER", False):
            assert "analyze" not in await offered(fix_tools.make_fix_server(prepared, ctx))
        with patch.object(config, "FIX_ENABLE_ACI", False):
            assert not fix_tools.tool_names()
        write(sandbox, "keep", "user")
        assert not (await invoke(server, "check"))["ok"] and (sandbox / "keep").is_file()
        write(prepared.candidate, "other.py", "x = 3")
        assert not (await invoke(server, "edit", file_path="other.py", old_text="3", new_text="4"))["ok"]
        assert not (await invoke(server, "check"))["ok"]
    asyncio.run(run())


def test_aci_write_rejects_symlink_parent_inside_candidate(tmp_path):
    ctx = RunContext.create(tmp_path)
    (ctx.workspace / "alias").symlink_to(ctx.workspace, target_is_directory=True)
    guard = make_hooks(ctx, role="fix", allowed_root=ctx.workspace, mcp_tools=["mcp__fix__edit"])
    before = guard["PreToolUse"][0].hooks[0]
    request = {"tool_name": "Write", "tool_input": {"file_path": "alias/helper.py", "content": "x=1"}}
    decision = asyncio.run(before(request, "write", None))
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_nested_sdk_budget_uses_one_read_only_session_and_verifier_has_last_word(tmp_path):
    ctx = RunContext.create(tmp_path, max_turns=40, max_budget_usd=1)
    policy = create_repo(tmp_path)
    roles = []
    analysis = dict(location="app.py:1", evidence=["ranking"], root_cause="order", fix_plan="reverse", confidence=.9)
    async def query(*, prompt, options):
        roles.append(options.max_turns)
        server = options.mcp_servers["fix"]
        guard = options.hooks["PreToolUse"][0].hooks[0]
        async def decision(tool, **args):
            data = await guard({"tool_name": tool, "tool_input": args}, "test", None)
            return data["hookSpecificOutput"]["permissionDecision"]
        if "Write" in options.tools:
            assert options.max_budget_usd == .8
            assert await decision("Write", file_path="tests/x.py", content="x=2") == "deny"
            assert await decision("Write", file_path="helper.py", content="x=") == "deny"
            assert await decision("Write", file_path="helper.py", content="x=1") == "allow"
            assert await decision("Write", file_path="app.py", content="x=1") == "deny"
            assert await decision("mcp__fix__analyze") == "allow"
            replies = await asyncio.gather(*(invoke(server, "analyze", question="order?", candidate_files=["app.py"])
                                             for _ in range(2)))
            assert analysis in replies and {"ok": False, "error": "analyzer_budget_exhausted"} in replies
            await invoke(server, "edit", file_path="app.py", old_text="[1, 2]", new_text="[1, 3]")
            assert (await invoke(server, "check"))["ok"]
            value = {"summary": "fixed", "changed_files": ["app.py"], "verified": True}
        else:
            assert options.allowed_tools == ["Read", "Grep", "Glob", fix_tools.LOCATE]
            assert await offered(server) == ["locate"] and options.max_budget_usd == .2
            assert "parent-history" not in prompt and "order?" in prompt
            assert await decision("mcp__fix__edit") == "deny"
            assert await decision("Read", file_path="../private") == "deny"
            value = analysis
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=2, total_cost_usd=.01, structured_output=value, session_id="fixture")
    with patch("agent.core.sdk_runner.query", side_effect=query):
        result = asyncio.run(asyncio.wait_for(code_fix({"summary": "parent-history"}, ctx=ctx,
                                                       verification_policy=policy), timeout=12))
    assert roles == [32, 8] and ctx.used_turns == 4 and ctx.spent_usd == .02
    assert not result["fix"].verified and result["fix"].verification.reason == "target_not_fixed"


def test_failed_analysis_consumes_budget_and_unknown_cost_is_preserved(tmp_path):
    async def run():
        ctx = RunContext.create(tmp_path)
        prepared = await prepare_candidate(create_repo(tmp_path), ctx)
        server = fix_tools.make_fix_server(prepared, ctx)
        with patch.object(fix_tools, "run_sdk", return_value={"raw": "bad"}) as model:
            for error in ["invalid_analysis", "analyzer_budget_exhausted"]:
                assert (await invoke(server, "analyze", question="?", candidate_files=[]))["error"] == error
            assert model.await_count == 1 and model.await_args.kwargs["role"] == "code_analyzer"
            assert not ctx.cost_known and not ctx.turns_known
    asyncio.run(run())


def test_aci_disabled_keeps_legacy_tools_and_verification(tmp_path):
    ctx = RunContext.create(tmp_path)
    async def query(prompt, *, options, **kw):
        assert "Edit" in options.tools and not options.mcp_servers
        assert "mcp__fix" not in options.system_prompt["append"]
        return {"structured": {"summary": "pretend fixed", "changed_files": ["app.py"]}}
    with patch.object(config, "FIX_ENABLE_ACI", False), patch("agent.agents.code_fix.run_sdk", side_effect=query):
        result = asyncio.run(code_fix({}, ctx=ctx, verification_policy=create_repo(tmp_path)))
    assert result["fix"].verification.reason == "empty_patch"


def test_public_smoke_and_import_failure_cleanup(tmp_path):
    from dataclasses import replace

    async def run():
        policy = create_repo(tmp_path)
        write(policy.repo, "tests/test_smoke.py", "from app import ranking\ndef test_smoke(): assert ranking() == [2, 1]\n")
        subprocess.run(["git", "add", "tests/test_smoke.py"], cwd=policy.repo, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                        "commit", "-qm", "public smoke"], cwd=policy.repo, check=True)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=policy.repo, text=True).strip()
        ctx = RunContext.create(tmp_path)
        prepared = await prepare_candidate(replace(policy, base_commit=sha), ctx)
        server = fix_tools.make_fix_server(prepared, ctx)
        for content, expected in ((APP.replace("[1, 2]", "[]"), "failed"), (FIXED, "success")):
            write(prepared.candidate, "app.py", content)
            result = await invoke(server, "check")
            assert result["sandbox"]["scope"] == "syntax + test_smoke"
            assert result["sandbox"]["status"] == expected, result
            assert _candidate_files(prepared) == {"app.py": content.encode()}
            assert not (ctx.workspace / "repair_sandbox").exists()
    asyncio.run(run())


def test_sandbox_blocks_sibling_write_and_times_out(tmp_path):
    async def run():
        ctx = RunContext.create(tmp_path)
        prepared = await prepare_candidate(create_repo(tmp_path), ctx)
        server = fix_tools.make_fix_server(prepared, ctx)
        path = write(prepared.candidate, "app.py", "open('../repair/other.py', 'w')\n")
        result = await invoke(server, "check")
        assert not result["ok"] and "PermissionError" in result["sandbox"]["reason"]
        path.write_text("while True: pass\n")
        execute = fix_tools.run_command
        async def short_timeout(argv, **kw):
            assert kw["env"]["PYTHONDONTWRITEBYTECODE"] == "1" and kw["cwd"] == ctx.workspace / "repair_sandbox"
            kw["timeout_s"] = .1
            return await execute(argv, **kw)
        with patch.object(fix_tools, "run_command", side_effect=short_timeout):
            assert (await invoke(server, "check"))["sandbox"]["status"] == "timeout"
        assert not (ctx.workspace / "repair_sandbox").exists()
        assert list(_candidate_files(prepared)) == ["app.py"]
    asyncio.run(run())


def test_cancelled_sandbox_only_cleans_its_own_clone(tmp_path):
    async def partial_clone(policy, dest, ctx):
        write(dest, "partial", "in progress")
        raise asyncio.CancelledError

    async def run():
        ctx = RunContext.create(tmp_path)
        prepared = await prepare_candidate(create_repo(tmp_path), ctx)
        files = _candidate_files(prepared)
        before = set(ctx.workspace.iterdir())
        with patch.object(fix_tools, "_clone", side_effect=partial_clone), pytest.raises(asyncio.CancelledError):
            await fix_tools._sandbox_check(prepared, ctx, files)
        assert set(ctx.workspace.iterdir()) == before
        assert _candidate_files(prepared) == files

    asyncio.run(run())


def test_analyzer_rechecks_budget_before_start(tmp_path):
    async def run():
        ctx = RunContext.create(tmp_path)
        prepared = await prepare_candidate(create_repo(tmp_path), ctx)
        server = fix_tools.make_fix_server(prepared, ctx)
        ctx.cost_known = False
        with patch.object(fix_tools, "run_sdk") as model:
            result = await invoke(server, "analyze", question="why?", candidate_files=[])
            assert result == {"ok": False, "error": "analyzer_budget_exhausted"}
            model.assert_not_awaited()

    asyncio.run(run())


def test_large_diff_and_scratch_files(tmp_path):
    write(tmp_path, "app.py", "text = 'before'")
    result = aci.smart_edit(tmp_path, "app.py", "before", "x" * 9000)
    assert result["ok"] and result["truncated"] and len(json.dumps(result)) <= 4000
    write(tmp_path, "repro.py", "pass")
    assert aci.pre_submit_check(tmp_path, {})["issues"] == [{"path": "repro.py", "error": "scratch_file"}]
