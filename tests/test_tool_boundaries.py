from secrets import token_hex
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from agent import config
from agent.core.execution import CommandResult
from agent.core.hooks import make_hooks
from agent.core.options import build_options
from agent.core.run_context import RunContext
from agent.core import remediation
from agent.integrations import ops_tools


class TestToolBoundaries(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = RunContext.create(Path(self.temp.name))
        self.root = self.ctx.workspace
        (self.root / 'source.py').write_text('value = 1\n')
        skill = self.root / '.claude/skills/folder-alias/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: known-skill\n---\nRead evidence.\n')

    async def decision(self, tool, args, role='diagnose'):
        hooks = make_hooks(self.ctx, role=role, allowed_root=self.root,
                           mcp_tools=[ops_tools.OBSERVE_TOOL])
        callback = hooks['PreToolUse'][0].hooks[0]
        result = await callback({'tool_name': tool, 'tool_input': args}, 'call', {})
        self.assertEqual(result['hookSpecificOutput']['hookEventName'], 'PreToolUse')
        return result['hookSpecificOutput']['permissionDecision']

    async def test_read_paths_and_symlinks_are_bounded(self):
        self.assertEqual(await self.decision('Read', {'file_path': 'source.py'}), 'allow')
        self.assertEqual(await self.decision('Read', {'file_path': str(self.root / 'source.py')}), 'allow')
        for path in ('../secret', str(Path(self.temp.name) / 'outside')):
            self.assertEqual(await self.decision('Read', {'file_path': path}), 'deny')
        (self.root / 'escape').symlink_to(Path(self.temp.name), target_is_directory=True)
        self.assertEqual(await self.decision('Read', {'file_path': 'escape/secret'}), 'deny')
        self.assertEqual(await self.decision('Grep', {'path': '.', 'pattern': 'x'}), 'deny')
        self.assertEqual(await self.decision('Glob', {'path': '.', 'pattern': '**/*'}), 'deny')

    async def test_glob_and_grep_cannot_traverse(self):
        for tool, args in [('Glob', {'pattern': '**/*.py'}), ('Grep', {'pattern': 'value', 'glob': '*.py'})]:
            self.assertEqual(await self.decision(tool, args), 'allow')
        for pattern in ('../*.py', '/Users/*', '**/../../secret'):
            self.assertEqual(await self.decision('Glob', {'pattern': pattern}), 'deny')
            self.assertEqual(await self.decision('Grep', {'pattern': 'x', 'glob': pattern}), 'deny')

    async def test_write_requires_fix_role_and_cannot_modify_metadata(self):
        for tool in ('Edit', 'Write'):
            self.assertEqual(await self.decision(tool, {'file_path': 'source.py'}), 'deny')
            self.assertEqual(await self.decision(tool, {'file_path': 'source.py'}, role='fix'), 'allow')
            for path in ('.git/config', '.claude/settings.json', '../outside.py'):
                self.assertEqual(await self.decision(tool, {'file_path': path}, role='fix'), 'deny')

    async def test_only_local_declared_skills_and_named_mcp_tools_allowed(self):
        for name in ('folder-alias', 'known-skill'):
            self.assertEqual(await self.decision('Skill', {'skill': name}), 'allow')
        for name in ('unknown', '../../external', '/tmp/external'):
            self.assertEqual(await self.decision('Skill', {'skill': name}), 'deny')
        self.assertEqual(await self.decision('Skill', {'skill': 'known-skill'}, role='fix'), 'deny')
        self.assertEqual(await self.decision(ops_tools.OBSERVE_TOOL, {'source': 'logs'}), 'allow')
        for tool in ('Bash', 'Agent', 'Task', 'WebFetch', 'NotebookEdit', 'mcp__other__execute'):
            self.assertEqual(await self.decision(tool, {'command': 'anything'}), 'deny')

    async def test_structured_output_reply_is_not_blocked_by_tool_gate(self):
        self.assertEqual(await self.decision('StructuredOutput', {'summary': 'reply'}), 'allow')
        self.assertEqual(await self.decision('StructuredOutput', {'summary': 'reply'}, role='fix'), 'allow')

    async def test_malformed_tool_arguments_fail_closed(self):
        for args in (None, [], 'file', {'file_path': []}, {}):
            self.assertEqual(await self.decision('Read', args), 'deny')

    async def test_observation_uses_argv_and_rejects_unknown_targets(self):
        result = CommandResult(0, 'logs', '', 'success', 0.01)
        with patch.object(ops_tools, 'run_command', new=AsyncMock(return_value=result)) as command:
            rejected = await ops_tools.observe({'source': 'logs', 'target': 'recommendation; touch injected'}, self.ctx)
            self.assertEqual(rejected['status'], 'denied')
            command.assert_not_awaited()
            with patch.object(config, 'REMEDIATION_BACKEND', 'docker'):
                await ops_tools.observe({'source': 'logs', 'target': 'recommendation'}, self.ctx)
            self.assertEqual(command.await_args.args[0], ['docker', 'logs', '--tail', '200', 'recommendation'])

    async def test_metric_query_is_urlencoded_not_shell_interpreted(self):
        result = CommandResult(0, '{}', '', 'success', 0.01)
        with patch.object(ops_tools, 'run_command', new=AsyncMock(return_value=result)) as command:
            await ops_tools.observe({'source': 'metrics', 'query': 'up;$(touch injected)'}, self.ctx)
        argv = command.await_args.args[0]
        self.assertEqual(argv[0], 'curl')
        self.assertIn('up%3B%24%28touch+injected%29', argv[-1])
        self.assertNotIn('shell', command.await_args.kwargs)

    async def test_remediation_command_injection_is_not_whitelisted(self):
        with patch.object(config, 'REMEDIATION_ENABLED', True), patch.object(remediation, 'LOW_RISK_ACTIONS', remediation._DOCKER_ACTIONS):
            self.assertEqual(remediation.classify_command('docker restart recommendation')['decision'], 'allow')
            for command in ('docker restart recommendation;touch x', 'docker restart recommendation && echo x',
                            'docker restart $(echo recommendation)', 'docker restart kafka'):
                self.assertNotEqual(remediation.classify_command(command)['decision'], 'allow')

    async def test_sdk_options_explicit_tools_mcp_and_secret_overrides(self):
        with patch.dict('os.environ', {'GITHUB_TOKEN': token_hex(), 'CUSTOM_API_KEY': token_hex(),
                                       'GOOGLE_APPLICATION_CREDENTIALS': '/ambient/credential.json',
                                       'CLAUDE_CODE_USE_BEDROCK': '1'}):
            options = build_options(cwd=self.root, tools=['Read', 'Skill', ops_tools.OBSERVE_TOOL],
                                    append_prompt='diagnose', json_schema={'type': 'object'},
                                    max_turns=3, skills=True)
        self.assertEqual(options.tools, ['Read', 'Skill'])
        self.assertIn(ops_tools.OBSERVE_TOOL, options.allowed_tools)
        self.assertTrue(options.strict_mcp_config)
        self.assertEqual(options.setting_sources, ['project'])
        self.assertEqual(options.permission_mode, 'default')
        self.assertTrue({'Bash', 'Agent', 'Task'}.issubset(options.disallowed_tools))
        for key in ('GITHUB_TOKEN', 'GH_TOKEN', 'CUSTOM_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS', 'SSH_AUTH_SOCK'):
            self.assertEqual(options.env[key], '')
        self.assertEqual(options.env['CLAUDE_CODE_USE_BEDROCK'], '0')
        self.assertEqual(options.env['ANTHROPIC_BASE_URL'], config.LLM_BASE_URL)
