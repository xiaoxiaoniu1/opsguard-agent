"""Build explicit SDK tool and environment boundaries for both roles."""
from __future__ import annotations

import os
from pathlib import Path
from claude_agent_sdk import ClaudeAgentOptions
from agent import config


def build_options(*, cwd, tools, append_prompt, json_schema, max_turns,
                  hooks=None, mcp_servers=None, skills=False, role: str | None = None,
                  model: str | None = None, base_url: str | None = None,
                  api_key: str | None = None, auth_token: str | None = None) -> ClaudeAgentOptions:
    """Apply explicit overrides, including empty credentials, before role defaults."""
    prefix = {'diagnose': 'DIAGNOSE_', 'fix': 'FIX_'}.get(role, '')

    def setting(name: str, override: str | None) -> str:
        return getattr(config, prefix + name) if override is None else override

    model = setting('MODEL', model)
    # SDK inherits the parent environment; candidate trees hold no credentials.
    env = {key: '' for key in os.environ
           if any(word in key.upper() for word in ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY', 'COOKIE', 'CREDENTIAL'))}
    env.update({
        'ANTHROPIC_BASE_URL': setting('LLM_BASE_URL', base_url),
        'ANTHROPIC_API_KEY': setting('LLM_API_KEY', api_key),
        'ANTHROPIC_AUTH_TOKEN': setting('LLM_AUTH_TOKEN', auth_token),
        'ANTHROPIC_MODEL': model,
        'PYTHONDONTWRITEBYTECODE': '1',
        'ANTHROPIC_CUSTOM_HEADERS': '',
        'GITHUB_TOKEN': '', 'GH_TOKEN': '', 'SSH_AUTH_SOCK': '',
        'CLAUDE_CODE_USE_BEDROCK': '0', 'CLAUDE_CODE_USE_VERTEX': '0',
        'CLAUDE_CODE_USE_FOUNDRY': '0',
        'CLAUDE_CODE_DISABLE_AUTO_MEMORY': '1',
        'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
    })
    tools = list(tools)
    return ClaudeAgentOptions(
        cwd=str(Path(cwd).resolve()), model=model,
        tools=[name for name in tools if not name.startswith('mcp__')],
        allowed_tools=tools,
        disallowed_tools=['Bash', 'Agent', 'Task', 'WebFetch', 'WebSearch', 'NotebookEdit'],
        permission_mode='default', setting_sources=['project'] if skills else [],
        system_prompt={'type': 'preset', 'preset': 'claude_code', 'append': append_prompt},
        max_turns=max_turns, output_format={'type': 'json_schema', 'schema': json_schema},
        hooks=hooks or {}, mcp_servers=mcp_servers or {}, strict_mcp_config=True,
        env=env,
    )
