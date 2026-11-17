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
    return {**result, "cost": {k: meta.get(k) for k in ("attempts", "usage", "cost_usd", "total_cost_usd", "task_cost_usd", "task_cost_known", "known_cost_subtotal_usd", "degraded", "total_latency_s")}}


async def _run_one(name: str, exp: dict) -> dict[str, Any]:
    from eval.multi_run import _run_once
    report = await _run_once(exp["alert"], dedup_store={})
    return _check(name, exp, report)


async def _main(args: argparse.Namespace) -> None:
    expected = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    names = args.only or list(expected)
    unknown = set(names) - expected.keys()
    if unknown:
        raise ValueError(f"unknown scenarios: {sorted(unknown)}")
    if args.dry_run:
        for name in names:
            p = REPO_ROOT / expected[name]["alert"]
            if not p.is_file():
                raise FileNotFoundError(p)
            json.loads(p.read_text(encoding="utf-8"))
        print(f"[eval] {len(names)} scenarios and alert files validated; no Agent calls")
        return
    # Delegate execution, dependency seeding and durable output to one driver.
    from eval.multi_run import execute_experiment
    once = {name: {**exp, "runs": 1} for name, exp in expected.items()}
    await execute_experiment(once, names, default_runs=1, reports_dir=Path(args.reports_dir), environment_id=args.environment_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="AIOps evaluation (external actions disabled)")
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--environment-id", default="local-unverified", help="identity of the reset environment or observation snapshot")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
