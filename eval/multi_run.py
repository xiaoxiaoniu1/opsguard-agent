"""Durable repeated evaluation with per-repeat dedup and read-only empty memory.

Environment reset is an external precondition; environment_id records the supplied
snapshot identity, not a claim that this driver reset live services.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from agent.evolution.registry import configured_policy, policy_hashes
from eval import metrics
from eval.aggregate import build_report, sha256_file, write_report
from eval.grader import VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_PATH = Path(__file__).parent / "expected.json"


def manifest_digest(payload: object) -> str:
    """Internal manifests retain UTF-8 characters and default JSON spacing."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


_digest = manifest_digest


def _input_record(path: str | Path, *, policy: bool = False) -> dict:
    if not path:
        return {"sha256": None, "configured": False}
    raw = Path(path).read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("evaluation snapshot and verification policy must be JSON objects")
    record = {"sha256": hashlib.sha256(raw).hexdigest(), "configured": True}
    if policy:
        record["fixture_base_commit"] = data.get("base_commit")
    return record


def _dependency_versions() -> dict:
    dependencies = {}
    for name in ("claude-agent-sdk", "pytest", "pydantic", "python-dotenv"):
        try:
            dependencies[name] = version(name)
        except PackageNotFoundError:
            dependencies[name] = None
    return dependencies


def _default_snapshot_path(expected: dict, names: list[str]) -> str | Path:
    from agent import config
    return "" if all("snapshot" in expected[name] for name in names) else config.EVAL_OBSERVATIONS_PATH


