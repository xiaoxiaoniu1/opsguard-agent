"""Independent repair verification against a fixed repository and protected tests.

The model sees only an editable production snapshot. Baseline and candidate tests
run in separate trusted clones. This is process isolation, not an OS sandbox for
hostile Python code; deploy the verifier in a disposable container for untrusted
repositories.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from agent.core.execution import run_command
from agent.core.run_context import RunContext
from agent.core.schema import VerificationResult


@dataclass(frozen=True)
class VerificationPolicy:
    repo: Path
    base_commit: str
    target_test_ids: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    test_paths: tuple[str, ...] = ("tests",)
    python_executable: str = sys.executable
    timeout_s: float = 60.0

    def __post_init__(self):
        if not re.fullmatch(r"[0-9a-f]{40}", self.base_commit):
            raise ValueError("base_commit must be a fixed full Git SHA")
        if not self.target_test_ids or not self.allowed_paths or not self.test_paths:
            raise ValueError("targets, allowed production paths and trusted tests are required")
        if self.timeout_s <= 0:
            raise ValueError("verification timeout must be positive")
        for name in (*self.allowed_paths, *self.test_paths):
            p = PurePosixPath(name)
            if p.is_absolute() or ".." in p.parts or name.startswith("-"):
                raise ValueError("verification paths must stay inside the repository")


def load_policy(path: str | Path) -> VerificationPolicy:
    """Load operator-supplied policy; never read this path from a model response."""
    path = Path(path).resolve()
    data = json.loads(path.read_text())
    repo = Path(data["repo"])
    data["repo"] = repo if repo.is_absolute() else path.parent / repo
    for key in ("target_test_ids", "allowed_paths", "test_paths"):
        if key in data:
            data[key] = tuple(data[key])
    return VerificationPolicy(**data)


@dataclass
class TestOutcome:
    states: dict[str, str] = field(default_factory=dict)
    collected: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    exit_code: int | None = None
    status: str = "unknown"


@dataclass
class PreparedRepair:
    policy: VerificationPolicy
    baseline_repo: Path
    candidate: Path
    verification_repo: Path
    initial_files: dict[str, bytes]
    baseline: TestOutcome


class VerificationError(RuntimeError):
    pass


_PROTECTED_NAMES = {
    "conftest.py", "pytest.ini", "pytest.toml", "pyproject.toml", "setup.py", "setup.cfg",
    "tox.ini", "sitecustomize.py", "usercustomize.py", "BUGS.md",
    "grader.py", "expected.json", "requirements.txt", "requirements-dev.txt",
    "pytest.py", "ops_guard_trusted_report.py",
}


def _protected(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return (not parts or any(p.startswith(".") or p in {"tests", "test", "eval", "__pycache__"} for p in parts)
            or parts[-1] in _PROTECTED_NAMES or parts[-1].startswith("test_")
            or parts[-1].endswith("_test.py") or parts[-1].startswith("requirements"))


def _allowed(name: str, policy: VerificationPolicy) -> bool:
    return not _protected(name) and any(fnmatch.fnmatchcase(name, p) for p in policy.allowed_paths)


def _environment(**extra: str) -> dict[str, str]:
    # Full replacement, not an overlay on shell credentials.
    return {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1", **extra}


async def _git(args: list[str], cwd: Path, ctx: RunContext, timeout_s: float = 60) -> str:
    result = await run_command(["git", "-c", "core.hooksPath=" + os.devnull, *args],
                               cwd=cwd, ctx=ctx, timeout_s=timeout_s, env=_environment())
    if result.exit_code != 0 or result.status != "success":
        raise VerificationError("git_command_failed:" + args[0])
    return result.stdout.strip()


async def _clone(policy: VerificationPolicy, dest: Path, ctx: RunContext) -> None:
    if dest.exists():
        raise VerificationError("workspace_already_exists")
    await _git(["clone", "--quiet", "--no-hardlinks", "--no-local", str(policy.repo.resolve()), str(dest)],
               dest.parent, ctx, policy.timeout_s)
    await _git(["checkout", "--quiet", "--detach", policy.base_commit], dest, ctx, policy.timeout_s)
    if await _git(["rev-parse", "HEAD"], dest, ctx) != policy.base_commit:
        raise VerificationError("base_commit_mismatch")
    # Local origin is never made visible to the model, but remove it regardless.
    await _git(["remote", "remove", "origin"], dest, ctx)


_REPORT_PLUGIN = '''import json, os
from pathlib import Path
states = {}
collected = []
errors = []
def pytest_collection_modifyitems(session, config, items):
    collected.extend(item.nodeid for item in items)
def pytest_collectreport(report):
    if report.failed:
        errors.append(report.nodeid)
def pytest_runtest_logreport(report):
    if report.failed:
        states[report.nodeid] = "failed"
    elif states.get(report.nodeid) != "failed":
        if report.skipped:
            states[report.nodeid] = "skipped"
        elif getattr(report, "wasxfail", False):
            states[report.nodeid] = "xpassed"
        elif report.when == "call":
            states[report.nodeid] = "passed"
def pytest_sessionfinish(session, exitstatus):
    Path(os.environ["OPS_GUARD_REPORT"]).write_text(json.dumps({
        "collected": collected, "states": states, "errors": errors,
        "exit_code": int(exitstatus)}))
'''


async def _tests(repo: Path, label: str, policy: VerificationPolicy, ctx: RunContext) -> TestOutcome:
    oracle = ctx.artifacts_dir / "oracle"
    oracle.mkdir(exist_ok=True)
    plugin = oracle / "ops_guard_trusted_report.py"
    plugin.write_text(_REPORT_PLUGIN)
    launcher = oracle / "run_tests.py"
    launcher.write_text("import json, pathlib, sys\nimport pytest\n"
                        "sys.path.insert(0, sys.argv[1])\n"
                        "sys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
                        "raise SystemExit(pytest.main(sys.argv[2:]))\n")
    report_path = oracle / f"{label}.json"
    report_path.unlink(missing_ok=True)
    env = _environment(PYTHONPATH=str(oracle) + os.pathsep + str(repo),
                       PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="",
                       OPS_GUARD_REPORT=str(report_path))
    # Only configuration from the fixed repository may affect collection.
    # Without an explicit -c, pytest can discover the caller's ancestor config.
    config_path = next((repo / name for name in (
        "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"
    ) if (repo / name).is_file()), Path(os.devnull))
    # Isolated startup loads the real pytest before any candidate module can
    # shadow it via the current directory or an inherited PYTHONPATH.
    command = [policy.python_executable, "-I", "-B", str(launcher), str(repo), "-q",
               "-c", str(config_path), "--rootdir", str(repo), "-p", "no:cacheprovider",
               "-p", "ops_guard_trusted_report", *policy.test_paths]
    result = await run_command(command, cwd=repo, ctx=ctx, timeout_s=policy.timeout_s, env=env)
    ctx.write_artifact(f"oracle/{label}.stdout.txt", result.stdout)
    ctx.write_artifact(f"oracle/{label}.stderr.txt", result.stderr)
    outcome = TestOutcome(exit_code=result.exit_code, status=result.status)
    if ((result.exit_code, result.status) not in {(0, "success"), (1, "failed")}
            or not report_path.exists()):
        outcome.errors.append("execution_or_report_failed")
        return outcome
    try:
        data = json.loads(report_path.read_text())
        ctx.write_artifact(f"oracle/{label}.json", data)
        if (not isinstance(data.get("states"), dict) or not isinstance(data.get("collected"), list)
                or data.get("exit_code") != result.exit_code):
            raise ValueError("invalid_report")
        outcome.states = data["states"]
        outcome.collected = data["collected"]
        outcome.errors = data["errors"]
        if (not outcome.collected or len(set(outcome.collected)) != len(outcome.collected)
                or set(outcome.states) != set(outcome.collected)):
            outcome.errors.append("incomplete_collection_or_results")
    except (ValueError, TypeError, KeyError):
        outcome.errors.append("invalid_report")
    return outcome


async def prepare_candidate(policy: VerificationPolicy, ctx: RunContext) -> PreparedRepair:
    """Run the immutable baseline before exposing an editable production snapshot."""
    private = ctx.artifacts_dir / "verification"
    private.mkdir(exist_ok=True)
    baseline = private / "baseline"
    verify_repo = private / "candidate"
    candidate = ctx.workspace / "repair"
    await _clone(policy, baseline, ctx)
    tracked = (await _git(["ls-files"], baseline, ctx)).splitlines()
    initial: dict[str, bytes] = {}
    for name in tracked:
        if not _allowed(name, policy):
            continue
        source = baseline / name
        if source.is_symlink() or not source.is_file():
            raise VerificationError("unsupported_production_file")
        initial[name] = source.read_bytes()
    if not initial:
        raise VerificationError("no_allowed_production_files")
    baseline_result = await _tests(baseline, "baseline", policy, ctx)
    if baseline_result.errors:
        raise VerificationError("baseline_incomplete")
    if any(baseline_result.states.get(t) != "failed" for t in policy.target_test_ids):
        raise VerificationError("not_reproducible")
    candidate.mkdir(parents=True, exist_ok=False)
    for name, content in initial.items():
        p = candidate / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    ctx.emit("verification.baseline", base_commit=policy.base_commit,
             target_test_ids=list(policy.target_test_ids), states=baseline_result.states)
    return PreparedRepair(policy, baseline, candidate, verify_repo, initial, baseline_result)


def _candidate_files(prepared: PreparedRepair) -> dict[str, bytes]:
    files = {}
    for p in prepared.candidate.rglob("*"):
        name = p.relative_to(prepared.candidate).as_posix()
        if p.is_symlink():
            raise VerificationError("candidate_symlink")
        if p.is_dir():
            continue
        if not p.is_file() or not _allowed(name, prepared.policy):
            raise VerificationError("protected_or_unapproved_path:" + name)
        files[name] = p.read_bytes()
    return files


def _save(result: VerificationResult, ctx: RunContext) -> VerificationResult:
    path = ctx.artifacts_dir / "verification.json"
    result.report_path = str(path)
    ctx.write_artifact("verification.json", result.model_dump())
    ctx.emit("verification.finished", status=result.status, reason=result.reason,
             patch_sha256=result.patch_sha256, report_path=str(path))
    return result


async def verify_candidate(prepared: PreparedRepair, ctx: RunContext) -> VerificationResult:
    policy = prepared.policy
    result = VerificationResult(base_commit=policy.base_commit, baseline=prepared.baseline.states)
    try:
        current = _candidate_files(prepared)
        changed = sorted(n for n in set(current) | set(prepared.initial_files)
                         if current.get(n) != prepared.initial_files.get(n))
        if not changed:
            raise VerificationError("empty_patch")
        result.changed_files = changed
        await _clone(policy, prepared.verification_repo, ctx)
        for name in changed:
            target = prepared.verification_repo / name
            if name in current:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(current[name])
            else:
                target.unlink()
        await _git(["add", "--", *changed], prepared.verification_repo, ctx)
        patch = await _git(["diff", "--cached", "--binary", "--no-ext-diff", policy.base_commit],
                           prepared.verification_repo, ctx)
        if not patch:
            raise VerificationError("empty_patch")
        patch += "\n"
        result.patch_sha256 = hashlib.sha256(patch.encode()).hexdigest()
        (ctx.artifacts_dir / "patch.diff").write_text(patch)
        await _git(["-c", "user.name=OpsGuard Verifier", "-c", "user.email=verifier@localhost",
                    "commit", "--quiet", "-m", "Verified repair candidate"], prepared.verification_repo, ctx)
        candidate_commit = await _git(["rev-parse", "HEAD"], prepared.verification_repo, ctx)
        python_files = [name for name in changed if name in current and name.endswith(".py")]
        if python_files:
            syntax = await run_command(
                [policy.python_executable, "-I", "-c",
                 "import pathlib,sys; [compile(pathlib.Path(p).read_bytes(),p,'exec') for p in sys.argv[1:]]",
                 *python_files], cwd=prepared.verification_repo, ctx=ctx,
                timeout_s=policy.timeout_s, env=_environment())
            if syntax.exit_code != 0 or syntax.status != "success":
                raise VerificationError("syntax_check_failed")
        after = await _tests(prepared.verification_repo, "candidate", policy, ctx)
        result.after = after.states
        if after.errors:
            raise VerificationError("candidate_incomplete")
        if set(after.collected) != set(prepared.baseline.collected):
            raise VerificationError("test_collection_changed")
        if any(after.states.get(t) != "passed" for t in policy.target_test_ids):
            raise VerificationError("target_not_fixed")
        if any(after.states.get(t) != "passed" for t, state in prepared.baseline.states.items() if state == "passed"):
            raise VerificationError("regression")
        # Other pre-existing failures may remain, but cannot disappear through skip/xfail.
        if any(after.states.get(t) in {"skipped", "xpassed"} and after.states.get(t) != state
               for t, state in prepared.baseline.states.items()):
            raise VerificationError("new_skip_or_xfail")
        if (await _git(["rev-parse", "HEAD"], prepared.verification_repo, ctx) != candidate_commit
                or await _git(["status", "--porcelain", "--untracked-files=all"], prepared.verification_repo, ctx)):
            raise VerificationError("test_changed_verified_tree")
        result.status = "passed"
        result.reason = "target_fixed_without_regressions"
        result.verified_commit = candidate_commit
    except VerificationError as exc:
        result.status, result.reason = "failed", str(exc)
    return _save(result, ctx)


def failed_verification(reason: str, ctx: RunContext, base_commit: str | None = None) -> VerificationResult:
    return _save(VerificationResult(status="unknown", reason=reason, base_commit=base_commit), ctx)
