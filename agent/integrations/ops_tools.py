"""Task-scoped observation and remediation tools; no model-supplied shell code."""
from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
import json
import math
import re
import statistics
from typing import Any, TypedDict
from urllib.parse import urlencode, quote

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool
from agent import config
from agent.core import remediation
from agent.core.execution import run_command
from agent.core.run_context import RunContext, redact

OBSERVE_TOOL = 'mcp__ops__observe'
REMEDIATE_TOOL = 'mcp__ops__remediate'
_SUMMARY_LIMIT = 8
_RESPONSE_BYTES = 16_000


def _number(value: Any) -> float | None:
    """Telemetry numbers must be finite and must not come from boolean flags."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _samples(data: object) -> list[float]:
    """Read snapshot samples or Prometheus points in their original order."""
    if isinstance(data, dict):
        data = data.get('samples', data.get('values', data.get('series', [data.get('value')])))
    points = data if isinstance(data, list) else [data]
    values = []
    for point in points:
        if isinstance(point, list) and len(point) == 2:
            point = point[1]  # Prometheus [timestamp, value]
        elif isinstance(point, dict):
            point = point.get('value')
        value = _number(point)
        if value is not None:
            values.append(value)
    return values


def _baseline_stats(baseline: object) -> tuple[float, float | None, float | None] | None:
    """Use supplied statistics or compute population std and nearest-rank p95."""
    if isinstance(baseline, dict) and 'mean' in baseline:
        mean = _number(baseline['mean'])
        if mean is None:
            return None
        std = _number(baseline.get('std', baseline.get('stddev')))
        return mean, std, _number(baseline.get('p95'))
    normal = sorted(_samples(baseline))
    if not normal:
        return None
    p95 = normal[math.ceil(0.95 * len(normal)) - 1]
    return statistics.mean(normal), statistics.pstdev(normal), p95


def _metric_summary(series: object, baseline: object) -> dict[str, Any] | None:
    """Describe one series, preferring its own baseline when provided."""
    values = _samples(series)
    if not values:
        return None
    current, peak = values[-1], max(values)
    trend = 'unknown'
    if len(values) > 1:
        trend = 'up' if current > values[0] else 'down' if current < values[0] else 'flat'
    summary: dict[str, Any] = {'current': current, 'trend': trend, 'peak': peak}
    if isinstance(series, dict):
        baseline = series.get('baseline', baseline)
        labels = series.get('metric')
        if isinstance(labels, dict) and labels:
            summary['metric'] = {str(k)[:32]: str(v)[:48] for k, v in islice(labels.items(), 4)}

    stats = _baseline_stats(baseline)
    if stats is None:
        return summary
    mean, std, p95 = stats
    summary.update(baseline_mean=mean, baseline_std=std, baseline_p95=p95,
                   ratio=_number(current / mean) if mean else None,
                   zscore=_number((current - mean) / std) if std and std > 0 else None,
                   peak_zscore=_number((peak - mean) / std) if std and std > 0 else None)
    return summary


def _metrics_summary(data: object, baseline: object) -> dict[str, Any] | None:
    """Normalize scalar, vector, matrix and snapshot responses before summarizing."""
    series = [data]
    if isinstance(data, dict):
        baseline = data.get('baseline', baseline)
        series = data.get('result', series)
        if data.get('resultType') == 'scalar':
            series = [{'value': series}]
        elif not isinstance(series, list):
            return None
    summaries = []
    for item in series:
        if metric := _metric_summary(item, baseline):
            summaries.append(metric)
            if len(summaries) == _SUMMARY_LIMIT:
                break
    if not summaries:
        return None
    return summaries[0] if len(summaries) == 1 else {'series': summaries}


class _SpanSummary(TypedDict):
    serviceName: str
    operationName: str
    upstream: str | None
    downstream: str
    duration_us: float | None
    error: bool


def _service_name(span: dict[str, Any], processes: dict[str | int, Any]) -> str:
    """Jaeger may embed a process or refer to the trace's process table."""
    process = span.get('process')
    process_id = span.get('processID')
    if (not isinstance(process, dict) or not process) and isinstance(process_id, (str, int)):
        process = processes.get(process_id)
    service = process.get('serviceName') if isinstance(process, dict) else None
    return str(service or span.get('serviceName') or 'unknown')[:64]


