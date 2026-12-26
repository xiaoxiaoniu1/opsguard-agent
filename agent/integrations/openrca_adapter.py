"""Read-only OpenRCA telemetry for one task at a time.

Only the evaluator sees task labels. Observation requests can narrow the
public task window but cannot move its cutoff. All comparisons use Unix
seconds. CSV is streamed with the standard library, Parquet with pyarrow.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Hashable, Iterable, Iterator, Mapping
import csv
from datetime import datetime, timedelta, timezone
import heapq
from itertools import pairwise
import json
import math
from pathlib import Path
import re
import statistics
from typing import Any, NamedTuple

_CST = timezone(timedelta(hours=8))
_DATASETS = ("Bank", "Telecom", "Market", "Market/cloudbed-1", "Market/cloudbed-2")
_LIMIT = 8
_BOUNDS = {"t_start", "start", "t_end", "end"}
_COMPONENT_FIELDS = (
    "cmdb_id", "component", "service", "service_name", "serviceName", "tc", "container", "container_name",
)
_WIDE_METRICS = ("rr", "sr", "cnt", "count", "mrt", "avg_time", "num", "succee_num", "succee_rate")
_LOG_ERROR = re.compile(r"error|fail|exception|timeout|exhaust|fatal", re.I)
_LOG_VALUE = re.compile(
    r"""(\b(?:HTTP(?:/1\.[\dx]|/2)?|status(?:_code)?|code)["']?(?:\s*[:=]\s*|\s+)["']?[45]\d{2}\b(?!\.\d))"""
    r"|\b(?:0x[\da-f]+|[\da-f]{6,})\b|(?:\d{1,3}\.){3}\d{1,3}|\d+(?:\.\d+)?", re.I,
)
_REPLICA = re.compile(r"([A-Za-z]{3,})2?-\d+")
_TIME_FIELDS = ("timestamp", "startTime", "start_time", "ts", "time")

_Row = dict[str, Any]
_TimedRows = Iterable[tuple[float, _Row]]
_Summary = dict[str, Any]


def _unit_scale(number: float) -> float:
    for scale in (1e9, 1e6, 1e3):
        if abs(number) >= 1e8 * scale:
            return scale
    return 1.0


def _rows(path: Path, lower: float | None = None, upper: float | None = None) -> Iterator[_Row]:
    """Read one table, pushing numeric window bounds into Parquet row groups when safe."""
    if path.suffix != ".parquet":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            yield from csv.DictReader(stream)
        return

    try:
        import pyarrow as pa
        import pyarrow.compute as pc
        from pyarrow.parquet import ParquetFile
    except ImportError as exc:
        raise RuntimeError("Reading OpenRCA Parquet files requires pyarrow") from exc
    with ParquetFile(path) as table:
        schema = table.schema_arrow
        ts_name = next((name for name in _TIME_FIELDS if name in schema.names), None)
        if (
            lower is not None
            and upper is not None
            and ts_name is not None
            and (
                pa.types.is_integer(schema.field(ts_name).type)
                or pa.types.is_floating(schema.field(ts_name).type)
            )
        ):
            col_index = schema.get_field_index(ts_name)
            meta = table.metadata
            for rg in range(table.num_row_groups):
                col_meta = (
                    meta.row_group(rg).column(col_index)
                    if 0 <= col_index < meta.num_columns
                    else None
                )
                stat = col_meta.statistics if col_meta and col_meta.path_in_schema == ts_name else None
                if (
                    stat is not None
                    and stat.has_min_max
                    and stat.null_count == 0
                    and math.isfinite(float(stat.min))
                    and math.isfinite(float(stat.max))
                ):
                    lo_val, hi_val = float(stat.min), float(stat.max)
                    scale = _unit_scale(lo_val)
                    if scale == _unit_scale(hi_val) and (lo_val >= 0 or hi_val <= 0):
                        if hi_val / scale < lower or lo_val / scale > upper:
                            continue
                        rg_table = table.read_row_group(rg)
                        scaled = pc.divide(pc.cast(rg_table[ts_name], pa.float64()), scale)
                        mask = pc.and_(pc.greater_equal(scaled, lower), pc.less_equal(scaled, upper))
                        filtered = rg_table.filter(mask)
                        if filtered.num_rows:
                            yield from filtered.to_pylist()
                        continue
                for batch in table.iter_batches(batch_size=8192, row_groups=[rg]):
                    yield from batch.to_pylist()
            return
        for batch in table.iter_batches(batch_size=8192):
            yield from batch.to_pylist()


def _timestamp(value: Any) -> float:
    """Normalize Unix s/ms/µs/ns or ISO time, assuming UTC+8 for naive dates."""
    if value is None or isinstance(value, bool):
        raise ValueError("missing timestamp")
    try:
        number = float(value)
    except (ValueError, TypeError):
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_CST)
        return parsed.timestamp()
    if not math.isfinite(number):
        raise ValueError("invalid timestamp")
    scale = _unit_scale(number)
    return number / scale if scale != 1.0 else number


