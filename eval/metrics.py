"""Flatten trusted outcomes; all correctness decisions come from grader.grade."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from eval.aggregate import is_finite_nonnegative
from eval.grader import grade, publication_outcome, verification_outcome


def _value(check: dict) -> bool | None:
    return None if check["status"] == "not_applicable" else check["status"] == "pass"


def extract(scenario: str, exp: dict, report: dict, *, events: Iterable[dict] | None = None) -> dict[str, Any]:
    graded = grade(exp, report, events=events)
    checks = graded["checks"]
    meta = report.get("meta") or {}
    fix_meta = meta.get("fix_meta") or {}
    # Key presence matters: an explicitly unknown task total must never fall
    # back to a known diagnosis-only amount and hide an unknown repair call.
    if "task_cost_usd" in meta:
        cost = meta["task_cost_usd"]
    elif "total_cost_usd" in meta:
        cost = meta["total_cost_usd"]
    else:
        cost = meta.get("cost_usd")
    cost_known = bool(is_finite_nonnegative(cost) and meta.get("task_cost_known", True))
    subtotal = meta.get("known_cost_subtotal_usd", cost if cost_known else None)
    return {
        "scenario": scenario,
        "route": report.get("route"),
        "grade_version": graded["version"],
        "checks": checks,
        "passed": graded["passed"],
        "failure_class": graded["failure_class"],
        "evidence_backed": _value(checks["evidence_backed"]),
        "false_auto_action": graded["false_auto_action"],
        "service_ok": _value(checks["suspect_service"]),
        "kind_ok": _value(checks["kind"]),
        "route_ok": _value(checks["route"]),
        "triggered_code_fix": report.get("fix") is not None,
        "repair_task": exp.get("expect_fix_verified") is True,
        "fix_verified": verification_outcome(report),
        "changed_files_hit": _value(checks["changed_files"]),
        "diag_latency_s": meta.get("latency_s"),
        "fix_latency_s": fix_meta.get("latency_s"),
        "total_latency_s": meta.get("total_latency_s"),
        "task_turns": meta.get("task_turns"),
        "pr_created": publication_outcome(report),
        "cost_usd": cost,
        "cost_known": cost_known,
        "known_cost_subtotal_usd": subtotal,
        "degraded": meta.get("degraded"),
        "run_id": meta.get("run_id"),
    }
