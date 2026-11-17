"""Task-scoped observation and remediation tools; no model-supplied shell code."""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode, quote

from claude_agent_sdk import create_sdk_mcp_server, tool
from agent import config
from agent.core import remediation
from agent.core.execution import run_command
from agent.core.run_context import redact

OBSERVE_TOOL = 'mcp__ops__observe'
REMEDIATE_TOOL = 'mcp__ops__remediate'


async def _observe(args, ctx):
    if ctx.evaluation:
        key = json.dumps({k: args.get(k, '') for k in ('source', 'target', 'query')}, sort_keys=True, ensure_ascii=False)
        return redact((ctx.observation_snapshot or {}).get(key,
            {'status': 'unavailable', 'reason': 'evaluation_observation_missing'}))
    source, target, query = args.get('source'), args.get('target', ''), args.get('query', '')
    if not all(isinstance(v, str) for v in (source, target, query)) or len(query) > 8000 or len(target) > 256:
        return {'status': 'denied', 'reason': 'invalid_observation_arguments'}
    if source in {'logs', 'status', 'traces'} and target not in remediation.ALLOWED_TARGETS:
        return {'status': 'denied', 'reason': 'target_not_allowed'}
    if source == 'metrics':
        url = config.PROMETHEUS_URL.rstrip('/') + '/api/v1/query?' + urlencode({'query': query})
        command = ['curl', '--silent', '--show-error', '--fail', '--max-time', '10', url]
    elif source == 'flags':
        if not re.fullmatch(r'[A-Za-z0-9._-]+', query):
            return {'status': 'denied', 'reason': 'invalid_flag_name'}
        url = config.FLAGD_OFREP_URL.rstrip('/') + '/ofrep/v1/evaluate/flags/' + quote(query, safe='')
        command = ['curl', '--silent', '--show-error', '--fail', '--max-time', '10',
                   '-X', 'POST', '-H', 'Content-Type: application/json', '--data', '{}', url]
    elif source == 'traces':
        url = config.JAEGER_URL.rstrip('/') + '/jaeger/ui/api/traces?' + urlencode(
            {'service': target, 'lookback': '1h', 'limit': 20})
        command = ['curl', '--silent', '--show-error', '--fail', '--max-time', '10', url]
    elif source == 'logs':
        command = (['kubectl', '-n', config.K8S_NAMESPACE, 'logs', 'deployment/' + target, '--tail=200']
                   if config.REMEDIATION_BACKEND == 'k8s' else ['docker', 'logs', '--tail', '200', target])
    elif source == 'status':
        command = (['kubectl', '-n', config.K8S_NAMESPACE, 'get', 'deployment', target, '-o', 'json']
                   if config.REMEDIATION_BACKEND == 'k8s' else
                   ['docker', 'inspect', '--format', '{{json .State}}', target])
    elif source == 'deploys':
        log = ctx.workspace / 'diagnosis' / 'deploys.log'
        return {'status': 'completed', 'output': log.read_text()[:20000] if log.exists() else 'No deployment snapshot'}
    else:
        return {'status': 'denied', 'reason': 'unknown_observation'}
    result = await run_command(command, cwd=ctx.workspace, ctx=ctx, timeout_s=15)
    return redact({'status': result.status, 'exit_code': result.exit_code,
                   'stdout': result.stdout, 'stderr': result.stderr})


async def observe(args, ctx):
    from uuid import uuid4
    value = redact(await _observe(args, ctx))
    encoded = json.dumps(value, ensure_ascii=False).encode()
    artifact = ctx.write_artifact('observations/' + uuid4().hex + '.json', value)
    if len(encoded) > 16000:
        value = {'status': value.get('status', 'unknown'), 'truncated': True,
                 'output_excerpt': encoded[:16000].decode('utf-8', errors='ignore')}
    value['artifact_ref'] = artifact
    ctx.observations.append({'request': redact(args), 'result': value})
    del ctx.observations[:-8]
    ctx.emit('observation_received', source=args.get('source'), artifact_ref=artifact,
             truncated=value.get('truncated', False))
    return value


def make_server(ctx):
    def response(value):
        return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}]}

    @tool('observe', 'Read metrics (PromQL query), traces, logs, status, flags (query=flag name), or deployment snapshot.',
          {'source': str, 'target': str, 'query': str})
    async def observation_tool(args):
        value = await observe(args, ctx)
        return response(value)

    @tool('remediate', 'Execute one approved command and independently check recovery; never repeat it.',
          {'command': str})
    async def remediation_tool(args):
        return response(await remediation.execute_remediation(args.get('command', ''), ctx=ctx))

    return create_sdk_mcp_server(name='ops', version='2.0.0', tools=[observation_tool, remediation_tool])
