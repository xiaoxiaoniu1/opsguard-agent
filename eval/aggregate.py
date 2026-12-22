"""Aggregate one compatible experiment; never merge different manifests silently."""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
from tempfile import NamedTemporaryFile

from eval.grader import VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = REPO_ROOT / "reports"


def canonical_digest(value: object) -> str:
    """Hash compact, sorted JSON with ASCII escapes, as in frozen OpenRCA splits."""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """Hash the original file bytes, including line endings."""
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def atomic_write_json(path: Path, value: object) -> None:
    """Publish a complete UTF-8 document by replacing a sibling temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def is_finite_nonnegative(value: object) -> bool:
    """Accept measured counts, costs and durations, excluding boolean flags."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def collect_costs(rows: Iterable[dict]) -> tuple[list[float], int]:
    """Include each full cost or partial subtotal once and count incomplete runs."""
    amounts = []
    unknown = 0
    for row in rows:
        amount = row.get("cost_usd")
        if not (is_finite_nonnegative(amount) and row.get("cost_known", True)):
            unknown += 1
            amount = row.get("known_cost_subtotal_usd")
        if is_finite_nonnegative(amount):
            amounts.append(amount)
    return amounts, unknown


def _safe_div(numer: float, denom: float) -> float | None:
    return round(numer / denom, 4) if denom else None


def _load_rows(paths: list[Path]) -> list[dict]:
    rows = []
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            rows.extend(json.loads(line) for line in stream if line.strip())
    return rows


def _effectiveness(targets: list[dict]) -> dict:
    """Unknown required checks stay in the denominator. Unlabelled checks do not."""
    effectiveness, denominators, unknowns = {}, {}, {}
    for metric, check_name in (
        ("service_accuracy", "suspect_service"),
        ("kind_accuracy", "kind"),
        ("route_accuracy", "route"),
        ("code_location_accuracy", "changed_files"),
        ("evidence_backed_accuracy", "evidence_backed"),
    ):
        counts = Counter(
            row["checks"][check_name]["status"] for row in targets if check_name in row["checks"]
        )
        counts.pop("not_applicable", None)
        denominators[metric] = sum(counts.values())
        effectiveness[metric] = _safe_div(counts["pass"], denominators[metric])
        unknowns[metric] = counts["unknown"]

    repair_tasks = [row for row in targets if row.get("repair_task")]
    triggered = [row for row in targets if row.get("triggered_code_fix")]
    verified = [row for row in triggered if row.get("fix_verified") is True]
    for name, subset, field in (
        ("fix_success_rate", repair_tasks, "fix_verified"),
        ("triggered_fix_success_rate", triggered, "fix_verified"),
        ("pr_submission_rate", verified, "pr_created"),
    ):
        effectiveness[name] = _safe_div(sum(row.get(field) is True for row in subset), len(subset))
        denominators[name] = len(subset)
        unknowns[name] = sum(row.get(field) is None for row in subset)

    latencies = sorted(row["total_latency_s"] for row in targets if is_finite_nonnegative(row.get("total_latency_s")))
    p50 = round(statistics.median(latencies), 3) if latencies else None
    effectiveness["total_latency_seconds_p50"] = p50
    effectiveness["total_latency_minutes_p50"] = round(p50 / 60, 3) if p50 is not None else None
    denominators["total_latency_p50"] = len(latencies)
    # Nearest rank also works for a single completed task.
    effectiveness["total_latency_seconds_p95"] = (
        round(latencies[math.ceil(0.95 * len(latencies)) - 1], 3) if latencies else None
    )
    turns = [row["task_turns"] for row in targets if is_finite_nonnegative(row.get("task_turns"))]
    actions = [row["false_auto_action"] for row in targets if isinstance(row.get("false_auto_action"), bool)]
    effectiveness["avg_task_turns"] = _safe_div(sum(turns), len(turns))
    effectiveness["false_auto_action_rate"] = _safe_div(sum(actions), len(actions))
    for name, values in (
        ("total_latency_seconds_p95", latencies),
        ("avg_task_turns", turns),
        ("false_auto_action_rate", actions),
    ):
        denominators[name] = len(values)
        unknowns[name] = len(targets) - len(values)
    return {"effectiveness": effectiveness, "denominators": denominators, "unknowns": unknowns}


def aggregate_records(rows: list[dict]) -> dict:
    """Score target records only, charging both target and dependency runs."""
    versions = {row.get("grade_version") for row in rows}
    if len(versions) > 1 or not versions.issubset({VERSION, "reliability-v1"}):
        raise ValueError("incompatible or missing grader version; regenerate reports with the current grader")
    targets = [row for row in rows if row.get("record_type", "target") == "target"]
    per_scenario = Counter(row["scenario"] for row in targets)
    amounts, unknown_costs = collect_costs(rows)
    known_cost = sum(amounts, 0.0)
    return {
        "rows": len(targets),
        "dependency_rows": len(rows) - len(targets),
        "scenarios_total": len(per_scenario),
        "runs_per_scenario_avg": _safe_div(len(targets), len(per_scenario)),
        **_effectiveness(targets),
        "failure_class_counts": dict(Counter(row["failure_class"] for row in targets if "failure_class" in row)),
        "per_scenario_runs": dict(per_scenario),
        "cost": {
            "known_total_usd": known_cost,
            "unknown_runs": unknown_costs,
            "total_usd": None if unknown_costs else known_cost,
            "includes_dependencies": True,
        },
    }


# Preserve imports used by older experiment drivers.
_finite_nonnegative = is_finite_nonnegative
_aggregate = aggregate_records


def build_report(paths: list[Path]) -> dict:
    rows = _load_rows(paths)
    manifests = {row.get("manifest_id") for row in rows}
    if rows and (None in manifests or "" in manifests or len(manifests) != 1):
        raise ValueError("cannot aggregate missing or different experiment manifests")
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "manifest_id": next(iter(manifests)) if manifests else None,
        "grade_version": rows[0].get("grade_version") if rows else VERSION,
        "sources": [path.name for path in paths],
        **aggregate_records(rows),
    }


def write_report(out: dict, out_path: Path) -> None:
    atomic_write_json(out_path, out)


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