def _window(row: _Row) -> tuple[float, float]:
    """Use the explicit bounds or public instruction, never the hidden incident time."""
    if "t_start" in row and "t_end" in row:
        start = _timestamp(row["t_start"])
        end = _timestamp(row["t_end"])
        if start > end:
            raise ValueError("reversed OpenRCA window")
        return start, end

    instruction = row.get("instruction", "")
    date = re.search(r"\b[A-Za-z]+ \d{1,2}, \d{4}\b", instruction)
    clocks = re.findall(r"\b\d{1,2}:\d{2}\b", instruction)
    if not date or len(clocks) != 2:
        raise ValueError("OpenRCA instruction needs an explicit time range")
    start, end = (
        datetime.strptime(f"{date[0]} {clock}", "%B %d, %Y %H:%M").replace(tzinfo=_CST).timestamp()
        for clock in clocks
    )
    if end < start:  # A question spanning midnight specifies only the first date.
        end += 86400
    return start, end


def _task_table(directory: Path) -> Path | None:
    """Keep the official query table ahead of explicit tasks and record fallbacks."""
    for name in ("query", "tasks", "faults", "record"):
        for extension in ("csv", "parquet"):
            path = directory / f"{name}.{extension}"
            if path.is_file():
                return path
    return None


def _load_table(path: Path, dataset: str) -> Iterator[_Row]:
    """Align each official query with its record by position, as in the generator."""
    is_query = path.stem == "query"
    records = path.with_name("record.csv")
    labels = list(_rows(records)) if is_query and records.is_file() else None
    rows = list(_rows(path))
    if labels is not None and len(rows) != len(labels):
        raise ValueError(f"{dataset}: query/record length mismatch")

    for index, row in enumerate(rows):
        name = dataset or row.get("dataset") or row.get("system")
        if name not in _DATASETS:
            raise ValueError("unrecognized OpenRCA dataset")
        start, end = _window(row)
        task_id = row.get("task_id", row.get("id"))
        task = dict(
            row,
            system=name.split("/")[0],
            dataset=name,
            t_start=start,
            t_end=end,
            task_id=str(task_id) if task_id not in (None, "") else f"{name}:{index}",
        )
        if is_query:
            task["incident"] = f"{name}:{start}:{end}"
        if labels is not None:
            label = labels[index]
            if not start <= _timestamp(label["timestamp"]) <= end:
                raise ValueError(f"{name}:{index}: query/record time mismatch")
            template = label.get("fault_template") or json.dumps(
                [task["system"], label["component"], label["reason"]]
            )
            task.setdefault("fault_template", template)
        yield task


def load_tasks(root: Path) -> list[_Row]:
    """Load benchmark questions or explicit tasks in deterministic dataset order.

    Record components and reasons identify repeated faults for grouping only.
    The requested fields still come from the query.
    """
    tasks: list[_Row] = []
    for dataset in ("", *_DATASETS):
        path = _task_table(Path(root) / dataset)
        if path is not None:
            tasks.extend(_load_table(path, dataset))
    if not tasks:
        raise ValueError("no OpenRCA task tables found")
    return tasks


def _component(row: _Row) -> str:
    for field in _COMPONENT_FIELDS:
        if row.get(field):
            return str(row[field])
    return ""


def _replica_services(parts: list[str]) -> Iterator[str]:
    for part in parts:
        match = _REPLICA.fullmatch(part)
        if match and match[1].casefold() != "node":
            yield match[1]


