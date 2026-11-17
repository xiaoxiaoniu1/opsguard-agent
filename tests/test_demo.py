import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent.demo import run_demo


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_offline_demo_keeps_real_evidence_and_labels(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch("agent.run.memory.store_ticket") as memory, \
             patch("agent.run.send_feishu_card") as notification:
            summary = await run_demo(Path(temp))
            self.assertTrue(summary["passed"], summary)
            self.assertEqual(summary["route"], "code_fix_verified")
            report = json.loads(Path(summary["report"]).read_text())
            self.assertEqual(report["meta"]["model_execution"], "simulated")
            self.assertEqual(report["meta"]["task_turns"], 2)
            self.assertEqual(report["meta"]["task_cost_usd"], 0.0)
            verification = report["fix"]["verification"]
            self.assertEqual(verification["baseline"]["tests/test_app.py::test_ranking"], "failed")
            self.assertEqual(verification["after"]["tests/test_app.py::test_ranking"], "passed")
            self.assertEqual(verification["after"]["tests/test_app.py::test_existing_discount_bug"], "failed")
            self.assertEqual(verification["after"]["tests/test_app.py::test_stable_add"], "passed")
            self.assertEqual(report["fix"]["publication"]["status"], "disabled")
            self.assertIsNone(report["fix"]["pr_url"])
            events = [json.loads(line) for line in Path(summary["events"]).read_text().splitlines()]
            self.assertTrue(any(e["event"] == "tool_permission" for e in events))
            self.assertTrue(any(e["event"] == "tool_result" for e in events))
            self.assertTrue(any(e["event"] == "command_finished" for e in events))
            manifest = json.loads(Path(summary["manifest"]).read_text())
            self.assertEqual(manifest["model"], "simulated-offline-model")
            self.assertEqual(manifest["model_execution"], "simulated")
            memory.assert_not_called()
            notification.assert_not_called()

    async def test_repeated_demos_do_not_overwrite_previous_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            first = await run_demo(Path(temp))
            original = Path(first["report"]).read_bytes()
            second = await run_demo(Path(temp))
            self.assertTrue(first["passed"] and second["passed"])
            self.assertNotEqual(first["demo_directory"], second["demo_directory"])
            self.assertEqual(Path(first["report"]).read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
