from pathlib import Path
from secrets import token_hex
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agent.core.execution import CommandResult
from agent.core.publisher import GitHubPublisher
from agent.core.run_context import RunContext
from agent.core.schema import VerificationResult
from agent.core.verification import prepare_candidate, verify_candidate
from repair_fixture import FIXED, create_repo


class PublisherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        policy = create_repo(root)
        self.ctx = RunContext.create(root / "runs", timeout_s=40, max_turns=10, max_budget_usd=None)
        prepared = await prepare_candidate(policy, self.ctx)
        (prepared.candidate / "app.py").write_text(FIXED)
        self.verification = await verify_candidate(prepared, self.ctx)
        self.assertEqual(self.verification.status, "passed", self.verification.reason)
        self.repo = prepared.verification_repo

    async def asyncTearDown(self):
        self.temp.cleanup()

    def publisher(self, **kwargs):
        return GitHubPublisher(owner="upstream", fork_owner="learner", repo="demo", base="main",
                               token=token_hex(), **kwargs)

    def pr(self, sha=None):
        return {"number": 7, "html_url": "https://github.com/upstream/demo/pull/7", "state": "open",
                "head": {"sha": sha or self.verification.verified_commit,
                         "ref": "opsguard/" + self.ctx.run_id, "repo": {"full_name": "learner/demo"}},
                "base": {"ref": "main", "repo": {"full_name": "upstream/demo"}}}

    def command_results(self):
        return [CommandResult(0, "", "", "success", 0),
                CommandResult(0, self.verification.verified_commit + "\trefs/heads/opsguard/" + self.ctx.run_id,
                              "", "success", 0)]

    async def test_default_disabled_has_no_network_side_effects(self):
        with patch("agent.core.publisher.run_command", new_callable=AsyncMock) as command:
            result = await self.publisher().publish(self.verification, repo=self.repo, ctx=self.ctx)
        command.assert_not_awaited()
        self.assertEqual(result.status, "disabled")

    async def test_failed_verification_never_pushes(self):
        with patch("agent.core.publisher.run_command", new_callable=AsyncMock) as command:
            result = await self.publisher(enabled=True).publish(VerificationResult(status="failed"), repo=self.repo, ctx=self.ctx)
        command.assert_not_awaited()
        self.assertEqual(result.reason, "verification_required")

    async def test_changed_artifact_blocks_publication(self):
        (self.repo / "app.py").write_text("changed after verification")
        with patch("agent.core.publisher.run_command", new_callable=AsyncMock) as command:
            result = await self.publisher(enabled=True).publish(self.verification, repo=self.repo, ctx=self.ctx)
        command.assert_not_awaited()
        self.assertEqual(result.reason, "verified_artifact_changed")

    async def test_pr_wrong_head_is_unconfirmed(self):
        request = AsyncMock(side_effect=[[], {"number": 7}, self.pr("0" * 40)])
        with patch("agent.core.publisher.run_command", side_effect=self.command_results()):
            result = await self.publisher(enabled=True, request_json=request).publish(self.verification, repo=self.repo, ctx=self.ctx)
        self.assertEqual(result.status, "unknown")
        self.assertIsNone(result.pr_url)

    async def test_confirmed_pr_must_match_exact_verified_commit(self):
        request = AsyncMock(side_effect=[[], {"number": 7}, self.pr()])
        with patch("agent.core.publisher.run_command", side_effect=self.command_results()):
            result = await self.publisher(enabled=True, request_json=request).publish(self.verification, repo=self.repo, ctx=self.ctx)
        self.assertEqual(result.status, "published", result.reason)
        self.assertEqual(result.head_sha, self.verification.verified_commit)
        self.assertEqual(result.pr_url, self.pr()["html_url"])
