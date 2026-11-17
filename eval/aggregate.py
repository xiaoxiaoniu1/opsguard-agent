"""Aggregate one compatible experiment; never merge different manifests silently."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from eval.grader import VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = REPO_ROOT / "reports"


def _finite_nonnegative(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _safe_div(numer: float, denom: float) -> float | None:
    return round(numer / denom, 4) if denom else None


def _load_rows(paths: list[Path]) -> list[dict]:
    return [json.loads(line) for path in paths for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _aggregate(rows: list[dict]) -> dict:
    if any(r.get("grade_version") != VERSION for r in rows):
        raise ValueError("incompatible or missing grader version; regenerate reports with the current grader")
    targets = [r for r in rows if r.get("record_type", "target") == "target"]
    per_scenario: dict[str, int] = defaultdict(int)
    for row in targets:
        per_scenario[row["scenario"]] += 1
    effectiveness, denominators, unknowns = {}, {}, {}
    for metric, check_name in (("service_accuracy", "suspect_service"), ("kind_accuracy", "kind"), ("route_accuracy", "route"), ("code_location_accuracy", "changed_files")):
        applicable = [r["checks"][check_name] for r in targets if r["checks"][check_name]["status"] != "not_applicable"]
        effectiveness[metric] = _safe_div(sum(c["status"] == "pass" for c in applicable), len(applicable))
        denominators[metric] = len(applicable)
        unknowns[metric] = sum(c["status"] == "unknown" for c in applicable)
    repair_tasks = [r for r in targets if r.get("repair_task")]
    triggered = [r for r in targets if r.get("triggered_code_fix")]
    verified = [r for r in triggered if r.get("fix_verified") is True]
    for name, subset, field in (("fix_success_rate", repair_tasks, "fix_verified"), ("triggered_fix_success_rate", triggered, "fix_verified"), ("pr_submission_rate", verified, "pr_created")):
        effectiveness[name] = _safe_div(sum(r.get(field) is True for r in subset), len(subset))
        denominators[name] = len(subset)
        unknowns[name] = sum(r.get(field) is None for r in subset)
    latencies = [r["total_latency_s"] for r in targets if _finite_nonnegative(r.get("total_latency_s"))]
    p50 = round(statistics.median(latencies), 3) if latencies else None
    effectiveness.update(total_latency_seconds_p50=p50, total_latency_minutes_p50=round(p50 / 60, 3) if p50 is not None else None)
    denominators["total_latency_p50"] = len(latencies)
    known_cost = 0.0
    unknown_costs = 0
    for row in rows:
        cost = row.get("cost_usd")
        if _finite_nonnegative(cost) and row.get("cost_known", True):
            known_cost += cost
        else:
            unknown_costs += 1
            subtotal = row.get("known_cost_subtotal_usd")
            if _finite_nonnegative(subtotal):
                known_cost += subtotal
    return {
        "rows": len(targets), "dependency_rows": len(rows) - len(targets),
        "scenarios_total": len(per_scenario),
        "runs_per_scenario_avg": _safe_div(len(targets), len(per_scenario)),
        "effectiveness": effectiveness, "denominators": denominators, "unknowns": unknowns,
        "per_scenario_runs": dict(per_scenario),
        "cost": {"known_total_usd": known_cost, "unknown_runs": unknown_costs, "total_usd": None if unknown_costs else known_cost, "includes_dependencies": True},
    }


def build_report(paths: list[Path]) -> dict:
    rows = _load_rows(paths)
    manifests = {r.get("manifest_id") for r in rows}
    if rows and (None in manifests or "" in manifests or len(manifests) != 1):
        raise ValueError("cannot aggregate missing or different experiment manifests")
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "manifest_id": next(iter(manifests)) if manifests else None,
        "grade_version": VERSION,
        "sources": [p.name for p in paths],
        **_aggregate(rows),
    }


def write_report(out: dict, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _resolve_paths(reports_dir: Path, explicit_input: str | None) -> tuple[list[Path], Path]:
    if explicit_input:
        path = Path(explicit_input)
        return [path], path.parent
    direct = sorted(reports_dir.glob("multi_run_*.jsonl"))
    if direct:
        return direct, reports_dir
    experiments = sorted(reports_dir.glob("experiment_*"))
    if experiments:
        return sorted(experiments[-1].glob("multi_run_*.jsonl")), experiments[-1]
    return [], reports_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate one compatible AIOps experiment")
    parser.add_argument("--input")
    parser.add_argument("--reports-dir", default=str(DEFAULT_REPORTS_DIR))
    parser.add_argument("--output")
    args = parser.parse_args()
    paths, default_dir = _resolve_paths(Path(args.reports_dir), args.input)
    if not paths:
        raise SystemExit("No experiment JSONL found; run eval.multi_run first")
    out = build_report(paths)
    output = Path(args.output) if args.output else default_dir / "metrics.json"
    write_report(out, output)
    print(f"[aggregate] wrote {output}")


if __name__ == "__main__":
    main()
