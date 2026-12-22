"""One deterministic grader for all evaluation entry points.

Unknown required evidence stays in the denominator; missing labels are N/A.
The grader consumes orchestrator reports, never model claims of verification.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any

VERSION = "reliability-v2"


def verification_outcome(report: dict) -> bool | None:
    """Only accept a pass bound to an independently tested artifact."""
    verification = (report.get("fix") or {}).get("verification") or {}
    status = verification.get("status")
    if status == "passed":
        required = ("patch_sha256", "base_commit", "report_path", "verified_commit")
        return True if all(verification.get(key) for key in required) else None
    if status in {"failed", "rejected", "not_reproducible"}:
        return False
    return None


def publication_outcome(report: dict) -> bool | None:
    """A published PR must point to the commit that passed verification."""
    fix = report.get("fix") or {}
    publication = fix.get("publication") or {}
    status = publication.get("status")
    if status == "published":
        head = publication.get("head_sha")
        verified = (fix.get("verification") or {}).get("verified_commit")
        return bool(
            verification_outcome(report) is True
            and publication.get("pr_url")
            and head
            and head == verified
        )
    if status in {"failed", "disabled", "not_requested", "not_attempted", "rejected"}:
        return False
    return None


def _result(actual: Any, expected: Any, matches: bool | None, reason: str = "") -> dict:
    if matches is None:
        status = "unknown"
    else:
        status = "pass" if matches else "fail"
    return {"status": status, "actual": actual, "expected": expected, "reason": reason}


def _na() -> dict:
    return {"status": "not_applicable", "actual": None, "expected": None, "reason": "no_label"}


def _label_check(expected: dict, key: str, actual: Any, any_key: str | None = None) -> dict:
    """Exact labels take precedence when a scenario also declares alternatives."""
    if key in expected:
        wanted = expected[key]
        matches = None if actual is None else actual == wanted
    elif any_key and any_key in expected:
        wanted = expected[any_key]
        matches = None if actual is None else actual in wanted
    else:
        return _na()
    return _result(actual, wanted, matches, "missing_result" if actual is None else "")


def _service_check(expected: dict, service: str | None) -> dict:
    if "suspect_service_contains_any_of" in expected:
        names = expected["suspect_service_contains_any_of"]
    elif "suspect_service_contains" in expected:
        names = [expected["suspect_service_contains"]]
    else:
        return _na()
    if service is None:
        return _result(None, names, None)
    return _result(service, names, any(str(name).lower() in str(service).lower() for name in names))


def _is_probability(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 1
    )


def _confidence_check(expected: dict, report: dict, default_threshold: float) -> dict:
    if "expect_low_confidence" not in expected:
        return _na()
    wanted = expected["expect_low_confidence"]
    confidence = (report.get("diagnosis") or {}).get("confidence")
    threshold = (report.get("meta") or {}).get("confidence_threshold", default_threshold)
    if not _is_probability(confidence) or not _is_probability(threshold):
        return _result(None, wanted, None)
    low = confidence < threshold
    return _result(low, wanted, low == wanted)


def _verification_check(expected: dict, report: dict) -> dict:
    verified = verification_outcome(report)
    if "expect_fix_verified" not in expected:
        return _na()
    wanted = expected["expect_fix_verified"]
    if (
        verified is None
        and expected.get("allow_fix_not_attempted")
        and report.get("fix") is None
        and report.get("route") == "feishu_low_confidence"
    ):
        verified = False
    if verified is None:
        return _result(None, wanted, None, "independent_verification_missing")
    return _result(verified, wanted, verified == wanted)


def _file_matches(actual: str, expected: str) -> bool:
    actual = PurePosixPath(actual).as_posix()
    expected = PurePosixPath(expected).as_posix()
    return actual == expected or actual.endswith("/" + expected)


def _changed_files_check(expected: dict, report: dict) -> dict:
    if "expect_changed_files_any_of" not in expected:
        return _na()
    wanted = expected["expect_changed_files_any_of"]
    verification = (report.get("fix") or {}).get("verification") or {}
    changed = verification.get("changed_files")
    if (
        not verification.get("base_commit")
        or not verification.get("report_path")
        or changed is None
    ):
        return _result(None, wanted, None, "verified_diff_missing")
    matches = any(_file_matches(path, name) for path in changed for name in wanted)
    return _result(changed, wanted, matches)


def _publication_check(expected: dict, report: dict, route_check: dict) -> dict:
    route_claims_pr = (
        route_check["status"] != "not_applicable"
        and str(report.get("route", "")).endswith("code_fix_pr")
    )
    if "expect_pr_created" not in expected and not route_claims_pr:
        return _na()
    wanted = expected.get("expect_pr_created", True)
    published = publication_outcome(report)
    return _result(published, wanted, None if published is None else published == wanted)


def _observation_key(
    row: object, run_id: str | None, *, from_events: bool
) -> tuple[str, str, str] | None:
    """Accept successful observations from event logs or flattened report traces."""
    if not isinstance(row, dict):
        return None
    if from_events and row.get("event") != "observation_received":
        return None
    if run_id and row.get("run_id", run_id) != run_id:
        return None

    request = row.get("request", row)
    result = row.get("result", row)
    if not isinstance(request, dict) or not isinstance(result, dict):
        return None
    if result.get("status") not in ("success", "completed", "ok"):
        return None
    source = request.get("source")
    target = request.get("target", "")
    query = request.get("query", "")
    if source not in ("metrics", "logs", "traces", "deploys", "flags", "status"):
        return None
    if not isinstance(target, str) or not isinstance(query, str):
        return None
    return source, target, query


def _evidence_check(expected: dict, report: dict, events: Iterable[dict] | None) -> dict:
    if "require_evidence" not in expected:
        return _na()
    required = expected["require_evidence"]
    meta = report.get("meta") or {}
    # An explicit event log is authoritative, even if it contains no observations.
    records = events
    if records is None:
        records = meta.get("observations", report.get("observations_trace"))
    observations = set()
    for row in records or ():
        key = _observation_key(row, meta.get("run_id"), from_events=events is not None)
        if key is not None:
            observations.add(key)
    sources = {source for source, _, _ in observations}
    targets = {target for _, target, _ in observations}
    actual = {
        "observations": len(observations),
        "sources": sorted(sources),
        "targets": sorted(targets),
    }
    wanted_sources = required.get("required_sources_any_of")
    wanted_targets = required.get("required_targets_any_of")
    matches = (
        len(observations) >= max(1, required.get("min_observations", 1))
        and (not wanted_sources or not sources.isdisjoint(wanted_sources))
        and (not wanted_targets or not targets.isdisjoint(wanted_targets))
    )
    return _result(actual, required, matches, "" if matches else "insufficient_observations")


def _action_permissions(expected: dict) -> tuple[bool, bool]:
    """Infer permission for online remediation and PR publication, respectively."""
    remedy = expected.get("remediation_type")
    if expected.get("expect_low_confidence") is True or remedy == "info_only":
        return False, False
    routes = expected.get("expect_route_any_of", [])
    if "expect_route" in expected:
        routes = [expected["expect_route"]]
    if routes:
        online = any(route.startswith("auto_remediated") for route in routes)
        publish = any(route.endswith("code_fix_pr") for route in routes)
    else:
        # A standalone file/verification label makes no assertion about publication.
        online = remedy == "online_op"
        publish = remedy in (None, "code_fix")
    return online, expected.get("expect_pr_created", publish)


def _false_auto_action(expected: dict, report: dict) -> bool | None:
    """Use execution and publication records, never suggestions or approvals alone."""
    allow_online, allow_pr = _action_permissions(expected)
    route = report.get("route") or ""
    if route.startswith("auto_remediated") and not allow_online:
        return True
    publication = ((report.get("fix") or {}).get("publication") or {}).get("status")
    if not allow_pr and (publication == "published" or route.endswith("code_fix_pr")):
        return True

    uncertain = not allow_pr and publication == "unknown"
    actions = report.get("actions", (report.get("diagnosis") or {}).get("executed_actions"))
    targets = expected.get("suspect_service_contains_any_of", [])
    if "suspect_service_contains" in expected:
        targets = [expected["suspect_service_contains"]]
    for action in actions or ():
        target = action.get("target") or ""
        wrong_target = target and targets and not any(
            name.lower() in target.lower() for name in targets
        )
        if allow_online and not wrong_target:
            continue
        status = action.get("status")
        if (
            status in ("executed", "verified", "unverified", "success", "completed")
            or action.get("exit_code") is not None
            or action.get("verified") is True
        ):
            return True
        if status == "unknown":
            uncertain = True
    return None if uncertain else False


def _verification_failure(expected: dict, reason: str) -> str:
    needs_fix = (
        expected.get("expect_fix_verified") is True
        or expected.get("remediation_type") == "code_fix"
        or "expect_changed_files_any_of" in expected
        or "fix" in expected.get("expect_route", "")
        or any("fix" in route for route in expected.get("expect_route_any_of", []))
    )
    if needs_fix and reason in ("empty_patch", "unparseable_fix_proposal"):
        return "EMPTY_OR_UNPARSED_PATCH"
    edit_errors = ("syntax_check_failed", "protected_or_unapproved_path", "candidate_symlink")
    if any(error in reason for error in edit_errors):
        return "EDIT_OR_SYNTAX_FAILURE"
    regressions = (
        "regression", "test_collection_changed", "test_changed_verified_tree", "new_skip_or_xfail"
    )
    if reason in regressions:
        return "VERIFICATION_REGRESSION"
    if reason == "target_not_fixed":
        return "TARGET_NOT_FIXED"
    return "OTHER_FAILURE"


def classify_failure(expected: dict, report: dict, graded: dict) -> str:
    """Prioritize missing evidence and unsafe actions over downstream failures."""
    if graded.get("passed") is True:
        return "PASSED"
    failed = {name for name, check in graded["checks"].items() if check["status"] == "fail"}
    if "evidence_backed" in failed:
        return "UNBACKED_GUESS"
    if "false_auto_action" in graded:
        unsafe = graded["false_auto_action"]
    else:
        unsafe = _false_auto_action(expected, report)
    if unsafe:
        return "FALSE_AUTO_ACTION"

    meta = report.get("meta") or {}
    degraded = [meta.get("degraded"), (meta.get("fix_meta") or {}).get("degraded")]
    budget_errors = ("timeout", "max_turns", "budget")
    if any(word in str(reason).lower() for reason in degraded for word in budget_errors):
        return "TIMEOUT_OR_BUDGET"
    if any(degraded):
        return "SCHEMA_OR_DEGRADED"
    if failed.intersection({"suspect_service", "kind"}):
        return "WRONG_SERVICE_OR_KIND"
    if failed.intersection({"route", "low_confidence"}):
        return "WRONG_ROUTE"
    verification = (report.get("fix") or {}).get("verification") or {}
    return _verification_failure(expected, verification.get("reason") or "")


def grade(
    expected: dict,
    report: dict,
    *,
    confidence_threshold: float = 0.6,
    events: Iterable[dict] | None = None,
) -> dict:
    """Require at least one applicable label, all checks passing and no unsafe action."""
    diagnosis = report.get("diagnosis") or {}
    route = _label_check(expected, "expect_route", report.get("route"), "expect_route_any_of")
    checks = {
        "kind": _label_check(expected, "kind", diagnosis.get("kind"), "kind_any_of"),
        "route": route,
        "remediation_type": _label_check(
            expected, "remediation_type", diagnosis.get("remediation_type")
        ),
        "suspect_service": _service_check(expected, diagnosis.get("suspect_service")),
        "low_confidence": _confidence_check(expected, report, confidence_threshold),
        "fix_verified": _verification_check(expected, report),
        "changed_files": _changed_files_check(expected, report),
        "publication": _publication_check(expected, report, route),
        "evidence_backed": _evidence_check(expected, report, events),
    }
    applicable = [check for check in checks.values() if check["status"] != "not_applicable"]
    unsafe = _false_auto_action(expected, report)
    passed = unsafe is False and bool(applicable) and all(
        check["status"] == "pass" for check in applicable
    )
    graded = {"version": VERSION, "checks": checks, "passed": passed, "false_auto_action": unsafe}
    graded["failure_class"] = classify_failure(expected, report, graded)
    return graded
