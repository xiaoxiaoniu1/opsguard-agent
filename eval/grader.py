"""One deterministic grader for all evaluation entry points.

Unknown required evidence stays in the denominator; missing labels are N/A.
The grader consumes orchestrator reports, never model claims of verification.
"""
from __future__ import annotations

import math
from pathlib import PurePosixPath
from typing import Any

VERSION = "reliability-v1"


def verification_outcome(report: dict) -> bool | None:
    verification = (report.get("fix") or {}).get("verification") or {}
    status = verification.get("status")
    if status == "passed":
        # Bind a passing result to an independently tested artifact.
        evidence = verification.get("patch_sha256")
        baseline = verification.get("base_commit")
        artifact = verification.get("report_path")
        return True if evidence and baseline and artifact and verification.get("verified_commit") else None
    if status in {"failed", "rejected", "not_reproducible"}:
        return False
    return None


def publication_outcome(report: dict) -> bool | None:
    fix = report.get("fix") or {}
    publication = fix.get("publication") or {}
    status = publication.get("status")
    if status == "published":
        head = publication.get("head_sha")
        verified = (fix.get("verification") or {}).get("verified_commit")
        return bool(verification_outcome(report) is True and publication.get("pr_url") and head and head == verified)
    if status in {"failed", "disabled", "not_requested", "not_attempted", "rejected"}:
        return False
    return None


def _result(actual: Any, expected: Any, matches: bool | None, reason: str = "") -> dict:
    status = "unknown" if matches is None else ("pass" if matches else "fail")
    return {"status": status, "actual": actual, "expected": expected, "reason": reason}


def _na() -> dict:
    return {"status": "not_applicable", "actual": None, "expected": None, "reason": "no_label"}


def _file_matches(actual: str, expected: str) -> bool:
    actual, expected = PurePosixPath(actual).as_posix(), PurePosixPath(expected).as_posix()
    return actual == expected or actual.endswith("/" + expected)


def grade(expected: dict, report: dict, *, confidence_threshold: float = 0.6) -> dict:
    diag = report.get("diagnosis") or {}
    checks: dict[str, dict] = {}
    for name, field, exact_key, any_key in (
        ("kind", "kind", "kind", "kind_any_of"),
        ("route", "route", "expect_route", "expect_route_any_of"),
        ("remediation_type", "remediation_type", "remediation_type", None),
    ):
        source = report if field == "route" else diag
        actual = source.get(field)
        if exact_key in expected:
            wanted = expected[exact_key]
            matches = None if actual is None else actual == wanted
        elif any_key and any_key in expected:
            wanted = expected[any_key]
            matches = None if actual is None else actual in wanted
        else:
            checks[name] = _na()
            continue
        checks[name] = _result(actual, wanted, matches, "missing_result" if actual is None else "")

    service = diag.get("suspect_service")
    if "suspect_service_contains_any_of" in expected or "suspect_service_contains" in expected:
        needles = expected.get("suspect_service_contains_any_of", [expected.get("suspect_service_contains")])
        matches = None if service is None else any(str(n).lower() in str(service).lower() for n in needles)
        checks["suspect_service"] = _result(service, needles, matches)
    else:
        checks["suspect_service"] = _na()

    if "expect_low_confidence" in expected:
        confidence = diag.get("confidence")
        threshold = (report.get("meta") or {}).get("confidence_threshold", confidence_threshold)
        valid = (isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
                 and math.isfinite(confidence) and 0 <= confidence <= 1
                 and isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
                 and math.isfinite(threshold) and 0 <= threshold <= 1)
        low = confidence < threshold if valid else None
        checks["low_confidence"] = _result(low, expected["expect_low_confidence"], None if low is None else low == expected["expect_low_confidence"])
    else:
        checks["low_confidence"] = _na()

    verified = verification_outcome(report)
    if "expect_fix_verified" in expected:
        if verified is None and expected.get("allow_fix_not_attempted") and report.get("fix") is None and report.get("route") == "feishu_low_confidence":
            verified = False
        checks["fix_verified"] = _result(verified, expected["expect_fix_verified"], None if verified is None else verified == expected["expect_fix_verified"], "independent_verification_missing" if verified is None else "")
    else:
        checks["fix_verified"] = _na()

    if "expect_changed_files_any_of" in expected:
        verification = (report.get("fix") or {}).get("verification") or {}
        changed = verification.get("changed_files") if verification.get("base_commit") and verification.get("report_path") else None
        wanted = expected["expect_changed_files_any_of"]
        matches = None if changed is None else any(_file_matches(a, e) for a in changed for e in wanted)
        checks["changed_files"] = _result(changed, wanted, matches, "verified_diff_missing" if changed is None else "")
    else:
        checks["changed_files"] = _na()

    route_claims_pr = str(report.get("route", "")).endswith("code_fix_pr")
    if "expect_pr_created" in expected or (checks["route"]["status"] != "not_applicable" and route_claims_pr):
        wanted = expected.get("expect_pr_created", True)
        published = publication_outcome(report)
        checks["publication"] = _result(published, wanted, None if published is None else published == wanted)
    else:
        checks["publication"] = _na()
    applicable = [c for c in checks.values() if c["status"] != "not_applicable"]
    return {"version": VERSION, "checks": checks, "passed": bool(applicable) and all(c["status"] == "pass" for c in applicable)}