def canonical_component(raw: str) -> str:
    """Group Market replicas by service while preserving standalone node IDs."""
    return next(_replica_services(raw.split(".")), raw)


def component_tokens(raw: str) -> set[str]:
    """Expose the same node, pod and service aliases for queries and evidence."""
    parts = [part for part in raw.split(".") if part]
    return {raw, *parts, *_replica_services(parts)}


def _matches(target: str, component: str) -> bool:
    return not target or target in component_tokens(component)


def _metrics(row: _Row) -> Iterator[tuple[str, Any]]:
    """Yield named KPIs or the individual columns of a wide app/service row."""
    name = row.get("kpi_name") or row.get("name") or row.get("metric") or row.get("metric_name")
    if name:
        yield str(name), row.get("value")
        return
    for key in _WIDE_METRICS:
        if key in row:
            yield key, row[key]


def _profile(
    component: str, metric: str, baseline: list[float], series: list[tuple[float, float]]
) -> _Row:
    """Keep the signed peak Z score separate from bidirectional anomaly strength."""
    ordered = sorted(series, key=lambda sample: sample[0])
    peak_ts, peak = max(ordered, key=lambda sample: sample[1])
    minimum = min(value for _, value in ordered)
    extreme_ts, extreme = peak_ts, peak
    mean = std = p95 = zscore = first = None
    effective = changepoint = None
    if baseline:
        mean = statistics.mean(baseline)
        std = statistics.pstdev(baseline)
        p95 = sorted(baseline)[math.ceil(0.95 * len(baseline)) - 1]
        if std:
            deviation = (peak - mean) / std
            zscore = deviation if math.isfinite(deviation) else None
        reference = mean
        threshold = max(3 * std, abs(mean) * 0.01, 1e-6)
        if len(baseline) == 1:
            threshold = max(abs(mean) * 0.02, 1e-3)
        elif len(baseline) >= 4 and baseline[-1] != baseline[0] and (
            all(b >= a for a, b in pairwise(baseline)) or all(b <= a for a, b in pairwise(baseline))
        ):
            reference = baseline[-1]
            threshold = max(threshold, 2 * abs(reference - baseline[0]))
        first = next((ts for ts, value in ordered if abs(value - reference) > threshold), None)

    center, spread = mean, std
    samples, floor = ordered, 0.02
    if len(baseline) <= 1 and first is None and len(ordered) >= 6:
        # A prefix can identify a change, but is never part of the normal baseline.
        k = max(3, len(ordered) // 5)
        prefix = [value for _, value in ordered[:k]]
        prefix_mean = statistics.mean(prefix)
        prefix_std = statistics.pstdev(prefix)
        threshold = max(3 * prefix_std, abs(prefix_mean) * 0.05, 1e-3)
        tail = ordered[k:]
        changepoint = next((ts for ts, value in tail if abs(value - prefix_mean) > threshold), None)
        if not baseline or changepoint is not None:
            center, spread = prefix_mean, prefix_std
            samples, floor = tail, 0.05
    if center is not None and spread is not None and (baseline or changepoint is not None):
        # max keeps the earliest sample on ties in the chronological series.
        extreme_ts, extreme = max(samples, key=lambda sample: abs(sample[1] - center))
        if spread == 0 and center == 0:
            strength = math.log1p(abs(extreme))
            effective = round(strength, 3) if baseline else strength
        else:
            strength = abs(extreme - center) / max(spread, abs(center) * floor, 1e-3)
            effective = round(strength, 3) if math.isfinite(strength) else None
    return {
        "component": component[:100],
        "metric": metric[:120],
        "normal_count": len(baseline),
        "normal_mean": mean,
        "normal_std": std,
        "normal_p95": p95,
        "fault_peak": peak,
        "peak_zscore": zscore,
        "first_anomaly_ts": first,
        "fault_min": minimum,
        "peak_ts": peak_ts,
        "extreme_ts": extreme_ts,
        "fault_extreme": extreme,
        "direction": "drop" if center is not None and abs(minimum - center) > abs(peak - center) else "spike",
        "effective_zscore": effective,
        "in_window_changepoint_ts": changepoint,
    }


def _component_anomalies(ranking: list[_Row]) -> list[_Row]:
    """Use all anomalous series, even when one component fills the metric ranking."""
    groups: defaultdict[str, list[tuple[float, _Row]]] = defaultdict(list)
    for profile in ranking:
        onset = profile["first_anomaly_ts"]
        if onset is None:
            onset = profile["in_window_changepoint_ts"]
        if onset is not None:
            groups[canonical_component(profile["component"])].append((onset, profile))

    anomalies = []
    for component, entries in groups.items():
        best_onset, best = max(entries, key=lambda entry: (entry[1]["effective_zscore"] or 0, -entry[0]))
        strength = best["effective_zscore"] or 0
        cutoff = max(3.0, 0.1 * strength)
        significant = [
            ts for ts, p in entries
            if p["effective_zscore"] is None or p["effective_zscore"] >= cutoff
        ]
        onset_cutoff = max(3.0, 0.25 * strength)
        earlier = (
            ts for ts, p in entries
            if ts < best_onset and (p["effective_zscore"] or 0) >= onset_cutoff
            and (p["component"] == best["component"] or best_onset - ts <= 60)
        )
        anomalies.append({
            "component": best["component"],
            "canonical_component": component,
            "top_metric": best["metric"],
            "onset_ts": min(earlier, default=best_onset),
            "dominant_metric_onset_ts": best_onset,
            "earliest_component_onset_ts": min(significant, default=best_onset),
            "peak_ts": best["extreme_ts"],
            "direction": best["direction"],
            "fault_extreme": best["fault_extreme"],
            "normal_mean": best["normal_mean"],
            "effective_zscore": best["effective_zscore"],
            "anomalous_metric_count": len(entries),
        })
    return heapq.nsmallest(_LIMIT, anomalies, key=lambda item: (
        (item["effective_zscore"] or 0) < 3,
        -(item["effective_zscore"] or 0),
        item["onset_ts"],
        item["canonical_component"],
    ))


def _profiles(
    rows: _TimedRows, target: str, query: str, start: float, *, profiles: bool = True,
    task_start: float | None = None,
) -> _Summary | None:
    """Rank only series observed in the fault window, using strictly earlier baselines."""
    normal: defaultdict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    faults: defaultdict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    if task_start is None:
        task_start = start
    for timestamp, row in rows:
        if task_start <= timestamp < start:
            continue
        component = _component(row)
        if not component or not _matches(target, component):
            continue
        for metric, raw in _metrics(row):
            if query not in metric.casefold():
                continue
            try:
                value = float(raw)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(value):
                continue
            key = component, metric
            samples = normal if timestamp < task_start else faults
            samples[key].append((timestamp, value))

    if not faults:
        return None
    ranking: list[_Row]
    if not profiles:
        # Preserve the unprofiled ordering even if a series has a window-local change.
        ranking = [
            {"component": component[:100], "metric": metric[:120], "fault_peak": max(v for _, v in series)}
            for (component, metric), series in faults.items()
        ]
        ranking.sort(key=lambda item: (item["component"], item["metric"]))
        return {"ranking": ranking[:_LIMIT], "series_count": len(ranking)}

    ranking = []
    for (component, metric), series in faults.items():
        history = sorted(normal[component, metric], key=lambda sample: sample[0])
        ranking.append(_profile(component, metric, [value for _, value in history], series))
    ranking.sort(key=lambda profile: (
        profile["first_anomaly_ts"] is None,
        profile["first_anomaly_ts"],
        profile["in_window_changepoint_ts"] is None,
        profile["in_window_changepoint_ts"],
        -(profile["effective_zscore"] or abs(profile["peak_zscore"] or 0)),
        profile["component"],
        profile["metric"],
    ))
    anomalies = _component_anomalies(ranking)
    for profile in ranking[:_LIMIT]:
        del profile["fault_extreme"]
    return {"ranking": ranking[:_LIMIT], "series_count": len(ranking), "component_anomalies": anomalies}


def _logs(rows: _TimedRows, target: str, query: str) -> _Summary | None:
    """Count matching events per component and template, keeping the first original message."""
    examples: dict[tuple[str, str], _Row] = {}
    for timestamp, row in rows:
        component = _component(row)
        message = str(row.get("message") or row.get("value") or row.get("log") or row.get("content") or "")
        if not message or not _matches(target, component) or query not in message.casefold():
            continue
        template = " ".join(_LOG_VALUE.sub(lambda match: match[1] or "#", message).split())
        key = component, template
        if key not in examples:
            examples[key] = {"timestamp": timestamp, "component": component[:100],
                             "message": message[:300], "repeat_count": 0}
        example = examples[key]
        example["repeat_count"] += 1
        if timestamp < example["timestamp"]:
            example.update(timestamp=timestamp, message=message[:300])

    logs = heapq.nsmallest(_LIMIT, examples.values(), key=lambda log: (
        not _LOG_ERROR.search(log["message"]), log["timestamp"], log["component"],
    ))
    return {"examples": logs} if logs else None


class _Span(NamedTuple):
    timestamp: float
    trace: Hashable | None
    span: Hashable | None
    parent: Hashable | None
    upstream: str
    downstream: str
    operation: str
    duration_ms: float
    error: bool


def _completed_duration(row: _Row, timestamp: float, end: float, system: str) -> float | None:
    """Require both the duration and any explicit end time to respect the cutoff."""
    try:
        if "duration_ms" in row or "elapsedTime" in row:
            duration_ms = float(row.get("duration_ms", row.get("elapsedTime")))
        else:
            # Only the Market raw duration column uses microseconds.
            duration_ms = float(row.get("duration", 0)) / (1000 if system == "Market" else 1)
        if not (duration_ms >= 0 and timestamp + duration_ms / 1000 <= end):
            return None
        finished = row.get("end_time", row.get("endTime"))
        if finished is not None and not timestamp <= _timestamp(finished) <= end:
            return None
    except (ValueError, TypeError):
        return None
    return duration_ms


def _record_suspect(
    suspects: dict[str, _Row], call: _Span, upstream: str, exclusive: float, leaf_error: bool
) -> None:
    if call.downstream not in suspects:
        suspects[call.downstream] = {
            "component": call.downstream[:100],
            "canonical_component": canonical_component(call.downstream)[:100],
            "leaf_error_count": 0,
            "error_count": 0,
            "max_exclusive_ms": 0.0,
            "max_total_ms": 0.0,
            "first_anomaly_ts": call.timestamp,
            "upstream_callers": set(),
        }
    item = suspects[call.downstream]
    if upstream:
        item["upstream_callers"].add(upstream[:100])
    # Prefer the earliest error, otherwise the earliest call at maximum exclusive latency.
    if call.error:
        if not item["error_count"] or call.timestamp < item["first_anomaly_ts"]:
            item["first_anomaly_ts"] = call.timestamp
        item["error_count"] += 1
        item["leaf_error_count"] += leaf_error
    elif not item["error_count"] and (exclusive, -call.timestamp) > (
        item["max_exclusive_ms"], -item["first_anomaly_ts"]
    ):
        item["first_anomaly_ts"] = call.timestamp
    item["max_exclusive_ms"] = max(item["max_exclusive_ms"], exclusive)
    item["max_total_ms"] = max(item["max_total_ms"], call.duration_ms)


def _union_ms(intervals: list[tuple[float, float]]) -> float:
    """Count just the part of each child interval not covered by earlier children."""
    covered = 0.0
    right = -math.inf
    for start, end in sorted(intervals):
        if end > right:
            covered += end - max(start, right)
            right = end
    return covered


def _traces(rows: _TimedRows, target: str, query: str, end: float, system: str) -> _Summary | None:
    """Resolve parents only within the same trace, even when children appear first."""
    parents: dict[tuple[Hashable | None, Hashable | None], str] = {}
    child_intervals: defaultdict[tuple[Hashable, Hashable], list[tuple[float, float]]] = defaultdict(list)
    child_has_error: set[tuple[Hashable, Hashable]] = set()
    calls: list[_Span] = []
    for timestamp, row in rows:
        duration_ms = _completed_duration(row, timestamp, end, system)
        if duration_ms is None:
            continue
        trace = row.get("trace_id", row.get("traceId"))
        span = row.get("span_id", row.get("id"))
        component = _component(row)
        if trace and span:
            parents[trace, span] = component
        call = _Span(
            timestamp=timestamp,
            trace=trace,
            span=span,
            parent=row.get("parent_span") or row.get("parent_id") or row.get("pid") or row.get("parent_span_id"),
            upstream=row.get("upstream") or (component if row.get("dsName") else ""),
            downstream=str(row.get("downstream") or row.get("dsName") or component),
            operation=str(
                row.get("operation_name") or row.get("operation") or row.get("serviceName")
                or row.get("callType") or ""
            ),
            duration_ms=duration_ms,
            error=(
                str(row.get("success")).lower() == "false"
                or str(row.get("error")).lower() == "true"
                or str(row.get("status_code", "")) not in {"", "None", "0", "200", "OK"}
            ),
        )
        calls.append(call)
        # Account for all completed children before filtering by target or query.
        if trace and call.parent:
            start_ms = call.timestamp * 1000.0
            child_intervals[trace, call.parent].append((start_ms, start_ms + duration_ms))
            if call.error:
                child_has_error.add((trace, call.parent))

    suspects: dict[str, _Row] = {}

    def spans() -> Iterator[_Row]:
        for call in calls:
            upstream = str(call.upstream or parents.get((call.trace, call.parent), ""))
            downstream_matches = _matches(target, call.downstream)
            if not (downstream_matches or _matches(target, upstream)):
                continue
            if query not in f"{call.trace} {upstream} {call.downstream} {call.operation}".casefold():
                continue
            if downstream_matches and call.downstream:
                key = call.trace, call.span
                union_ms = _union_ms(child_intervals[key]) if key in child_intervals else 0.0
                exclusive = max(0.0, call.duration_ms - union_ms)
                _record_suspect(suspects, call, upstream, exclusive, call.error and key not in child_has_error)
            yield {
                "timestamp": call.timestamp,
                "trace_id": str(call.trace or "")[:80],
                "upstream": upstream[:100] or None,
                "downstream": call.downstream[:100],
                "operation": call.operation[:120],
                "duration_ms": call.duration_ms,
                "error": call.error,
            }

    ranked = heapq.nsmallest(
        _LIMIT, spans(), key=lambda span: (not span["error"], -span["duration_ms"], span["timestamp"])
    )
    if not ranked:
        return None
    for item in suspects.values():
        item["max_exclusive_ms"] = round(item["max_exclusive_ms"], 3)
        item["upstream_callers"] = sorted(item["upstream_callers"])[:4]
    causal_suspects = heapq.nsmallest(_LIMIT, suspects.values(), key=lambda item: (
        item["leaf_error_count"] == 0, item["error_count"] == 0, -item["leaf_error_count"],
        -item["max_exclusive_ms"], item["first_anomaly_ts"], item["component"],
    ))
    return {"spans": ranked, "causal_suspects": causal_suspects}


def _observation_bound(
    args: Mapping[str, Any], filters: Mapping[str, Any], name: str, default: float
) -> float:
    """Allow each bound once, across both spellings and both request locations."""
    values = [params[key] for params in (args, filters) for key in (f"t_{name}", name) if key in params]
    if len(values) > 1:
        raise ValueError(f"duplicate {name} bound")
    return _timestamp(values[0]) if values else default


class OpenRCAObservationBackend:
    """Query a single dataset with task bounds independent of model input."""

    # Unversioned tool clients consume the original Stage 3 summary schema.
    # Direct adapter queries and the v3 ablation driver use the full profile.
    tool_summary_version = 2

    def __init__(
        self, root: Path, task: _Row, *, normal_window_s: float = 1800, profiles: bool = True
    ) -> None:
        dataset = task.get("dataset") or task["system"]
        if dataset not in _DATASETS or not math.isfinite(normal_window_s) or normal_window_s <= 0:
            raise ValueError("invalid dataset or baseline duration")
        self.directory = Path(root) / dataset
        self.system = dataset.split("/")[0]
        self.start, self.end = _window(task)
        self.normal_window_s = normal_window_s
        self.profiles = profiles

    def _telemetry_paths(self, source: str, lower: float, upper: float) -> Iterator[Path]:
        """Select only this cloudbed's tables and intersecting local-date partitions."""
        base = self.directory / "telemetry"
        if not base.is_dir():
            base = self.directory
        first, last = (datetime.fromtimestamp(bound, _CST).strftime("%Y_%m_%d") for bound in (lower, upper))
        directories = [base]
        if base.is_dir():
            directories.extend(
                entry for entry in sorted(base.iterdir())
                if re.fullmatch(r"\d{4}_\d{2}_\d{2}", entry.name) and first <= entry.name <= last
            )
        prefix = source[:-1]
        root = self.directory.resolve()
        for directory in directories:
            paths = [
                *directory.glob(f"{prefix}*.*"),
                *directory.glob(f"{prefix}/*.*"),
                *directory.glob(f"{source}/*.*"),
            ]
            for path in sorted(paths):
                if path.suffix not in {".csv", ".parquet"} or not path.is_file():
                    continue
                if not path.is_symlink() and path.resolve().is_relative_to(root):
                    yield path

    def _visible_rows(self, source: str, lower: float, upper: float) -> Iterator[tuple[float, _Row]]:
        """Drop missing, invalid and out-of-window timestamps before any ranking."""
        for path in self._telemetry_paths(source, lower, upper):
            for row in _rows(path, lower, upper):
                raw = row.get("timestamp", row.get("startTime", row.get("start_time")))
                if raw is None:
                    raw = row.get("ts", row.get("time"))
                try:
                    timestamp = _timestamp(raw)
                except (ValueError, TypeError, OverflowError):
                    continue
                if lower <= timestamp <= upper:
                    yield timestamp, row

    def _query(self, source: str, target: str, text: str, start: float, end: float) -> _Summary:
        # Without profiles, never read pre-window samples, even for top-k selection.
        lower = self.start - self.normal_window_s if source == "metrics" and self.profiles else start
        rows = self._visible_rows(source, lower, end)
        if source == "metrics":
            summary = _profiles(rows, target, text, start, profiles=self.profiles, task_start=self.start)
        elif source == "logs":
            summary = _logs(rows, target, text)
        else:
            summary = _traces(rows, target, text, end, self.system)
        if not summary:
            return {"status": "unavailable", "reason": "no_matching_telemetry"}
        if source == "metrics" and self.profiles:
            summary["normal_start"] = lower
        return {"status": "success", "structured_summary": dict(summary, t_start=start, t_end=end)}

    def _parse_query(self, args: Mapping[str, Any], query: str) -> tuple[str, float, float]:
        """Accept a literal filter or JSON with text/metric and a narrower interval."""
        if args.keys() - ({"source", "target", "query"} | _BOUNDS):
            raise ValueError("unknown observation argument")
        filters = json.loads(query) if query.lstrip().startswith("{") else {"text": query}
        if filters.keys() - ({"metric", "text"} | _BOUNDS):
            raise ValueError("unknown observation filter")
        text = filters.get("metric", filters.get("text", ""))
        if not isinstance(text, str):
            raise ValueError("expected a string filter")
        start = _observation_bound(args, filters, "start", self.start)
        end = _observation_bound(args, filters, "end", self.end)
        if not self.start <= start <= end <= self.end:
            raise ValueError("query falls outside the task window")
        return ("" if text == "*" else text.casefold()), start, end

    async def observe(self, args: Mapping[str, Any], ctx: object) -> _Summary:
        """Validate the entire request before dispatching read-only I/O to a thread."""
        source = args.get("source")
        target = args.get("target", "")
        query = args.get("query", "")
        if (
            source not in ("metrics", "logs", "traces")
            or not isinstance(target, str) or len(target) > 256
            or not isinstance(query, str) or len(query) > 8000
        ):
            return {"status": "denied", "reason": "invalid_observation_arguments"}
        try:
            text, start, end = self._parse_query(args, query)
        except (ValueError, OverflowError, RecursionError):
            return {"status": "denied", "reason": "invalid_or_out_of_window_query"}
        target = "" if target.strip() in {"*", "all", "any", "unknown", "<svc>", "<hop>", "<consumer>"} else target
        result = await asyncio.to_thread(self._query, source, target, text, start, end)
        if (source == "metrics" and self.profiles and self.tool_summary_version == 2
                and getattr(ctx, "observation_backend", None) is self):
            summary = result.get("structured_summary", {})
            for item in summary.get("component_anomalies", []):
                del item["dominant_metric_onset_ts"], item["earliest_component_onset_ts"]
            for profile in summary.get("ranking", []):
                if not profile["normal_count"]:
                    profile["effective_zscore"] = None
        return result
