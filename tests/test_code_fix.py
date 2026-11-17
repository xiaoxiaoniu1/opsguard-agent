import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agent.agents.code_fix import code_fix, parse_fix
from agent.core.run_context import RunContext
from agent.core.schema import FixResult, PublicationResult
from repair_fixture import FIXED, create_repo


class CodeFixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.policy = create_repo(self.root)
        self.ctx = RunContext.create(self.root / "runs", timeout_s=40, max_turns=10, max_budget_usd=None)
        self.rc = {"summary": "ranking reversed", "suspect_service": "demo", "evidence": ["observed incorrect order"]}

    def tearDown(self):
        self.temp.cleanup()

    async def fake_model(self, prompt, *, options, **kwargs):
        (Path(options.cwd) / "app.py").write_text(FIXED)
        return {"structured": {"summary": "fixed order", "changed_files": ["invented.py"],
                               "verified": True, "pr_url": "https://fake.invalid/pr/1"},
                "raw": None, "degraded": None, "usage": {}, "cost_usd": 0.01,
                "num_turns": 1, "latency_s": 0.1}

    def test_model_claims_cannot_make_fix_verified(self):
        fix = parse_fix({"structured": {"verified": True, "pr_url": "https://fake.invalid"}})
        self.assertFalse(fix.verified)
        self.assertIsNone(fix.pr_url)
        self.assertFalse(FixResult(verified=True, pr_url="https://fake.invalid").verified)

    async def test_missing_policy_never_starts_model(self):
        with patch("agent.agents.code_fix.run_sdk", new_callable=AsyncMock) as sdk:
            out = await code_fix(self.rc, ctx=self.ctx)
        sdk.assert_not_awaited()
        self.assertFalse(out["fix"].verified)
        self.assertEqual(out["fix"].degraded, "missing_verification_policy")

    async def test_real_verification_overrides_model_file_and_pr_claims(self):
        with patch("agent.agents.code_fix.run_sdk", side_effect=self.fake_model):
            out = await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy)
        fix = out["fix"]
        self.assertTrue(fix.verified, fix.degraded)
        self.assertEqual(fix.changed_files, ["app.py"])
        self.assertIsNone(fix.pr_url)
        self.assertEqual(fix.publication.status, "disabled")

    async def test_verification_failure_never_invokes_publisher(self):
        publisher = AsyncMock()
        async def no_change(prompt, **kwargs):
            return {"structured": {"summary": "pretend fixed", "changed_files": []}, "degraded": None}
        with patch("agent.agents.code_fix.run_sdk", side_effect=no_change):
            out = await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy, publisher=publisher)
        self.assertFalse(out["fix"].verified)
        publisher.publish.assert_not_awaited()

    async def test_degraded_model_result_does_not_drive_verification_or_publish(self):
        async def failed_call(*args, **kwargs):
            out = await self.fake_model(*args, **kwargs)
            out["degraded"] = "max_budget_exceeded"
            return out
        publisher = AsyncMock()
        with patch("agent.agents.code_fix.run_sdk", side_effect=failed_call):
            out = await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy, publisher=publisher)
        self.assertFalse(out["fix"].verified)
        self.assertEqual(out["fix"].degraded, "max_budget_exceeded")
        publisher.publish.assert_not_awaited()

    async def test_publisher_failure_preserves_verified_repair(self):
        publisher = AsyncMock()
        publisher.publish.side_effect = TimeoutError()
        with patch("agent.agents.code_fix.run_sdk", side_effect=self.fake_model):
            out = await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy, publisher=publisher)
        self.assertTrue(out["fix"].verified)
        self.assertIsNone(out["fix"].pr_url)
        self.assertEqual(out["fix"].publication.status, "unknown")

    async def test_direct_call_uses_task_budget_defaults(self):
        with patch("agent.agents.code_fix.config.RUNS_DIR", self.root / "direct-runs"), \
             patch("agent.agents.code_fix.config.TASK_MAX_BUDGET_USD", 0.3), \
             patch("agent.agents.code_fix.config.TASK_MAX_TURNS", 7), \
             patch("agent.agents.code_fix.config.TASK_TIMEOUT_S", 25), \
             patch("agent.agents.code_fix.RunContext.create", wraps=RunContext.create) as create:
            await code_fix(self.rc)
        self.assertEqual(create.call_args.kwargs["max_budget_usd"], 0.3)
        self.assertEqual(create.call_args.kwargs["max_turns"], 7)
        self.assertEqual(create.call_args.kwargs["timeout_s"], 25)

    async def test_cancelled_publication_keeps_verified_partial_artifact(self):
        publisher = AsyncMock()
        publisher.publish.side_effect = asyncio.CancelledError()
        with patch("agent.agents.code_fix.run_sdk", side_effect=self.fake_model):
            with self.assertRaises(asyncio.CancelledError):
                await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy, publisher=publisher)
        partial = json.loads((self.ctx.artifacts_dir / "fix.json").read_text())
        self.assertTrue(partial["verified"])
        self.assertEqual(partial["publication"]["status"], "unknown")
        self.assertIsNone(partial["pr_url"])
        self.assertEqual(partial["publication"]["reason"], "publication_cancelled_unconfirmed")

    async def test_evaluation_disables_even_supplied_publisher(self):
        self.ctx.evaluation = True
        publisher = AsyncMock()
        with patch("agent.agents.code_fix.run_sdk", side_effect=self.fake_model):
            out = await code_fix(self.rc, ctx=self.ctx, verification_policy=self.policy, publisher=publisher)
        self.assertTrue(out["fix"].verified)
        publisher.publish.assert_not_awaited()
