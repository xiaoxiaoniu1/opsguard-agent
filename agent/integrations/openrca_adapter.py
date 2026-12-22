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


def _matches(target: str, component: str) -> bool:
    """Market's node-1.adservice-0 is also addressable by node or pod."""
    return not target or target == component or target in component.split(".")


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
    """Compute one Fault-Free Profile with population std and nearest-rank P95.

    A flat baseline can establish a change but cannot define a Z score.
    Both rises and falls qualify for the first deviation beyond three std.
    """
    peak = max(value for _, value in series)
    mean = std = p95 = zscore = first = None
    if baseline:
        baseline.sort()
        mean = statistics.mean(baseline)
        std = statistics.pstdev(baseline)
        p95 = baseline[math.ceil(0.95 * len(baseline)) - 1]
        if std:
            deviation = (peak - mean) / std
            zscore = deviation if math.isfinite(deviation) else None
        if len(baseline) >= 2:
            first = min(
                (timestamp for timestamp, value in series if abs(value - mean) > 3 * std),
                default=None,
            )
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
    }


def _profiles(rows: _TimedRows, target: str, query: str, start: float) -> _Summary | None:
    """Rank only series observed in the fault window, using strictly earlier baselines."""
    normal: defaultdict[tuple[str, str], list[float]] = defaultdict(list)
    faults: defaultdict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    for timestamp, row in rows:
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
            if timestamp < start:
                normal[key].append(value)
            else:
                faults[key].append((timestamp, value))

    if not faults:
        return None
    ranking = [
        _profile(component, metric, normal[component, metric], series)
        for (component, metric), series in faults.items()
    ]
    ranking.sort(key=lambda profile: (
        profile["first_anomaly_ts"] is None,
        profile["first_anomaly_ts"],
        -abs(profile["peak_zscore"] or 0),
        profile["component"],
        profile["metric"],
    ))
    return {"ranking": ranking[:_LIMIT], "series_count": len(ranking)}


def _logs(rows: _TimedRows, target: str, query: str) -> _Summary | None:
    """Stream matching messages, preferring error examples and then earlier events."""
    def examples() -> Iterator[_Row]:
        for timestamp, row in rows:
            component = _component(row)
            message = str(row.get("message") or row.get("value") or row.get("log") or row.get("content") or "")
            if message and _matches(target, component) and query in message.casefold():
                yield {"timestamp": timestamp, "component": component[:100], "message": message[:300]}

    logs = heapq.nsmallest(
        _LIMIT, examples(), key=lambda log: (not _LOG_ERROR.search(log["message"]), log["timestamp"])
    )
    return {"examples": logs} if logs else None


class _Span(NamedTuple):
    timestamp: float
    trace: Hashable | None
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


def _traces(rows: _TimedRows, target: str, query: str, end: float, system: str) -> _Summary | None:
    """Resolve parents only within the same trace, even when children appear first."""
    parents: dict[tuple[Hashable | None, Hashable | None], str] = {}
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
        calls.append(_Span(
            timestamp=timestamp,
            trace=trace,
            parent=row.get("parent_span") or row.get("parent_id") or row.get("pid"),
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
        ))

    def spans() -> Iterator[_Row]:
        for call in calls:
            upstream = str(call.upstream or parents.get((call.trace, call.parent), ""))
            if not (_matches(target, upstream) or _matches(target, call.downstream)):
                continue
            if query not in f"{call.trace} {upstream} {call.downstream} {call.operation}".casefold():
                continue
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
    return {"spans": ranked} if ranked else None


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
        lower = start - self.normal_window_s if source == "metrics" and self.profiles else start
        rows = self._visible_rows(source, lower, end)
        if source == "metrics":
            summary = _profiles(rows, target, text, start)
        elif source == "logs":
            summary = _logs(rows, target, text)
        else:
            summary = _traces(rows, target, text, end, self.system)
        if not summary:
            return {"status": "unavailable", "reason": "no_matching_telemetry"}
        if source == "metrics" and self.profiles:
            summary["normal_start"] = lower
        elif source == "metrics":
            summary["ranking"] = [
                {key: profile[key] for key in ("component", "metric", "fault_peak")}
                for profile in summary["ranking"]
            ]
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
        return await asyncio.to_thread(self._query, source, target, text, start, end)
