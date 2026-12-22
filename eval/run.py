"""Single-pass evaluation using the same driver and grader as repeated runs."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from eval.grader import grade

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_PATH = Path(__file__).parent / "expected.json"


def _check(name: str, exp: dict, report: dict) -> dict[str, Any]:
    result = grade(exp, report)
    meta = report.get("meta") or {}
    fields = (
        "attempts", "usage", "cost_usd", "total_cost_usd", "task_cost_usd",
        "task_cost_known", "known_cost_subtotal_usd", "degraded", "total_latency_s",
    )
    return {**result, "cost": {field: meta.get(field) for field in fields}}


async def _run_one(name: str, exp: dict) -> dict[str, Any]:
    from eval.multi_run import run_once
    snapshot = json.loads((REPO_ROOT / exp["snapshot"]).read_bytes()) if "snapshot" in exp else None
    report = await run_once(exp["alert"], dedup_store={}, observation_snapshot=snapshot)
    return _check(name, exp, report)


def _validate_inputs(name: str, expected: dict, *, contrastive: bool) -> None:
    alert_path = REPO_ROOT / expected["alert"]
    if not alert_path.is_file():
        raise FileNotFoundError(alert_path)
    json.loads(alert_path.read_text(encoding="utf-8"))
    if not contrastive:
        return
    if not expected.get("snapshot") or not expected.get("require_evidence"):
        raise ValueError(f"{name}: missing snapshot or evidence requirements")
    snapshot = json.loads((REPO_ROOT / expected["snapshot"]).read_bytes())
    if not isinstance(snapshot, dict) or not snapshot:
        raise ValueError(f"{name}: expected a nonempty observation snapshot")
    for key in snapshot:
        try:
            request = json.loads(key)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name}: invalid observation key") from exc
        if not isinstance(request, dict) or set(request) != {"source", "target", "query"}:
            raise ValueError(f"{name}: invalid observation key")
        if key != json.dumps(request, sort_keys=True, ensure_ascii=False):
            raise ValueError(f"{name}: invalid observation key encoding")


async def _main(args: argparse.Namespace) -> None:
    contrastive = getattr(args, "contrastive", False)
    path = EXPECTED_PATH.with_name("contrastive_expected.json") if contrastive else EXPECTED_PATH
    expected = json.loads(path.read_text(encoding="utf-8"))
    names = args.only or list(expected)
    unknown = set(names) - expected.keys()
    if unknown:
        raise ValueError(f"unknown scenarios: {sorted(unknown)}")
    if args.dry_run:
        for name in names:
            _validate_inputs(name, expected[name], contrastive=contrastive)
        inputs = "scenarios, alerts and observation snapshots" if contrastive else "scenarios and alert files"
        print(f"[eval] {len(names)} {inputs} validated; no Agent calls")
        return
    # Delegate execution, dependency seeding and durable output to one driver.
    from eval.multi_run import execute_experiment
    once = {name: {**exp, "runs": 1} for name, exp in expected.items()}
    await execute_experiment(once, names, default_runs=1, reports_dir=Path(args.reports_dir), environment_id=args.environment_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="AIOps evaluation (external actions disabled)")
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--contrastive", action="store_true", help="Use the nine fixed-snapshot diagnosis cases")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--environment-id", default="local-unverified", help="identity of the reset environment or observation snapshot")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
