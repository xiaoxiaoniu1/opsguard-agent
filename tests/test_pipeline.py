import asyncio
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent.core.run_context import RunContext
from test_diagnose_retry import diagnosis, terminal
from repair_fixture import create_repo, FIXED

pipeline = importlib.import_module('agent.run')


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ctx = RunContext.create(self.root / 'runs', max_budget_usd=1, evaluation=True)

    async def test_real_local_repair_end_to_end_with_fake_model(self):
        policy = create_repo(self.root)
        async def fake_query(*, prompt, options):
            if 'Write' in options.tools:
                (Path(options.cwd) / 'app.py').write_text(FIXED)
                yield terminal({'summary': 'Correct descending ranking', 'rationale': 'Direction reversed'})
            else:
                yield terminal(diagnosis(kind='deploy_regression', remediation_type='code_fix'))
        with patch('agent.core.sdk_runner.query', side_effect=fake_query), \
             patch('agent.run.memory.store_ticket') as store, \
             patch('agent.run.send_feishu_card') as notify:
            report = await pipeline.run({'alertname': 'ranking'}, ctx=self.ctx, evaluation=True,
                                        verification_policy=policy)
        self.assertEqual(report['route'], 'code_fix_verified', report)
        self.assertTrue(report['fix']['verified'])
        self.assertEqual(report['fix']['publication']['status'], 'disabled')
        self.assertEqual(report['fix']['verification']['status'], 'passed')
        self.assertTrue((self.ctx.artifacts_dir / 'report.json').exists())
        events = [json.loads(line) for line in (self.ctx.artifacts_dir / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(events[-1]['event'], 'run_finished')
        self.assertEqual(report['meta']['task_turns'], 2)
        store.assert_not_called()
        notify.assert_not_called()

    async def test_approved_only_action_cannot_route_as_recovered(self):
        self.ctx.actions.append({'action_id': 'a', 'action': 'restart_instance', 'target': 'recommendation',
                                 'command': 'docker restart recommendation', 'status': 'approved', 'verified': False})
        async def fake_query(**kwargs):
            yield terminal(diagnosis(remediation_type='online_op'))
        with patch('agent.core.sdk_runner.query', side_effect=fake_query):
            report = await pipeline.run({'alertname': 'online'}, ctx=self.ctx, evaluation=True)
        self.assertEqual(report['route'], 'feishu_online_op')

    async def test_duplicate_group_does_not_reuse_other_tasks_state(self):
        async def fake_query(**kwargs):
            yield terminal(diagnosis())
        seen = {}
        with patch('agent.core.sdk_runner.query', side_effect=fake_query) as query:
            first = await pipeline.run({'alertname': 'dup'}, ctx=self.ctx, evaluation=True, dedup_store=seen)
            secondctx = RunContext.create(self.root / 'runs', evaluation=True)
            second = await pipeline.run({'alertname': 'dup'}, ctx=secondctx, evaluation=True, dedup_store=seen)
        self.assertEqual(first['route'], 'info_only')
        self.assertEqual(second['route'], 'skipped_duplicate')
        self.assertEqual(query.call_count, 1)

    async def test_cancellation_preserves_report(self):
        started = asyncio.Event()
        async def waiting(**kwargs):
            started.set()
            await asyncio.Event().wait()
            yield terminal(diagnosis())
        with patch('agent.core.sdk_runner.query', side_effect=waiting):
            task = asyncio.create_task(pipeline.run({'alertname': 'cancel'}, ctx=self.ctx, evaluation=True))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        report = json.loads((self.ctx.artifacts_dir / 'report.json').read_text())
        self.assertEqual(report['route'], 'cancelled')

    async def test_other_service_recovery_and_later_failure_do_not_report_success(self):
        for actions in (
            [{'target': 'ad', 'verified': True, 'status': 'verified'}],
            [{'target': 'recommendation', 'verified': True, 'status': 'verified'},
             {'target': 'recommendation', 'verified': False, 'status': 'unverified'}],
        ):
            ctx = RunContext.create(self.root / 'runs', evaluation=True)
            ctx.actions = [dict(a, action='restart_instance', command='docker restart ' + a['target']) for a in actions]
            async def fake_query(**kwargs):
                yield terminal(diagnosis(remediation_type='online_op'))
            with patch('agent.core.sdk_runner.query', side_effect=fake_query):
                report = await pipeline.run({'alertname': 'recover'}, ctx=ctx, evaluation=True)
            self.assertEqual(report['route'], 'feishu_online_op')

    async def test_missing_policy_file_produces_failed_report(self):
        with patch('agent.config.VERIFICATION_POLICY_PATH', str(self.root / 'missing.json')):
            report = await pipeline.run({'alertname': 'bad-config'}, ctx=self.ctx, evaluation=True)
        self.assertEqual(report['route'], 'run_failed')
        self.assertTrue((self.ctx.artifacts_dir / 'report.json').exists())

    async def test_finalization_timeout_preserves_diagnosis(self):
        import time
        self.ctx.evaluation = False
        self.ctx.deadline = time.monotonic() + 0.08
        async def fake_query(**kwargs):
            yield terminal(diagnosis())
        def delayed_store(report):
            time.sleep(0.15)
        with patch('agent.core.sdk_runner.query', side_effect=fake_query), \
             patch('agent.config.MEMORY_WRITE_ENABLED', True), \
             patch('agent.run.memory.store_ticket', side_effect=delayed_store):
            report = await pipeline.run({'alertname': 'finalize'}, ctx=self.ctx, dedup_store={})
        self.assertEqual(report['route'], 'info_only')
        self.assertEqual(report['diagnosis']['summary'], 'Observed resource issue')
        self.assertEqual(report['meta']['memory_write_status'], 'unknown_after_timeout_or_error')