def build_manifest(expected: dict, names: list[str], default_runs: int, environment_id: str,
                   *, evolution_policy=None, scripted=False) -> dict:
    from agent import config
    evolution_policy = evolution_policy or configured_policy()
    files = policy_hashes(evolution_policy) if evolution_policy else {}
    for dirname in (("agent", "eval") if evolution_policy else ("agent", "eval", ".claude/skills")):
        for path in sorted((REPO_ROOT / dirname).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in {".py", ".json", ".md"}:
                files[str(path.relative_to(REPO_ROOT))] = sha256_file(path)
    alerts = {name: sha256_file(REPO_ROOT / exp["alert"]) for name, exp in expected.items()}
    manifest = {
        "grade_version": VERSION, "code_and_skill_hashes": files,
        "expected": expected, "alert_hashes": alerts, "scenarios": names,
        "default_runs": default_runs, "model": config.MODEL,
        "role_models": {"diagnose": config.DIAGNOSE_MODEL, "fix": config.FIX_MODEL},
        "python": sys.version.split()[0], "platform": platform.platform(),
        "memory_snapshot": "empty", "memory_read": False, "memory_write": False,
        "external_actions": False, "environment_id": environment_id,
        "environment_reset": "caller_responsibility",
        "observation_snapshot": _input_record(_default_snapshot_path(expected, names)),
        "scenario_snapshots": {
            name: _input_record(REPO_ROOT / expected[name]["snapshot"])
            for name in names if "snapshot" in expected[name]
        },
        "verification_policy": _input_record(getattr(config, "VERIFICATION_POLICY_PATH", ""), policy=True),
        "dependencies": _dependency_versions(),
        "settings": {name: getattr(config, name, None) for name in (
            "CONFIDENCE_THRESHOLD", "DIAGNOSE_MAX_TURNS", "DIAGNOSE_TIMEOUT_S",
            "FIX_MAX_TURNS", "FIX_TIMEOUT_S", "SCHEMA_RETRY_MAX",
            "TASK_TIMEOUT_S", "TASK_MAX_TURNS", "TASK_MAX_BUDGET_USD",
        )},
    }
    replay = manifest["observation_snapshot"]["configured"] or len(manifest["scenario_snapshots"]) == len(names)
    manifest["mode"] = ("scripted" if scripted or environment_id == "scripted" else
                        "replay" if replay else "live_llm")
    return {**manifest, "manifest_id": manifest_digest(manifest)}


async def run_once(
    alert_path: str, *, dedup_store: dict, runner: Callable | None = None,
    observation_snapshot: dict | None = None, verification_policy=None,
) -> dict:
    """Run one alert in evaluation mode with a private copy of its snapshot."""
    if runner is None:
        from agent.run import run
        runner = run
    path = Path(alert_path)
    if not path.is_absolute():
        path = REPO_ROOT / path
    alert = json.loads(path.read_text(encoding="utf-8"))
    kwargs = {"evaluation": True, "dedup_store": dedup_store}
    if observation_snapshot is not None:
        kwargs["observation_snapshot"] = copy.deepcopy(observation_snapshot)
    if verification_policy is not None:
        kwargs["verification_policy"] = verification_policy
    return await runner(alert, **kwargs)


_run_once = run_once


def _error_report(reason: str, elapsed: float) -> dict:
    return {"route": "evaluation_error", "diagnosis": None, "fix": None,
            "meta": {"degraded": reason, "total_latency_s": elapsed, "total_cost_usd": None}}


async def _run_scenario(
    name: str, exp: dict, exp_all: dict, default_runs: int, *,
    emit: Callable | None = None, manifest_id: str = "test", runner: Callable | None = None,
    observation_snapshot: dict | None = None, verification_policy=None,
) -> list[dict]:
    count = int(exp.get("runs", default_runs))
    if count < 1:
        raise ValueError("runs must be positive")
    rows = []

    def save(scenario: str, expected: dict, report: dict, index: int, kind: str) -> None:
        row = metrics.extract(scenario, expected, report)
        row.update(run_index=index, record_type=kind, parent_scenario=name, manifest_id=manifest_id,
                   ts=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        rows.append(row)
        if emit is not None:
            emit(row)

    async def attempt(scenario: str, expected: dict, index: int, kind: str, store: dict) -> bool:
        """Record each attempt immediately. Only execution errors block a dependent task."""
        started = time.perf_counter()
        try:
            report = await run_once(
                expected["alert"], dedup_store=store, runner=runner,
                observation_snapshot=observation_snapshot, verification_policy=verification_policy,
            )
        except asyncio.CancelledError:
            save(scenario, expected, _error_report("cancelled", time.perf_counter() - started), index, kind)
            raise
        except Exception as exc:
            prefix = "dependency_error" if kind == "dependency" else "run_error"
            error = _error_report(f"{prefix}:{type(exc).__name__}", time.perf_counter() - started)
            save(scenario, expected, error, index, kind)
            return False
        save(scenario, expected, report, index, kind)
        return True

    dependency = exp.get("depends_on")
    for index in range(count):
        # Share only within a dependency and its target, never across repeats.
        dedup_store: dict = {}
        if dependency and not await attempt(dependency, exp_all[dependency], index, "dependency", dedup_store):
            save(name, exp, _error_report("dependency_failed", 0.0), index, "target")
            continue
        await attempt(name, exp, index, "target", dedup_store)
    return rows


async def execute_experiment(
    expected: dict, names: list[str], *, default_runs: int, reports_dir: Path,
    environment_id: str, runner: Callable | None = None,
) -> Path:
    if default_runs < 1:
        raise ValueError("runs must be positive")
    unknown = set(names) - expected.keys()
    if unknown:
        raise ValueError(f"unknown scenarios: {sorted(unknown)}")
    evolution = configured_policy()
    manifest = build_manifest(expected, names, default_runs, environment_id, evolution_policy=evolution,
                              scripted=runner is not None)
    if evolution and runner is None:
        from agent.agents.diagnose import new_context
        from agent.run import run

        async def frozen_runner(alert, **kwargs):
            ctx = new_context(evaluation=True)
            ctx.evolution_policy = evolution
            return await run(alert, ctx=ctx, **kwargs)

        runner = frozen_runner
    from agent import config
    snapshot_path = _default_snapshot_path(expected, names)
    policy_path = getattr(config, "VERIFICATION_POLICY_PATH", "")
    snapshot_bytes = Path(snapshot_path).read_bytes() if snapshot_path else None
    snapshot = json.loads(snapshot_bytes) if snapshot_bytes is not None else {}
    if snapshot_bytes is not None and hashlib.sha256(snapshot_bytes).hexdigest() != manifest["observation_snapshot"]["sha256"]:
        raise ValueError("observation_snapshot changed during experiment setup")
    snapshots = {}
    for name, record in manifest.get("scenario_snapshots", {}).items():
        raw = (REPO_ROOT / expected[name]["snapshot"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise ValueError(f"{name}: scenario snapshot changed during experiment setup")
        snapshots[name] = json.loads(raw)
    # Load once per experiment; reject files changed between hashing and loading.
    for path, key in ((snapshot_path, "observation_snapshot"), (policy_path, "verification_policy")):
        if path and _input_record(path, policy=key == "verification_policy") != manifest[key]:
            raise ValueError(f"{key} changed during experiment setup")
    policy = None
    if policy_path:
        from agent.core.verification import load_policy
        policy = load_policy(policy_path)
        if _input_record(policy_path, policy=True) != manifest["verification_policy"]:
            raise ValueError("verification_policy changed during experiment setup")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    run_dir = reports_dir / f"experiment_{stamp}_{uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=False)
    write_report(manifest, run_dir / "manifest.json")
    output = run_dir / f"multi_run_{stamp}.jsonl"
    with output.open("x", encoding="utf-8") as stream:
        def emit(row: dict) -> None:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
        try:
            for name in names:
                await _run_scenario(name, expected[name], expected, default_runs, emit=emit,
                                    manifest_id=manifest["manifest_id"], runner=runner,
                                    observation_snapshot=snapshots.get(name, snapshot), verification_policy=policy)
        finally:
            stream.flush()
            # Partial runs and cancellations still have a usable aggregate.
            write_report(build_report([output]), run_dir / "metrics.json")
    print(f"[eval] wrote {output}")
    return run_dir


async def _main(args: argparse.Namespace) -> None:
    expected = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    await execute_experiment(expected, args.only or list(expected), default_runs=args.runs,
                             reports_dir=Path(args.reports_dir), environment_id=args.environment_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="AIOps repeated evaluation; memory and external actions disabled")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--environment-id", default="local-unverified")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