def _span_error(span: dict[str, Any]) -> bool:
    """Prefer the last explicit error tag, falling back to the span flag."""
    error = span.get('error')
    tags = span.get('tags')
    if isinstance(tags, dict):
        error = tags.get('error', error)
    elif isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, dict) and tag.get('key') == 'error':
                error = tag.get('value')
    return str(error).lower() == 'true'


def _parent_id(span: dict[str, Any]) -> str | int | None:
    """Prefer a CHILD_OF reference over the legacy parentSpanID field."""
    references = span.get('references')
    if isinstance(references, list):
        for ref in references:
            if isinstance(ref, dict) and ref.get('refType', 'CHILD_OF') == 'CHILD_OF':
                parent_id = ref.get('spanID')
                if isinstance(parent_id, (str, int)):
                    return parent_id
    parent_id = span.get('parentSpanID')
    return parent_id if isinstance(parent_id, (str, int)) else None


def _trace_candidates(trace: object) -> Iterator[_SpanSummary]:
    """Resolve parents inside one trace, including parents below the slow-span threshold."""
    if not isinstance(trace, dict) or not isinstance(trace.get('spans'), list):
        return
    processes = trace.get('processes')
    if not isinstance(processes, dict):
        processes = {}
    spans = [span for span in trace['spans'] if isinstance(span, dict)]
    by_id = {s['spanID']: s for s in spans if s.get('spanID') and isinstance(s['spanID'], (str, int))}
    for span in spans:
        error = _span_error(span)
        duration = _number(span.get('duration'))
        if not error and (duration is None or duration < 500_000):
            continue
        parent = by_id.get(_parent_id(span))
        upstream = _service_name(parent, processes) if parent else None
        downstream = _service_name(span, processes)
        yield {'serviceName': downstream, 'operationName': str(span.get('operationName', ''))[:80],
               'upstream': upstream, 'downstream': downstream, 'duration_us': duration, 'error': error}


def _trace_summary(data: object) -> dict[str, list[_SpanSummary]] | None:
    """Deduplicate by edge, operation and error, then rank errors before slow spans."""
    spans: dict[tuple[str | None, str, str, bool], _SpanSummary] = {}
    for trace in data if isinstance(data, list) else [data]:
        for span in _trace_candidates(trace):
            key = (span['upstream'], span['downstream'], span['operationName'], span['error'])
            if key not in spans or (span['duration_us'] or 0) > (spans[key]['duration_us'] or 0):
                spans[key] = span
    ranked = sorted(spans.values(), key=lambda s: (s['error'], bool(s['upstream']), s['duration_us'] or 0),
                    reverse=True)
    return {'spans': ranked[:_SUMMARY_LIMIT]} if ranked else None


def summarize_observation(source: str, raw_value: dict) -> dict:
    """Enrich parseable telemetry without changing the input or losing the raw response."""
    if source not in ('metrics', 'traces'):
        return raw_value
    payload: object = raw_value
    if not any(k in raw_value for k in ('data', 'samples', 'values', 'series', 'spans')):
        payload = raw_value.get('stdout') or raw_value.get('output') or raw_value
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return raw_value

    data = payload.get('data', payload) if isinstance(payload, dict) else payload
    summary: dict[str, Any] | None
    if source == 'traces':
        summary = _trace_summary(data)
    else:
        baseline = raw_value.get('baseline')
        if isinstance(payload, dict):
            baseline = payload.get('baseline', baseline)
        summary = _metrics_summary(data, baseline)
    return {**raw_value, 'structured_summary': summary} if summary else raw_value


