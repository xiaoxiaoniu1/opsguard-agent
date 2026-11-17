import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent.core import remediation
from agent.core.execution import CommandResult
from agent.core.run_context import RunContext
from agent.integrations.ops_tools import observe


class RemediationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = RunContext.create(Path(self.temp.name))
        self.enabled = patch('agent.config.REMEDIATION_ENABLED', True)
        self.enabled.start()
        self.addCleanup(self.enabled.stop)
        self.interval = patch('agent.config.HEALTH_CHECK_INTERVAL_S', 0)
        self.interval.start()
        self.addCleanup(self.interval.stop)

    async def test_successful_command_without_health_recovery_is_unverified(self):
        command = AsyncMock(return_value=CommandResult(0, '', '', 'success', 0))
        with patch('agent.core.execution.run_command', command):
            record = await remediation.execute_remediation('docker restart recommendation', ctx=self.ctx,
                                                           health_check=AsyncMock(return_value=False))
        self.assertFalse(record['verified'])
        self.assertEqual(record['status'], 'unverified')
        self.assertEqual(record['exit_code'], 0)

    async def test_nonzero_exit_never_verified(self):
        command = AsyncMock(return_value=CommandResult(1, '', 'failed', 'failed', 0))
        with patch('agent.core.execution.run_command', command):
            record = await remediation.execute_remediation('docker restart recommendation', ctx=self.ctx,
                                                           health_check=AsyncMock(side_effect=[False, True]))
        self.assertFalse(record['verified'])

    async def test_concurrent_duplicate_mutation_executes_once(self):
        async def health(target, ctx):
            await asyncio.sleep(0)
            return bool(ctx.actions)
        command = AsyncMock(return_value=CommandResult(0, '', '', 'success', 0))
        with patch('agent.core.execution.run_command', command):
            first, second = await asyncio.gather(*[
                remediation.execute_remediation('docker restart recommendation', ctx=self.ctx, health_check=health)
                for _ in range(2)])
        self.assertTrue(first['verified'])
        self.assertEqual(first['action_id'], second['action_id'])
        self.assertEqual(command.await_count, 1)
        self.assertEqual(len(self.ctx.actions), 1)

    async def test_evaluation_never_executes_mutation(self):
        self.ctx.evaluation = True
        with patch('agent.core.execution.run_command', AsyncMock()) as command:
            result = await remediation.execute_remediation('docker restart recommendation', ctx=self.ctx)
        self.assertEqual(result['status'], 'denied')
        command.assert_not_awaited()

    async def test_untrusted_namespace_denied(self):
        with patch('agent.core.remediation.LOW_RISK_ACTIONS', remediation._K8S_ACTIONS), \
             patch('agent.config.REMEDIATION_BACKEND', 'k8s'), \
             patch('agent.core.execution.run_command', AsyncMock()) as command:
            result = await remediation.execute_remediation('kubectl -n other rollout restart deploy/recommendation',
                                                           ctx=self.ctx)
        self.assertEqual(result['reason'], 'namespace_not_allowed')
        command.assert_not_awaited()

    async def test_snapshot_replay_does_not_access_live_environment(self):
        self.ctx.evaluation = True
        args = {'source': 'metrics', 'target': '', 'query': 'up'}
        self.ctx.observation_snapshot = {json.dumps(args, sort_keys=True): {'status': 'success', 'stdout': 'fixed'}}
        with patch('agent.integrations.ops_tools.run_command', AsyncMock()) as command:
            result = await observe(args, self.ctx)
        self.assertEqual(result['stdout'], 'fixed')
        command.assert_not_awaited()

    async def test_equivalent_whitespace_does_not_repeat_action(self):
        command = AsyncMock(return_value=CommandResult(0, '', '', 'success', 0))
        health = AsyncMock(side_effect=[False, True])
        with patch('agent.core.execution.run_command', command):
            one = await remediation.execute_remediation('docker restart recommendation', ctx=self.ctx, health_check=health)
            two = await remediation.execute_remediation('docker  restart   recommendation', ctx=self.ctx, health_check=health)
        self.assertEqual(one['action_id'], two['action_id'])
        self.assertEqual(command.await_count, 1)

    async def test_resource_update_requires_trusted_exact_policy(self):
        with patch('agent.core.execution.run_command', AsyncMock()) as command:
            result = await remediation.execute_remediation('docker update --cpus 0.1 --memory 1m recommendation', ctx=self.ctx)
        self.assertEqual(result['reason'], 'trusted_resource_policy_required')
        command.assert_not_awaited()

    async def test_large_observation_is_artifact_backed_and_bounded(self):
        self.ctx.evaluation = True
        args = {'source': 'metrics', 'target': '', 'query': 'up'}
        self.ctx.observation_snapshot = {json.dumps(args, sort_keys=True): {'status': 'success', 'stdout': 'x' * 100000}}
        result = await observe(args, self.ctx)
        self.assertTrue(result['truncated'])
        self.assertLess(len(json.dumps(result)), 17000)
        artifact = self.ctx.artifacts_dir / result['artifact_ref']
        self.assertEqual(len(json.loads(artifact.read_text())['stdout']), 100000)

    async def test_deployment_snapshot_tool_reads_diagnosis_directory(self):
        (self.ctx.workspace / 'diagnosis').mkdir()
        (self.ctx.workspace / 'diagnosis/deploys.log').write_text('release-123')
        result = await observe({'source': 'deploys', 'target': '', 'query': ''}, self.ctx)
        self.assertEqual(result['output'], 'release-123')
