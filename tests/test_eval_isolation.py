import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.aggregate import _aggregate
from eval.multi_run import _run_scenario, execute_experiment, build_manifest


class EvaluationIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.alert = self.root / "alert.json"
        self.alert.write_text(json.dumps({"alertname": "same"}))

    async def test_dependency_shares_dedup_only_with_its_target(self):
        stores, calls, emitted = [], [], []
        async def runner(alert, *, evaluation, dedup_store):
            self.assertTrue(evaluation)
            stores.append(dedup_store)
            duplicate = bool(dedup_store)
            dedup_store["seen"] = True
            calls.append(duplicate)
            return {"route": "skipped_duplicate" if duplicate else "info_only", "meta": {"total_cost_usd": 0.1, "total_latency_s": 0.2}}
        expected = {"seed": {"alert": str(self.alert), "expect_route": "info_only"}, "dup": {"alert": str(self.alert), "expect_route": "skipped_duplicate", "runs": 2, "depends_on": "seed"}}
        rows = await _run_scenario("dup", expected["dup"], expected, 1, runner=runner, emit=emitted.append)
        self.assertEqual(calls, [False, True, False, True])
        self.assertIs(stores[0], stores[1])
        self.assertIsNot(stores[0], stores[2])
        self.assertEqual(rows, emitted)
        aggregate = _aggregate(rows)
        self.assertEqual(aggregate["rows"], 2)
        self.assertEqual(aggregate["dependency_rows"], 2)
        self.assertAlmostEqual(aggregate["cost"]["total_usd"], 0.4)
        self.assertEqual(aggregate["effectiveness"]["route_accuracy"], 1.0)

    async def test_snapshot_is_copied_for_each_attempt(self):
        snapshot = {"request": {"status": "completed", "stdout": "fixed"}}
        calls = 0
        async def runner(alert, **kwargs):
            nonlocal calls
            calls += 1
            self.assertEqual(kwargs["observation_snapshot"]["request"]["stdout"], "fixed")
            kwargs["observation_snapshot"]["request"]["stdout"] = "changed"
            return {"route": "info_only"}
        exp = {"alert": str(self.alert), "expect_route": "info_only", "runs": 2}
        await _run_scenario("x", exp, {"x": exp}, 1, runner=runner, observation_snapshot=snapshot)
        self.assertEqual(calls, 2)
        self.assertEqual(snapshot["request"]["stdout"], "fixed")

    async def test_manifest_hashes_snapshot_and_policy(self):
        from agent import config
        snapshot = self.root / "observations.json"
        snapshot.write_text('{"request": {"status": "unavailable"}}')
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"repo": "fixture", "base_commit": "a" * 40}))
        expected = {"x": {"alert": str(self.alert)}}
        with patch.object(config, "EVAL_OBSERVATIONS_PATH", str(snapshot), create=True), patch.object(config, "VERIFICATION_POLICY_PATH", str(policy), create=True):
            first = build_manifest(expected, ["x"], 1, "fixture-v1")
            snapshot.write_text('{"request": {"status": "completed"}}')
            second = build_manifest(expected, ["x"], 1, "fixture-v1")
        self.assertNotEqual(first["manifest_id"], second["manifest_id"])
        self.assertNotEqual(first["observation_snapshot"]["sha256"], second["observation_snapshot"]["sha256"])
        self.assertEqual(first["verification_policy"]["fixture_base_commit"], "a" * 40)
        self.assertTrue(first["verification_policy"]["configured"])

    async def test_experiment_freezes_snapshot_file(self):
        from agent import config
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"request": {"stdout": "original"}}))
        async def runner(alert, **kwargs):
            self.assertEqual(kwargs["observation_snapshot"]["request"]["stdout"], "original")
            snapshot.write_text(json.dumps({"request": {"stdout": "changed-on-disk"}}))
            return {"route": "info_only", "meta": {"cost_usd": 0.0}}
        expected = {"x": {"alert": str(self.alert), "expect_route": "info_only", "runs": 2}}
        with patch.object(config, "EVAL_OBSERVATIONS_PATH", str(snapshot), create=True), patch.object(config, "VERIFICATION_POLICY_PATH", "", create=True):
            directory = await execute_experiment(expected, ["x"], default_runs=2, reports_dir=self.root, environment_id="fixture-v1", runner=runner)
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertTrue(manifest["observation_snapshot"]["configured"])

    async def test_failure_written_before_next_attempt(self):
        emitted = []
        calls = 0
        async def runner(alert, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("secret should not appear")
            self.assertEqual(len(emitted), 1)
            return {"route": "info_only", "meta": {"total_latency_s": 0.0, "cost_usd": 0.0}}
        exp = {"alert": str(self.alert), "expect_route": "info_only", "runs": 2}
        await _run_scenario("x", exp, {"x": exp}, 2, emit=emitted.append, runner=runner)
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0]["degraded"], "run_error:RuntimeError")
        self.assertNotIn("secret", json.dumps(emitted))
        self.assertFalse(emitted[0]["passed"])
        self.assertTrue(emitted[1]["passed"])

    async def test_cancel_records_then_propagates(self):
        emitted = []
        async def runner(alert, **kwargs):
            raise asyncio.CancelledError()
        exp = {"alert": str(self.alert), "expect_route": "info_only"}
        with self.assertRaises(asyncio.CancelledError):
            await _run_scenario("x", exp, {"x": exp}, 1, emit=emitted.append, runner=runner)
        self.assertEqual(emitted[0]["degraded"], "cancelled")

    async def test_end_to_end_manifest_jsonl_and_aggregate(self):
        async def runner(alert, **kwargs):
            self.assertTrue(kwargs["evaluation"])
            return {"route": "info_only", "meta": {"total_latency_s": 0.1, "total_cost_usd": 0.0}}
        exp = {"x": {"alert": str(self.alert), "expect_route": "info_only", "runs": 2}}
        with patch("eval.multi_run.build_manifest", return_value={"manifest_id": "fixed", "memory_snapshot": "empty"}):
            directory = await execute_experiment(exp, ["x"], default_runs=2, reports_dir=self.root, environment_id="fixture-v1", runner=runner)
        rows = [json.loads(line) for line in next(directory.glob("*.jsonl")).read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["manifest_id"] == "fixed" for r in rows))
        report = json.loads((directory / "metrics.json").read_text())
        self.assertEqual(report["effectiveness"]["route_accuracy"], 1.0)
        self.assertEqual(report["cost"]["total_usd"], 0.0)
        self.assertEqual(json.loads((directory / "manifest.json").read_text())["memory_snapshot"], "empty")


if __name__ == "__main__":
    unittest.main()
