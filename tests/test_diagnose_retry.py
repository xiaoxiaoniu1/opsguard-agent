import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_agent_sdk import ResultMessage
from agent.agents.diagnose import diagnose
from agent.core.run_context import RunContext


def diagnosis(**overrides):
    value = {'summary': 'Observed resource issue', 'kind': 'resource',
             'suspect_service': 'recommendation', 'remediation_type': 'info_only',
             'remediation_detail': 'Inspect evidence', 'confidence': 0.9, 'evidence': ['observation-1']}
    value.update(overrides)
    return value


def terminal(value, **overrides):
    data = dict(subtype='success', duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id='offline', structured_output=value,
                total_cost_usd=0.01, usage={'input_tokens': 3})
    data.update(overrides)
    return ResultMessage(**data)


class DiagnosisRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = RunContext.create(Path(self.temp.name), max_budget_usd=1, evaluation=True)

    async def test_retry_keeps_alert_errors_and_evidence_but_no_tools(self):
        calls = []
        self.ctx.observations.append({'source': 'logs', 'output': 'OOM detected'})
        async def fake_query(*, prompt, options):
            calls.append((prompt, options))
            yield terminal(diagnosis(confidence=2) if len(calls) == 1 else diagnosis())
        with patch('agent.core.sdk_runner.query', side_effect=fake_query):
            result = await diagnose({'alertname': 'original-alert', 'scenario_hint': 'hidden-answer'}, ctx=self.ctx)
        self.assertEqual(result['meta']['attempts'], 2)
        self.assertIn('original-alert', calls[1][0])
        self.assertIn('confidence', calls[1][0])
        self.assertIn('OOM detected', calls[1][0])
        self.assertNotIn('hidden-answer', calls[0][0])
        self.assertEqual(calls[1][1].tools, [])
        self.assertEqual(calls[1][1].mcp_servers, {})
        self.assertEqual(calls[1][1].setting_sources, [])
        self.assertLess(calls[1][1].max_budget_usd, calls[0][1].max_budget_usd)

    async def test_failed_call_with_valid_json_does_not_become_success(self):
        async def fake_query(**kwargs):
            yield terminal(diagnosis(), is_error=True)
        with patch('agent.core.sdk_runner.query', side_effect=fake_query) as query:
            result = await diagnose({'alertname': 'test'}, ctx=self.ctx)
        self.assertEqual(result['diagnosis'].confidence, 0)
        self.assertEqual(result['meta']['degraded'], 'result_error')
        self.assertEqual(query.call_count, 1)

    async def test_model_cannot_inject_executed_actions(self):
        async def fake_query(**kwargs):
            yield terminal(diagnosis(executed_actions=[{'action': 'restart_instance', 'target': 'recommendation',
                                  'command': 'docker restart recommendation', 'verified': True}]))
        with patch('agent.core.sdk_runner.query', side_effect=fake_query):
            result = await diagnose({'alertname': 'test'}, ctx=self.ctx)
        self.assertEqual(result['diagnosis'].executed_actions, [])
