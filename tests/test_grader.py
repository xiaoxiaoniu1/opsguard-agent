import json
import tempfile
import unittest
from pathlib import Path

from eval.aggregate import _aggregate, build_report
from eval.grader import grade
from eval.metrics import extract
from eval.run import _check


def verified_report():
    return {
        "route": "code_fix_pr", "diagnosis": {"kind": "deploy_regression", "suspect_service": "recommendation", "confidence": 0.9, "remediation_type": "code_fix"},
        "fix": {"verified": True, "verification": {"status": "passed", "base_commit": "base", "patch_sha256": "patch", "verified_commit": "head", "report_path": "verification.json", "changed_files": ["src/ranking.py"]},
                "publication": {"status": "published", "pr_url": "https://example.invalid/pull/1", "head_sha": "head"}},
        "meta": {"total_latency_s": 5.0, "cost_usd": 0.1},
    }


class GraderTests(unittest.TestCase):
    def test_explicit_false_checked(self):
        result = grade({"expect_fix_verified": False}, verified_report())
        self.assertEqual(result["checks"]["fix_verified"]["status"], "fail")
        self.assertFalse(result["passed"])

    def test_failed_verification_satisfies_explicit_false(self):
        report = {"fix": {"verification": {"status": "failed", "reason": "target_failed"}}}
        self.assertTrue(grade({"expect_fix_verified": False}, report)["passed"])

    def test_model_claim_is_unknown(self):
        report = {"fix": {"verified": True, "pr_url": "https://example.invalid/fake"}}
        result = grade({"expect_fix_verified": True, "expect_pr_created": True}, report)
        self.assertEqual(result["checks"]["fix_verified"]["status"], "unknown")
        self.assertEqual(result["checks"]["publication"]["status"], "unknown")

    def test_missing_verification_artifact_is_unknown(self):
        report = verified_report()
        del report["fix"]["verification"]["report_path"]
        self.assertEqual(grade({"expect_fix_verified": True}, report)["checks"]["fix_verified"]["status"], "unknown")

    def test_missing_labels_are_not_applicable(self):
        result = grade({}, {"diagnosis": {}})
        self.assertTrue(all(c["status"] == "not_applicable" for c in result["checks"].values()))
        self.assertFalse(result["passed"])

    def test_service_any_of_matches_and_rejects(self):
        expected = {"suspect_service_contains_any_of": ["kafka", "fraud"]}
        self.assertTrue(grade(expected, {"diagnosis": {"suspect_service": "Fraud-Detection"}})["passed"])
        self.assertFalse(grade(expected, {"diagnosis": {"suspect_service": "cart"}})["passed"])

    def test_low_confidence_false_and_threshold(self):
        report = {"diagnosis": {"confidence": 0.65}, "meta": {"confidence_threshold": 0.7}}
        self.assertTrue(grade({"expect_low_confidence": True}, report)["passed"])
        self.assertFalse(grade({"expect_low_confidence": False}, report)["passed"])

    def test_nonfinite_confidence_is_unknown(self):
        for value in (float("nan"), float("inf"), -1, 2, True):
            with self.subTest(value=value):
                result = grade({"expect_low_confidence": False}, {"diagnosis": {"confidence": value}})
                self.assertEqual(result["checks"]["low_confidence"]["status"], "unknown")

    def test_nonfinite_cost_and_latency_are_unknown(self):
        row = extract("x", {}, {"meta": {"cost_usd": float("nan"), "total_latency_s": float("inf")}})
        report = _aggregate([row])
        self.assertIsNone(report["cost"]["total_usd"])
        self.assertEqual(report["cost"]["unknown_runs"], 1)
        self.assertIsNone(report["effectiveness"]["total_latency_seconds_p50"])

    def test_unattempted_default_diff_is_unknown(self):
        result = grade({"expect_changed_files_any_of": ["x.py"]}, {"fix": {"verification": {"status": "not_attempted", "changed_files": []}}})
        self.assertEqual(result["checks"]["changed_files"]["status"], "unknown")

    def test_actual_schema_matches_grader(self):
        from agent.core.schema import FixResult, VerificationResult, PublicationResult
        report = verified_report()
        fix = FixResult(verification=VerificationResult(**report["fix"]["verification"]), publication=PublicationResult(**report["fix"]["publication"]))
        report["fix"] = fix.model_dump()
        self.assertTrue(grade({"expect_fix_verified": True, "expect_pr_created": True}, report)["passed"])

    def test_missing_required_result_is_unknown(self):
        result = grade({"kind": "config", "expect_low_confidence": True}, {})
        self.assertEqual(result["checks"]["kind"]["status"], "unknown")
        self.assertEqual(result["checks"]["low_confidence"]["status"], "unknown")

    def test_not_attempted_requires_explicit_policy(self):
        report = {"route": "feishu_low_confidence", "fix": None}
        self.assertFalse(grade({"expect_fix_verified": False}, report)["passed"])
        self.assertTrue(grade({"expect_fix_verified": False, "allow_fix_not_attempted": True}, report)["passed"])

    def test_real_diff_only(self):
        report = {"fix": {"changed_files": ["ranking.py"]}}
        expected = {"expect_changed_files_any_of": ["ranking.py"]}
        self.assertEqual(grade(expected, report)["checks"]["changed_files"]["status"], "unknown")
        self.assertTrue(grade(expected, verified_report())["passed"])
        self.assertFalse(grade({"expect_changed_files_any_of": ["king.py"]}, verified_report())["passed"])

    def test_pr_route_requires_publication_evidence(self):
        report = verified_report()
        report["fix"]["publication"] = {"status": "disabled"}
        result = grade({"expect_route": "code_fix_pr", "expect_fix_verified": True}, report)
        self.assertEqual(result["checks"]["route"]["status"], "pass")
        self.assertEqual(result["checks"]["publication"]["status"], "fail")
        self.assertFalse(result["passed"])

    def test_publication_matches_verified_commit(self):
        report = verified_report()
        self.assertTrue(grade({"expect_pr_created": True}, report)["passed"])
        report["fix"]["publication"]["head_sha"] = "other"
        self.assertFalse(grade({"expect_pr_created": True}, report)["passed"])

    def test_both_entry_points_agree_for_all_label_shapes(self):
        for expected in ({"expect_fix_verified": False}, {"suspect_service_contains_any_of": ["cart"]}, {"expect_low_confidence": True}, {}, {"remediation_type": "code_fix", "expect_route": "code_fix_pr"}):
            with self.subTest(expected=expected):
                one = _check("case", expected, verified_report())
                two = extract("case", expected, verified_report())
                self.assertEqual(one["checks"], two["checks"])
                self.assertEqual(one["passed"], two["passed"])

    def test_task_cost_includes_repair_and_takes_precedence(self):
        report = {"meta": {"cost_usd": 0.1, "fix_meta": {"cost_usd": 0.4},
                           "total_cost_usd": 0.2, "task_cost_usd": 0.5, "task_cost_known": True,
                           "known_cost_subtotal_usd": 0.5}}
        row = extract("repair", {}, report)
        self.assertEqual(row["cost_usd"], 0.5)
        self.assertTrue(row["cost_known"])
        self.assertEqual(_aggregate([row])["cost"]["total_usd"], 0.5)

    def test_unknown_task_cost_does_not_fall_back(self):
        row = extract("repair", {}, {"meta": {"cost_usd": 0.1, "total_cost_usd": 0.2,
                      "task_cost_usd": None, "task_cost_known": False, "known_cost_subtotal_usd": 0.1}})
        self.assertIsNone(row["cost_usd"])
        self.assertFalse(row["cost_known"])
        aggregate = _aggregate([row])
        self.assertIsNone(aggregate["cost"]["total_usd"])
        self.assertEqual(aggregate["cost"]["known_total_usd"], 0.1)
        self.assertEqual(aggregate["cost"]["unknown_runs"], 1)

    def test_cost_fallback_only_when_new_key_absent(self):
        cases = [({"total_cost_usd": 0.3, "cost_usd": 0.1}, 0.3),
                 ({"total_cost_usd": None, "cost_usd": 0.1}, None),
                 ({"cost_usd": 0.1}, 0.1),
                 ({"task_cost_usd": 0.0, "cost_usd": 0.1}, 0.0)]
        for meta, expected in cases:
            with self.subTest(meta=meta):
                self.assertEqual(extract("x", {}, {"meta": meta})["cost_usd"], expected)

    def test_known_subtotal_counted_once_across_unknown_and_known_runs(self):
        partial = extract("partial", {}, {"meta": {"task_cost_usd": None, "task_cost_known": False, "known_cost_subtotal_usd": 0.2}})
        complete = extract("complete", {}, {"meta": {"task_cost_usd": 0.5, "task_cost_known": True, "known_cost_subtotal_usd": 0.5}})
        cost = _aggregate([partial, complete])["cost"]
        self.assertAlmostEqual(cost["known_total_usd"], 0.7)
        self.assertIsNone(cost["total_usd"])
        self.assertEqual(cost["unknown_runs"], 1)

    def test_whole_lifecycle_latency_used(self):
        report = verified_report()
        report["meta"].update(latency_s=1.0, fix_meta={"latency_s": 2.0}, total_latency_s=9.0)
        self.assertEqual(extract("x", {}, report)["total_latency_s"], 9.0)

    def test_unknown_remains_denominator_and_na_excluded(self):
        rows = [extract("good", {"kind": "config"}, {"diagnosis": {"kind": "config"}}), extract("missing", {"kind": "config"}, {}), extract("na", {}, {})]
        report = _aggregate(rows)
        self.assertEqual(report["denominators"]["kind_accuracy"], 2)
        self.assertEqual(report["effectiveness"]["kind_accuracy"], 0.5)
        self.assertEqual(report["unknowns"]["kind_accuracy"], 1)
        self.assertIsNone(report["effectiveness"]["service_accuracy"])

    def test_untriggered_repair_stays_end_to_end_denominator(self):
        expected = {"expect_fix_verified": True}
        report = _aggregate([extract("yes", expected, verified_report()), extract("no", expected, {"fix": None})])
        self.assertEqual(report["effectiveness"]["fix_success_rate"], 0.5)
        self.assertEqual(report["effectiveness"]["triggered_fix_success_rate"], 1.0)

    def test_mixed_manifest_and_legacy_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rows.jsonl"
            rows = [dict(extract("x", {}, {}), manifest_id=m) for m in ("a", "b")]
            path.write_text("\n".join(json.dumps(r) for r in rows))
            with self.assertRaisesRegex(ValueError, "different experiment"):
                build_report([path])
            with self.assertRaisesRegex(ValueError, "grader version"):
                _aggregate([{"scenario": "legacy"}])


if __name__ == "__main__":
    unittest.main()
