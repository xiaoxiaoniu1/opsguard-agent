"""Deterministic ZIPs, provenance, official compiler checks and scripted repair paths."""
import argparse
import ast
import asyncio
from contextlib import nullcontext
import difflib
import hashlib
from importlib import metadata
import io
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

MODEL = "gemma-4-31b-it-qat-w4a16-ct"
TOOLS = ["run_command", "read_file", "edit_file", "write_file", "get_status", "submit_patch"]
SKILL = "skills/opsguard-tools"
SCRIPTS = SKILL + "/scripts/"
EXTENSIONS = frozenset({".yaml", ".yml", ".md", ".txt", ".py", ".json"})
BUDGET = dict(timeout_seconds=240, max_tool_calls=28, max_time_minutes=8, max_turns=80)
STAMP = (2026, 12, 1, 0, 0, 0)
MODE = 0o100644


def digest(data):
    return hashlib.sha256(data).hexdigest()


def document(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def members(folder):
    files = {}
    for p in sorted(folder.rglob("*")):
        name = p.relative_to(folder).as_posix()
        assert not p.is_symlink() and "adapters" not in p.parts and not PurePosixPath(name).is_absolute()
        if p.is_file():
            assert p.suffix in EXTENSIONS and ".." not in p.parts and "\\" not in name
            files[name] = p.read_bytes()
    return dict(sorted(files.items()))


def archive_bytes(files):
    result = io.BytesIO()
    with ZipFile(result, "w") as package:
        for name, data in files.items():
            info = ZipInfo(name, STAMP)
            info.create_system = 3
            info.external_attr = MODE << 16
            package.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    return result.getvalue()


def build_or_check(root, build):
    folder, archive = root / "submission", root / "submission.zip"
    version7 = root.name.startswith("v7-")
    script = folder / SCRIPTS / "ogt.py"
    installer = script.with_name("install.py")
    if build:
        text = re.sub(r"(?m)^TOOL = .*", lambda _: "TOOL = " + repr(script.read_bytes()), installer.read_text())
        installer.write_text(text)
        manifest = json.loads((folder / "source_manifest.json").read_text())
        manifest["tool_sha256"] = digest(script.read_bytes())
        manifest["engine_sha256"] = digest(script.read_bytes().split(b"\n\n# Standalone swegemma CLI")[0])
        document(folder / "source_manifest.json", manifest)
    files = members(folder)
    baseline = root.parents[1] / "03-我的四次提交/02-教学单角色"
    old = members(baseline / "submission")
    expected = set(old) | {SKILL + "/SKILL.md", SCRIPTS + "ogt.py", SCRIPTS + "install.py"}
    if version7:
        expected.update({"configs/analyzer_sampling.yaml", "prompts/analyzer.md", "sub_agents/code_analyzer.yaml"})
    assert set(files) == expected and sum(map(len, files.values())) < 3 * 1024 ** 3
    assert files["LICENSE.txt"] == old["LICENSE.txt"] and files["授权条款.md"] == old["授权条款.md"]
    changes = {"baseline_submission_sha256": digest((baseline / "submission.zip").read_bytes()),
               "added": sorted(files.keys() - old.keys()), "removed": sorted(old.keys() - files.keys()),
               "changed": [], "unchanged": []}
    diff = []
    for name in sorted(old.keys() | files.keys()):
        before, after = old.get(name, b""), files.get(name, b"")
        if before == after:
            changes["unchanged"].append(name)
        elif name in old and name in files:
            changes["changed"].append(dict(path=name, before_sha256=digest(before), after_sha256=digest(after)))
        diff.extend(difflib.unified_diff(before.decode().splitlines(True), after.decode().splitlines(True),
                                         "a/" + name if name in old else "/dev/null", "b/" + name))
    data = archive_bytes(files)
    if build:
        document(root / "change_manifest.json", changes)
        (root / "diff_from_v2.diff").write_text("".join(diff))
        archive.write_bytes(data)
    assert changes == json.loads((root / "change_manifest.json").read_text())
    assert "".join(diff) == (root / "diff_from_v2.diff").read_text()
    assert data == archive.read_bytes()
    with ZipFile(archive) as package:
        assert package.testzip() is None and package.namelist() == list(files)
        for info in package.infolist():
            assert info.date_time == STAMP and info.external_attr >> 16 == MODE
            assert package.read(info) == files[info.filename]
    for name, raw in files.items():
        if name.endswith(".py"):
            compile(raw, name, "exec")
            ast.parse(raw, filename=name, feature_version=(3, 8))
        if name.startswith("prompts/") or name.endswith("SKILL.md"):
            assert not re.search(rb"[{}]", raw)
    assert ast.literal_eval(re.search(r"(?m)^TOOL = (.*)", installer.read_text())[1]) == script.read_bytes()
    source = json.loads(files["source_manifest.json"])
    assert source["tool_sha256"] == digest(script.read_bytes())
    assert source["engine_sha256"] == digest(script.read_bytes().split(b"\n\n# Standalone swegemma CLI")[0])
    assert source["parent_submission_sha256"] == digest((root.parent / "v5-单角色预算修正/submission.zip").read_bytes())
    assert yaml.safe_load(files["eval_config.yaml"]) == {"evaluation": BUDGET}
    assert yaml.safe_load(files["configs/sampling.yaml"]) == dict(
        temperature=0.2, top_p=0.95, max_output_tokens=8192, thinking_config=dict(thinking_budget=4096, include_thoughts=True))
    if version7:
        assert yaml.safe_load(files["configs/analyzer_sampling.yaml"]) == dict(
            temperature=0.2, top_p=0.95, max_output_tokens=4096, thinking_config=dict(thinking_budget=2048, include_thoughts=True))
    assert all(term in files["prompts/system.md"].decode() for term in
               ("28 paid calls", "8 minutes", "By call 12", "After call 22", "run_skill_script", "/tmp/ogt.py check"))
    return dict(archive_sha256=digest(data), archive_bytes=len(data), uncompressed_bytes=sum(map(len, files.values())),
                archive_files=list(files), static_archive_and_config_checks="passed", reproducible_zip=True,
                budget=BUDGET, model=MODEL, gemma_inference="not_run", kaggle_public_score=None)


def compiler_fixtures():
    """Only for --offline-fixtures. Stand in for missing Google constructors, never for adk_submission."""
    ns = SimpleNamespace
    return patch.dict(sys.modules, {
        "google.adk.agents": ns(Agent=ns, LoopAgent=ns, ParallelAgent=ns, SequentialAgent=ns),
        "google.adk.agents.base_agent": ns(BaseAgent=object),
        "google.adk.code_executors.base_code_executor": ns(BaseCodeExecutor=object),
        "google.adk.tools.agent_tool": ns(AgentTool=ns),
        "google.adk.tools.skill_toolset": ns(SkillToolset=ns),
        "google.genai": ns(types=ns(GenerateContentConfig=ns)),
    })


def compile_path(folder, v7, delegate, offline):
    from adk_submission import (GenerationConstraints, ModelRegistry, NumericRange, SkillRegistry,
                                SubmissionLimits, compile_submission, discover_declared_models, validate_directory)
    calls = []
    source = "return 1"
    location = "LOCATION: src/example.py:1-2"
    search = "python3 /tmp/ogt.py locate value"
    verify = "python3 /tmp/ogt.py check"
    target = "src/example.py"

    def run_command(command: str) -> dict:
        """Search or check an in-memory source fixture."""
        assert command in (search, verify)
        if command == verify:
            assert source == "return 2"
        calls.append(command)
        return {"status": "ok", "exit_code": 0, "stdout": "src/example.py" if command == search else "syntax ok"}

    def read_file(filepath: str) -> dict:
        """Read a known fixture."""
        assert filepath == target
        calls.append("read_file")
        return {"status": "ok", "content": source}

    def edit_file(filepath: str, old_string: str, new_string: str) -> dict:
        """Apply one checked change to the fixture."""
        nonlocal source
        assert (filepath, old_string, new_string) == (target, source, "return 2")
        source = new_string
        calls.append("edit_file")
        return {"status": "ok"}

    def write_file(filepath: str, content: str) -> dict:
        """Disallowed by this scripted scenario."""
        raise AssertionError("unexpected write_file")

    def get_status() -> dict:
        """Return fixture status."""
        return {"status": "ok"}

    def submit_patch() -> dict:
        """Record terminal submission."""
        assert calls[-1] == verify and source == "return 2"
        calls.append("submit_patch")
        return {"status": "ok", "files_changed": 1}

    funcs = [run_command, read_file, edit_file, write_file, get_status, submit_patch]
    limits = SubmissionLimits(allowed_file_extensions=EXTENSIONS)
    validate_directory(folder, limits)
    assert discover_declared_models(folder) == {MODEL}
    models = ModelRegistry()
    models.register(MODEL, MODEL)
    skills = None
    skill = (folder / SKILL / "SKILL.md").read_text()
    header = yaml.safe_load(skill.split("---", 2)[1])
    assert header["name"] == "opsguard-tools" and header["description"]
    if offline:
        skills = SkillRegistry()
        skills.register(SKILL, SimpleNamespace(instructions=skill))
    agent = compile_submission(submission_dir=folder, tool_registry={f.__name__: f for f in funcs},
                               model_registry=models, skill_registry=skills, limits=limits,
                               generation_constraints=GenerationConstraints(max_output_tokens=NumericRange(1, 32768)))
    assert agent.name == ("opsguard_fixer" if v7 else "opsguard_single_fixer") and not agent.sub_agents
    assert agent.instruction == (folder / "prompts/system.md").read_text()
    assert [t.__name__ for t in agent.tools[:6]] == TOOLS and len(agent.tools) == (8 if v7 else 7)
    assert agent.generate_content_config.max_output_tokens == 8192
    if v7:
        tool = agent.tools[6]
        assert tool.skip_summarization is True and tool.agent.name == "code_analyzer"
        assert tool.agent.instruction == (folder / "prompts/analyzer.md").read_text()
        assert [t.__name__ for t in tool.agent.tools] == ["run_command", "read_file"]
        assert tool.agent.generate_content_config.max_output_tokens == 4096

    steps = [("run_command", {"command": search})]
    if delegate:
        steps.extend([("code_analyzer", {"request": "Locate value among candidates."}),
                      ("read_file", {"filepath": target})])
    steps.extend([("edit_file", {"filepath": target, "old_string": "return 1", "new_string": "return 2"}),
                  ("run_command", {"command": verify}), ("submit_patch", {})])
    if offline:
        by_name = {f.__name__: f for f in agent.tools[:6]}
        for name, args in steps:
            if name == "code_analyzer":
                assert tool.agent.tools[1](target)["content"] == "return 1"
            else:
                assert by_name[name](**args)["status"] == "ok"
    else:
        asyncio.run(run_adk(agent, steps, target, location, delegate))
    expected = [search] + (["read_file", "read_file"] if delegate else []) + ["edit_file", verify, "submit_patch"]
    assert calls == expected and source == "return 2"
    return {"root_calls": [name for name, _ in steps], "executed_tools": calls}


async def run_adk(agent, steps, target, location, delegate):
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    class ScriptedModel(BaseLlm):
        child: bool = False
        index: int = 0

        async def generate_content_async(self, llm_request, stream=False):
            plan = [("read_file", {"filepath": target})] if self.child else steps
            assert self.index <= len(plan)
            if self.index == len(plan):
                part = types.Part(text=location if self.child else "Submitted the verified fixture.")
            else:
                name, args = plan[self.index]
                part = types.Part(function_call=types.FunctionCall(name=name, args=args))
            self.index += 1
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    agent.model = ScriptedModel(model="scripted-root")
    if delegate:
        agent.tools[6].agent.model = ScriptedModel(model="scripted-analysis", child=True)
    sessions = InMemorySessionService()
    await sessions.create_session(app_name="repair", user_id="fixture", session_id="smoke")
    runner = Runner(app_name="repair", agent=agent, session_service=sessions)
    # skip_summarization can return control to the harness at the tool reply.
    for message in ["Locate the wrong value." if delegate else "Fix src/example.py.", "Continue with the repair."]:
        async for _ in runner.run_async(user_id="fixture", session_id="smoke",
                new_message=types.Content(role="user", parts=[types.Part(text=message)])):
            pass
        if agent.model.index >= len(steps):
            break
    assert agent.model.index >= len(steps)
    if delegate:
        assert agent.tools[6].agent.model.index == 2


def main(root):
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--offline-fixtures", action="store_true",
                        help="Test the bundled compiler with Google class doubles, without Google ADK Runner.")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Validation requires assertions")
    result = build_or_check(root, args.build)
    try:
        google_adk = metadata.version("google-adk")
    except metadata.PackageNotFoundError:
        google_adk = None
    offline = args.offline_fixtures or google_adk is None
    if offline:
        print("Google ADK Runner skipped. Only the compiler with Google class fixtures will run.", file=sys.stderr)
    wheel_dir = root.parent / "赛后复测资料"
    wheel = next(wheel_dir.glob("adk_submission-0.2.13-*.whl"))
    assert digest(wheel.read_bytes()) + "  " + wheel.name in (wheel_dir / "SHA256.txt").read_text().splitlines()
    sys.path.insert(0, str(wheel))
    result["compiler_versions"] = {"adk-submission": metadata.version("adk-submission"),
                                   "google-adk": google_adk}
    v7 = root.name.startswith("v7-")
    with tempfile.TemporaryDirectory(prefix="opsguard-check-") as tmp, compiler_fixtures() if offline else nullcontext():
        with ZipFile(root / "submission.zip") as package:
            package.extractall(tmp)
        folder = Path(tmp).resolve()
        traces = {"direct": compile_path(folder, v7, False, offline)}
        if v7:
            traces["delegate_once"] = compile_path(folder, v7, True, offline)
    result.update(scripted_tool_trace=traces, adk_submission_compile="passed",
                  official_compilation="skipped_missing_google_adk" if offline else "passed",
                  scripted_adk_runner="skipped_missing_google_adk" if offline else "passed",
                  validation_scope=("Bundled adk_submission compiler with Google class and skill fixtures. "
                                    "Scripted in-memory tool calls only. No Google ADK Runner." if offline else
                                    "Official compilation and Google ADK Runner with scripted models and in-memory tools."))
    document(root / "package_checks.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