def _request_fields(args: dict[str, Any]) -> dict[str, str]:
    """Snapshot lookup and the observation ledger share these exact fields."""
    return {k: args.get(k, '') for k in ('source', 'target', 'query')}


async def _observe(args: dict[str, Any], ctx: RunContext) -> dict[str, Any]:
    if getattr(ctx, 'observation_backend', None) is not None:
        return await ctx.observation_backend.observe(args, ctx)
    if ctx.evaluation:
        key = json.dumps(_request_fields(args), sort_keys=True, ensure_ascii=False)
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


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode('utf-8')


def _bounded_response(value: dict[str, Any], artifact: str) -> dict[str, Any]:
    """Keep the highest-ranked summary entries before spending bytes on raw output."""
    response = {**value, 'artifact_ref': artifact}
    encoded = _encoded(response)
    if len(encoded) <= _RESPONSE_BYTES:
        return response
    response = {'status': value.get('status', 'unknown'), 'truncated': True,
                'artifact_ref': artifact, 'output_excerpt': ''}
    if 'structured_summary' in value:
        response['structured_summary'] = value['structured_summary']
        # Escaped metric labels can overflow the limit even with an empty excerpt.
        while len(_encoded(response)) > _RESPONSE_BYTES:
            summary = response.pop('structured_summary')
            if not isinstance(summary, dict):
                break
            key = 'series' if 'series' in summary else 'spans'
            rows = summary.get(key)
            if not isinstance(rows, list) or len(rows) <= 1:
                break
            response['structured_summary'] = {key: rows[:min(len(rows) - 1, _SUMMARY_LIMIT)]}
    space = _RESPONSE_BYTES - len(_encoded(response))
    excerpt = encoded[:max(0, space)].decode('utf-8', errors='ignore')
    while excerpt and len(_encoded(excerpt)) - 2 > space:
        excerpt = excerpt[:len(excerpt) // 2]
    response['output_excerpt'] = excerpt
    return response


def observation_record(entry: dict[str, Any]) -> dict[str, str]:
    request = entry.get('request', entry)
    return {**_request_fields(request), 'status': entry.get('result', entry).get('status', 'unknown')}


async def observe(args: dict[str, Any], ctx: RunContext) -> dict[str, Any]:
    from uuid import uuid4
    value = summarize_observation(args.get('source', ''), redact(await _observe(args, ctx)))
    artifact = ctx.write_artifact('observations/' + uuid4().hex + '.json', value)
    value = _bounded_response(value, artifact)
    entry = {'request': redact(args), 'result': value}
    ctx.observations.append(entry)
    # Keep the entire request ledger, but only eight full results for schema retries.
    if len(ctx.observations) > 8:
        old = ctx.observations[-9]
        old['result'] = {'status': observation_record(old)['status']}
    ctx.emit('observation_received', **observation_record(entry), artifact_ref=artifact,
             truncated=value.get('truncated', False))
    return value


def make_server(ctx: RunContext) -> McpSdkServerConfig:
    def response(value: dict[str, Any]) -> dict[str, Any]:
        return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}]}

    @tool('observe', 'Read metrics (PromQL query), traces, logs, status, flags (query=flag name), or deployment snapshot.',
          {'source': str, 'target': str, 'query': str})
    async def observation_tool(args: dict[str, Any]) -> dict[str, Any]:
        value = await observe(args, ctx)
        return response(value)

    @tool('remediate', 'Execute one approved command and independently check recovery; never repeat it.',
          {'command': str})
    async def remediation_tool(args: dict[str, Any]) -> dict[str, Any]:
        return response(await remediation.execute_remediation(args.get('command', ''), ctx=ctx))

    return create_sdk_mcp_server(name='ops', version='2.0.0', tools=[observation_tool, remediation_tool])
