"""Project scored dev runs to small, label-free tool traces before proposing."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from agent.evolution.schemas import DataLeakageError

DEV = ("dev", "dev_50")
SOURCES = {"metrics", "traces", "logs", "status", "flags", "deploys"}


@dataclass(frozen=True)
class Trace:
    """Only successful observation sources and tool names leave a run directory."""

    split: str
    run_id: str
    task_id: str
    failure_class: str
    symptom: str
    observations: tuple[str, ...]
    tools: tuple[str, ...]


@dataclass(frozen=True)
class FailurePattern:
    """One failure class with a matching success, if available, for each failure."""

    failure_class: str
    failures: tuple[Trace, ...]
    contrasts: tuple[Trace | None, ...]

    @property
    def evidence(self) -> tuple[Trace, ...]:
        """Keep failures first and count each shared contrast only once."""
        return tuple(dict.fromkeys(t for t in (*self.failures, *self.contrasts) if t is not None))


@dataclass(frozen=True)
class MiningResult:
    """All eligible runs and failure groups ordered by descending frequency."""

    runs: tuple[Trace, ...]
    patterns: tuple[FailurePattern, ...]


def require_dev(split: object) -> None:
    """Reject missing and non-development provenance before proposal generation."""
    if split not in DEV:
        raise DataLeakageError("explicit dev or dev_50 split required")


def _check_labels(row: object) -> None:
    """A valid outer split cannot override a conflicting nested split."""
    if isinstance(row, Mapping):
        if "split" in row:
            require_dev(row["split"])
        for value in row.values():
            _check_labels(value)
    elif isinstance(row, (list, tuple)):
        for value in row:
            _check_labels(value)


def _read(path: Path) -> str:
    if path.is_symlink():
        raise DataLeakageError("linked run artifacts are not allowed")
    return path.read_text(encoding="utf-8")


def _trace(directory: Path, grades: Mapping[str, Mapping[str, Any]]) -> Trace:
    """Bind all artifacts to one run, then discard raw tool results and labels."""
    report = json.loads(_read(directory / "report.json"))
    _check_labels(report)
    meta = report.get("meta") or {}
    manifest_path = directory / "manifest.json"
    manifest = json.loads(_read(manifest_path)) if manifest_path.exists() else {}
    _check_labels(manifest)
    run_id = meta.get("run_id") or report.get("run_id") or manifest.get("run_id")
    grade = grades.get(run_id, report.get("graded") or {})
    records = (report, meta, manifest, grade)
    split = next((r["split"] for r in records if "split" in r), None)
    require_dev(split)
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("explicit run_id required")
    task_ids = {str(r[k]) for r in records for k in ("task_id", "scenario") if r.get(k) is not None}
    if len(task_ids) > 1 or any(r.get("run_id", run_id) != run_id for r in records):
        raise DataLeakageError("inconsistent task or run identity")
    task_id = next(iter(task_ids), run_id)
    observations: list[str] = []
    tools: list[str] = []
    for line in _read(directory / "events.jsonl").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        _check_labels(event)
        if event.get("run_id", run_id) != run_id or str(event.get("task_id", task_id)) != task_id:
            raise DataLeakageError("mixed event streams")
        if event.get("event") == "observation_received":
            source = event.get("request", event).get("source")
            if source in SOURCES and event.get("result", event).get("status") in ("ok", "completed", "success"):
                observations.append(source)
        if event.get("event") == "tool_requested":
            tools.append(event["tool"])

    failure = grade.get("failure_class") or report.get("failure_class") or meta.get("failure_class")
    passed = grade.get("passed", report.get("passed"))
    if not failure and passed is True:
        failure = "PASSED"
    if not failure and passed is False:
        # Stage 1 can classify a verification/degradation failure without gold labels.
        from eval.grader import classify_failure
        failure = classify_failure({}, report, {"passed": False, "checks": grade.get("checks", {})})
    if not failure or (("passed" in grade or "passed" in report) and passed is not (failure == "PASSED")):
        raise ValueError("missing or inconsistent run grade")
    alert = report.get("alert") or {}
    symptom = (alert.get("alertname") or alert.get("summary") or report.get("symptom_signature")
               or alert.get("service") or "")
    return Trace(split, run_id, task_id, failure, symptom, tuple(dict.fromkeys(observations)), tuple(tools))


def mine(run_dirs: Iterable[str | Path], *, grades: Iterable[Mapping[str, Any]] = ()) -> MiningResult:
    """Join grades by run ID, then pair successes by task before symptom.

    A run must supply its own provenance. Directory names never establish a split.
    """
    index: dict[str, Mapping[str, Any]] = {}
    for row in grades:
        _check_labels(row)
        if row["run_id"] in index:
            raise ValueError("duplicate grade")
        index[row["run_id"]] = row
    runs = tuple(sorted((_trace(Path(d), index) for d in run_dirs), key=lambda t: t.run_id))
    ids = {t.run_id for t in runs}
    if len(ids) != len(runs) or index.keys() - ids:
        raise ValueError("duplicate run or unmatched grade")
    groups: defaultdict[str, list[Trace]] = defaultdict(list)
    by_task: dict[str, Trace] = {}
    by_symptom: dict[str, Trace] = {}
    for run in runs:
        if run.failure_class == "PASSED":
            by_task[run.task_id] = run
            if run.symptom:
                by_symptom[run.symptom] = run
        else:
            groups[run.failure_class].append(run)
    patterns: list[FailurePattern] = []
    for name, failures in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        contrasts = tuple(by_task.get(f.task_id) or by_symptom.get(f.symptom) for f in failures)
        patterns.append(FailurePattern(name, tuple(failures), contrasts))
    return MiningResult(runs, tuple(patterns))
