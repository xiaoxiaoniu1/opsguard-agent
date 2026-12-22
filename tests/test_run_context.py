import json
from pathlib import Path
from secrets import token_hex
import tempfile
import unittest
from unittest.mock import patch

from agent.core.run_context import BudgetExceeded, RunContext


class TestRunContext(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_task_directories_actions_and_sequence_are_independent(self):
        first, second = RunContext.create(self.root), RunContext.create(self.root)
        self.assertNotEqual(first.workspace, second.workspace)
        first.actions.append({"action": "restart", "target": "test"})
        first.emit("custom")
        self.assertEqual(second.actions, [])
        rows = [json.loads(line) for line in (first.artifacts_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual([row["sequence"] for row in rows], [1, 2])
        self.assertEqual({row["run_id"] for row in rows}, {first.run_id})

    def test_evidence_redacts_secrets_without_hiding_token_usage(self):
        ctx = RunContext.create(self.root)
        ambient, literal, userinfo, bearer, inline = (token_hex() for _ in range(5))
        with patch.dict("os.environ", {"EXAMPLE_TOKEN": ambient}):
            ctx.emit("credentials", input_tokens=42, payload={"token": literal},
                     text=f"https://user:{userinfo}@example.invalid/repo {ambient} Bearer {bearer}")
            ctx.write_artifact("artifacts/output.txt", f"password={inline}")
        evidence = (ctx.artifacts_dir / "events.jsonl").read_text()
        artifact = (ctx.artifacts_dir / "artifacts/output.txt").read_text()
        for secret in (literal, userinfo, ambient, bearer):
            self.assertNotIn(secret, evidence)
        self.assertNotIn(inline, artifact)
        self.assertEqual(json.loads(evidence.splitlines()[-1])["input_tokens"], 42)

    def test_artifact_cannot_escape_directory(self):
        ctx = RunContext.create(self.root)
        with self.assertRaises(ValueError):
            ctx.write_artifact("../escape.txt", "bad")
        self.assertFalse((self.root / "escape.txt").exists())

    def test_budget_limits_and_terminal_settlement(self):
        ctx = RunContext.create(self.root, max_turns=5, max_budget_usd=0.2)
        ctx.settle_sdk({"num_turns": 2, "cost_usd": 0.05, "usage": {"input_tokens": 9}})
        limits = ctx.sdk_limits(5, 4, 0.3)
        self.assertEqual(limits["max_turns"], 3)
        self.assertAlmostEqual(limits["max_budget_usd"], 0.15)
        self.assertEqual(ctx.usage, {"input_tokens": 9})

    def test_unknown_cost_and_exhausted_turns_block_calls(self):
        ctx = RunContext.create(self.root)
        ctx.settle_sdk({"num_turns": 1, "cost_usd": None})
        with self.assertRaisesRegex(BudgetExceeded, "cost_unknown"):
            ctx.sdk_limits(1, 1)
        other = RunContext.create(self.root, max_turns=1)
        other.settle_sdk({"num_turns": 1, "cost_usd": 0.0})
        with self.assertRaisesRegex(BudgetExceeded, "turn_budget_exhausted"):
            other.sdk_limits(1, 1)

    def test_expired_deadline_prevents_new_call(self):
        ctx = RunContext.create(self.root)
        ctx.deadline = 0
        with self.assertRaisesRegex(BudgetExceeded, "deadline_exceeded"):
            ctx.sdk_limits(1, 1)
