"""Recompute compatible experiment panels from immutable manifests and task records."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
import hashlib
from itertools import chain, combinations
import json
import math
from pathlib import Path
import statistics
from typing import Any, TYPE_CHECKING

from eval import grader, openrca_runner
from eval.aggregate import (
    aggregate_records,
    atomic_write_json,
    canonical_digest,
    collect_costs,
    is_finite_nonnegative,
    sha256_file,
)

if TYPE_CHECKING:
    from agent.evolution.schemas import GateReport

Record = dict[str, Any]
TaskGroup = dict[str, Record]
MODES = ("scripted", "replay", "live_llm")
PENDING = "[待服务器实测填充]"
VERSIONS = {
    "internal": grader.VERSION,
    "openrca": openrca_runner.OPENRCA_GRADER_VERSION,
    "gemma4": "swegemma-0.2.11",
    "swebench": "swebench-4.1.0",
}
GEMMA_FIELDS = (
    "patch_empty", "patch_files", "patch_lines", "touched_gold_file", "paid_calls",
    "first_source_edit_call", "edit_failures", "repeated_calls", "cmd_timeouts", "nudges",
    "submitted", "delegated", "analyzer_calls", "post_delegation_searches",
)
OPENRCA_ARMS = ("B0", "B1", "B2", "B3")
GEMMA_ARMS = ("C0", "C1", "C2", "C4", "C5")
GEMMA_OPTIONAL_ARMS = ("C6", "C7")
SWE_ARMS = ("mini", "opsguard")


def digest(value: object) -> str:
    """Existing server manifests use sorted ASCII JSON with spaces after separators."""
    payload = json.dumps(value, sort_keys=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Preserve names previously re-exported by this module.
file_hash = sha256_file
write = atomic_write_json


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}:{exc.lineno}: invalid JSON ({exc.msg})") from exc


def _lines(path: Path) -> Iterator[Record]:
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{number}: invalid JSON ({exc.msg})") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{number}: expected a JSON object")
            yield row


def _version(row: Record) -> str:
    version = row.get("grade_version", row.get("grader_version"))
    if not isinstance(version, str) or row.get("grader_version", version) != version:
        raise ValueError("missing or inconsistent grader version")
    return version


def _check_manifest_digest(manifest: Record, kind: str) -> None:
    """Verify the manifest checksum using the originating driver's JSON encoding."""
    if "driver" not in manifest and "code_and_skill_hashes" not in manifest:
        return  # Older fixtures carry only an opaque ID shared with their rows.
    payload = {key: value for key, value in manifest.items() if key != "manifest_id"}
    if kind == "internal":
        from eval.multi_run import manifest_digest

        valid = manifest_digest(payload) == manifest["manifest_id"]
    else:
        expected = manifest["manifest_id"]
        valid = canonical_digest(payload) == expected or digest(payload) == expected
    if not valid:
        raise ValueError(f"{kind}: manifest_id checksum mismatch")


def _manifest(directory: Path, kind: str) -> Record:
    path = directory / "manifest.json"
    manifest = _read(path)
    if not isinstance(manifest, dict) or not manifest.get("manifest_id") or manifest.get("benchmark", kind) != kind:
        raise ValueError(f"{path}: invalid manifest_id or benchmark for {kind}")
    if _version(manifest) != VERSIONS[kind]:
        raise ValueError(f"{path}: incompatible grader version for {kind}, expected {VERSIONS[kind]}")
    if "mode" in manifest and manifest["mode"] not in MODES:
        raise ValueError(f"{path}: invalid evaluation mode {manifest['mode']!r}")
    if kind != "internal" and "mode" not in manifest:
        raise ValueError(f"{path}: missing evaluation mode")
    _check_manifest_digest(manifest, kind)
    return manifest


def _validate(row: Record, manifest: Record, arm: str | None = None, split: str | None = None) -> str:
    if row.get("manifest_id") != manifest["manifest_id"]:
        raise ValueError("manifest_id mismatch")
    if _version(row) != _version(manifest):
        raise ValueError("grader version mismatch")
    mode = row.get("mode", manifest.get("mode"))
    if mode not in MODES or manifest.get("mode", mode) != mode:
        raise ValueError("missing or conflicting evaluation mode")
    if row.get("variant", arm) != arm or row.get("split", split) != split:
        raise ValueError(f"variant or split mismatch, expected variant={arm!r}, split={split!r}")
    return mode


def _add(group: TaskGroup, key: str, row: Record, field: str) -> None:
    """Normalize the outcome before classifying or pairing a task."""
    if key in group:
        raise ValueError(f"duplicate task {key}")
    outcome = row.get(field)
    if not isinstance(outcome, bool):
        row[field] = None
        classification = "UNKNOWN"
    elif outcome:
        classification = "RESOLVED" if field == "resolved" else "PASSED"
    else:
        classification = row.get("failure_class") or "OTHER_FAILURE"
        if classification in ("PASSED", "RESOLVED"):
            raise ValueError(f"{key}: inconsistent outcome and classification")
    row["failure_class"] = classification
    group[key] = row


def _stats(
    rows: list[Record], outcome: str, latency: str, *, dependencies: Sequence[Record] = ()
) -> Record:
    """Use known target outcomes as the rate denominator and charge dependencies once."""
    passed = sum(row.get(outcome) is True for row in rows)
    known = sum(isinstance(row.get(outcome), bool) for row in rows)
    times = sorted(row[latency] for row in rows if is_finite_nonnegative(row.get(latency)))
    amounts, unknown_costs = collect_costs(chain(rows, dependencies))
    subtotal = math.fsum(amounts) if amounts else None
    total = None if unknown_costs else subtotal
    return {
        "n": len(rows),
        "passed": passed,
        "known": known,
        "unknown": len(rows) - known,
        "rate": passed / known if known else None,
        "failure_class_counts": dict(Counter(row["failure_class"] for row in rows)),
        "latency_n": len(times),
        "p50_s": statistics.median(times) if times else None,
        "p95_s": times[math.ceil(.95 * len(times)) - 1] if times else None,
        "known_cost_usd": subtotal,
        "unknown_cost_runs": unknown_costs,
        "total_cost_usd": total,
        "usd_per_success": total / passed if passed and known == len(rows) and total is not None else None,
        "dependency_runs": len(dependencies),
    }


def _compare(left: TaskGroup, right: TaskGroup, field: str) -> Record:
    matched = left.keys() & right.keys()
    known = [
        key for key in sorted(matched)
        if isinstance(left[key].get(field), bool) and isinstance(right[key].get(field), bool)
    ]
    transitions = Counter((left[key]["failure_class"], right[key]["failure_class"]) for key in known)
    return {
        "matched": len(matched),
        "paired_known": len(known),
        "gains": [key for key in known if not left[key][field] and right[key][field]],
        "losses": [key for key in known if left[key][field] and not right[key][field]],
        "transitions": [
            {"from": before, "to": after, "n": count}
            for (before, after), count in sorted(transitions.items())
        ],
    }


def _arm_stats(kind: str, rows: list[Record], field: str, dependencies: Sequence[Record]) -> Record:
    latency = {"internal": "total_latency_s", "gemma4": "duration_seconds"}.get(kind, "latency_s")
    stats = _stats(rows, field, latency, dependencies=dependencies)
    if kind == "internal":
        report = aggregate_records([*rows, *dependencies])
        for name in ("effectiveness", "denominators", "unknowns"):
            stats[name] = report[name]
    elif kind == "openrca":
        stats["scores"] = openrca_runner.summarize(rows)
    elif kind == "swebench":
        stats["nonempty_patches"] = sum(bool(row["model_patch"].strip()) for row in rows)

    fields = ("task_turns", "tool_calls", "total_tokens")
    if kind == "gemma4":
        fields += GEMMA_FIELDS
    stats["metrics"] = {}
    for name in fields:
        values = [
            row[name] for row in rows
            if isinstance(row.get(name), bool) or is_finite_nonnegative(row.get(name))
        ]
        if values:
            stats["metrics"][name] = {"mean": statistics.fmean(values), "n": len(values)}
    return stats


def _panel(
    kind: str, split: str, mode: str, manifest: Record, groups: dict[str, TaskGroup],
    planned: int | None, *, dependencies: dict[str, list[Record]] | None = None,
) -> Record:
    field = {"internal": "passed", "openrca": "top1"}.get(kind, "resolved")
    arms = {}
    for arm, group in sorted(groups.items()):
        dependency_rows = (dependencies or {}).get(arm, [])
        arms[arm] = _arm_stats(kind, list(group.values()), field, dependency_rows)
    return {
        "benchmark": kind,
        "split": split,
        "mode": mode,
        "manifest_id": manifest["manifest_id"],
        "grade_version": _version(manifest),
        "model": manifest.get("role_models", manifest.get("model")),
        "planned": planned,
        "outcome": field,
        "arms": arms,
        "pairs": [
            {"left": left, "right": right, **_compare(groups[left], groups[right], field)}
            for left, right in combinations(sorted(groups), 2)
        ],
    }


def internal_panels(directory: Path) -> list[Record]:
    """Keep repeated scenarios, dependencies and comparison arms isolated by mode."""
    manifest = _manifest(directory, "internal")
    expected = manifest.get("expected", {})
    names = manifest.get("scenarios", list(expected))
    contrastive = names and all("require_evidence" in expected.get(name, {}) for name in names)
    split = "contrastive" if contrastive else "internal"
    planned = sum(expected.get(name, {}).get("runs", manifest.get("default_runs", 1)) for name in names)
    groups = defaultdict(lambda: defaultdict(dict))
    dependencies = defaultdict(lambda: defaultdict(list))
    for path in sorted(directory.glob("multi_run_*.jsonl")):
        for row in _lines(path):
            arm = row.get("variant", "OpsGuard")
            mode = _validate(row, manifest, arm)
            row["grade_version"] = _version(row)
            if row.get("record_type") == "dependency":
                dependencies[mode][arm].append(row)
                continue
            scenario = row.get("scenario")
            if row.get("record_type", "target") != "target" or scenario is None or (names and scenario not in names):
                raise ValueError(f"{path}: invalid internal scenario or record type for {scenario!r}")
            key = f'{scenario}#{row.get("run_index", 0)}'
            _add(groups[mode][arm], key, row, "passed")
    if not groups:
        raise ValueError(f"{directory}: no internal target records")
    return [
        _panel("internal", split, mode, manifest, arms, planned or None, dependencies=dependencies[mode])
        for mode, arms in groups.items()
    ]


def _openrca_splits(directory: Path, manifest: Record) -> tuple[dict[str, list[str]], str]:
    path = directory / "split_manifest.json"
    frozen = _read(path)
    fingerprint = frozen.pop("sha256", None)
    if not frozen.get("tasks_sha256") or frozen["tasks_sha256"] != manifest.get("tasks_sha256"):
        raise ValueError(f"{path}: OpenRCA split manifest mismatch (tasks_sha256)")
    if canonical_digest(frozen) != fingerprint:
        raise ValueError(f"{path}: OpenRCA split manifest mismatch (sha256)")
    return frozen["splits"], fingerprint


def _matrix_group(
    path: Path, manifest: Record, arm: str, split: str, keys: set[str], fingerprint: str | None,
) -> TaskGroup:
    group = {}
    key_field, outcome = ("task_id", "top1") if fingerprint is not None else ("instance_id", "resolved")
    for row in _lines(path):
        _validate(row, manifest, arm, split)
        key = row.get(key_field)
        if key not in keys or (fingerprint is not None and row.get("split_sha256") != fingerprint):
            raise ValueError(f"{path}: task outside frozen partition ({key_field}={key!r})")
        _add(group, key, row, outcome)
    return group


def matrix_panels(directory: Path, kind: str) -> list[Record]:
    """Recompute each frozen partition and its disjoint whole-benchmark union."""
    manifest = _manifest(directory, kind)
    if kind == "openrca":
        splits, fingerprint = _openrca_splits(directory, manifest)
        arms, combined_name = OPENRCA_ARMS, "all_335"
    else:
        splits, fingerprint = manifest["splits"], None
        arms, combined_name = (*GEMMA_ARMS, *GEMMA_OPTIONAL_ARMS), "all_129"
    task_ids = list(chain.from_iterable(splits.values()))
    if len(task_ids) != len(set(task_ids)):
        raise ValueError(f"{directory}: duplicate or overlapping split IDs")

    panels = []
    combined = defaultdict(dict)
    for split, keys in splits.items():
        by_arm = {}
        relative = f"{split}.jsonl" if kind == "openrca" else f"{split}/task_results.jsonl"
        allowed = set(keys)
        for arm in arms:
            path = directory / arm / relative
            if path.exists():
                by_arm[arm] = _matrix_group(path, manifest, arm, split, allowed, fingerprint)
                combined[arm].update(by_arm[arm])
        if by_arm:
            panels.append(_panel(kind, split, manifest["mode"], manifest, by_arm, len(keys)))
    if not combined:
        raise ValueError(f"{directory}: no matrix task records")
    if kind != "gemma4" or len(splits) > 1:
        panels.append(_panel(kind, combined_name, manifest["mode"], manifest, combined, len(task_ids)))
    return panels


def swe_panels(directory: Path) -> list[Record]:
    """Keep Docker and Singularity verdicts separate, even for the same predictions."""
    manifest = _manifest(directory, "swebench")
    runtimes = sorted({path.stem.removeprefix("grading-") for path in directory.glob("*/grading-*.json")})
    unknown = set(runtimes) - {"singularity", "docker"}
    if unknown:
        raise ValueError(f"unknown SWE-bench grading runtime {sorted(unknown)}")
    return [_swe_panel(directory, manifest, runtime) for runtime in runtimes or [None]]


def _swe_grades(
    predictions: Path, manifest: Record, arm: str, runtime: str | None,
) -> dict[str, bool | None]:
    path = predictions.with_name(f"grading-{runtime}.json")
    if not path.exists():
        return {}
    grade = _read(path)
    _validate(grade, manifest, arm)
    if grade.get("runtime") != runtime or grade.get("predictions_sha256") != sha256_file(predictions):
        raise ValueError(f"{path}: stale SWE-bench grading results")
    grades = {}
    for label, outcome in (
        ("resolved_ids", True), ("unresolved_ids", False), ("empty_patch_ids", False), ("error_ids", None),
    ):
        for key in grade.get(label, []):
            if key in grades:
                raise ValueError(f"{path}: overlapping SWE-bench grades for {key}")
            grades[key] = outcome
    return grades


def _swe_prediction(folder: Path, manifest: Record, arm: str, row: Record) -> Record:
    """Recover usage from a matching checkpoint. Only the external grade decides resolution."""
    key = row.get("instance_id")
    if key not in manifest["instance_ids"] or not isinstance(row.get("model_patch"), str):
        raise ValueError(f"{folder}: unexpected prediction for {key!r}")
    if any(name in row for name in ("manifest_id", "grade_version", "grader_version", "mode")):
        _validate(row, manifest, arm)
    checkpoint = folder / "tasks" / f"{key}.json"
    if not checkpoint.exists():
        return row
    stats = _read(checkpoint)
    _validate(stats, manifest, arm)
    for field in ("instance_id", "model_name_or_path", "model_patch"):
        if field not in row or field not in stats or row[field] != stats[field]:
            raise ValueError(f"{checkpoint}: prediction does not match checkpoint ({field})")
    return stats


def _swe_panel(
    directory: Path, manifest: Record | None = None, runtime: str | None = None, **legacy: Record,
) -> Record:
    if manifest is None:
        manifest = legacy.pop("m", None)  # Former keyword for the manifest.
    if manifest is None or legacy:
        raise TypeError("pass exactly one SWE-bench manifest using manifest= or m=")
    groups = {}
    for arm in SWE_ARMS:
        path = directory / arm / "predictions.jsonl"
        if not path.exists():
            continue
        grades = _swe_grades(path, manifest, arm, runtime)
        group = {}
        for prediction in _lines(path):
            row = _swe_prediction(path.parent, manifest, arm, prediction)
            key = row["instance_id"]
            row["resolved"] = grades.get(key)
            has_patch = bool(row["model_patch"].strip())
            if not has_patch and row["resolved"]:
                raise ValueError(f"{path}: empty patch cannot pass ({key})")
            row["failure_class"] = "UNRESOLVED" if has_patch else "EMPTY_PATCH"
            _add(group, key, row, "resolved")
        missing = grades.keys() - group.keys()
        if missing:
            raise ValueError(f"{path}: grade without prediction for {sorted(missing)}")
        groups[arm] = group
    if not groups:
        raise ValueError(f"{directory}: missing predictions")
    panel = _panel("swebench", manifest["subset"], manifest["mode"], manifest, groups, len(manifest["instance_ids"]))
    panel["runtime"] = runtime
    return panel


def _terminal_gate(path: Path, accepted: bool) -> GateReport:
    from agent.evolution.schemas import GateReport

    reports = [GateReport.model_validate(row) for row in _read(path)]
    if not reports:
        raise ValueError(f"{path}: empty gate audit")
    terminal = reports[-1]
    identities = {(report.suite_sha256, report.runner) for report in reports}
    if terminal.passed != accepted or len(identities) != 1 or any(not report.passed for report in reports[:-1]):
        raise ValueError(f"{path}: inconsistent gate audit")
    return terminal


def _gate_group(mode: str, suite_hash: str) -> Record:
    gates = ("gate1", "gate2", "compose_gate2")
    return {
        "mode": mode,
        "suite_sha256": suite_hash,
        "promoted_versions": 0,
        "rejected": dict.fromkeys(("proposal", *gates), 0),
        "regressions_blocked": dict.fromkeys(gates, 0),
        "reasons": Counter(),
    }


def registry_stats(root: Path) -> Record:
    """Count terminal gate decisions once per suite, mode and proposal set."""
    from agent.evolution.registry import SkillRegistry

    registry = SkillRegistry(root)
    current = registry.current()
    groups = {}
    rejected = set()
    for path in sorted([*root.glob("v-*/gate_report.json"), *root.glob("rejected/*/gate_report.json")]):
        accepted = path.parent.parent == root
        if accepted and not registry.load(path.parent.name).parent_version:
            continue  # The initial snapshot is not a promotion.
        terminal = _terminal_gate(path, accepted)
        mode = "replay" if terminal.runner == "sdk_snapshot" else terminal.runner
        if mode not in MODES:
            raise ValueError(f"{path}: unknown gate runner {terminal.runner!r}")
        identity = (mode, terminal.suite_sha256)
        if identity not in groups:
            groups[identity] = _gate_group(*identity)
        stats = groups[identity]
        if accepted:
            stats["promoted_versions"] += 1
            continue

        # A preempted search can revisit an already archived rejection.
        key = (identity, terminal.gate, tuple(sorted(terminal.proposal_ids)))
        if key in rejected:
            continue
        rejected.add(key)
        stats["rejected"][terminal.gate] += 1
        stats["reasons"][terminal.reason] += 1
        if terminal.regressions or terminal.reason in ("validation_regression", "false_auto_action_rate_increased"):
            stats["regressions_blocked"][terminal.gate] += 1
    return {"current": current.version_id, "groups": list(groups.values())}


def build_report(
    *, internal: Sequence[Path | str] = (), openrca: Path | str | None = None,
    gemma4: Path | str | None = None, swebench: Path | str | list[Path | str] | None = None,
    registry: Path | str | None = None,
) -> Record:
    panels = []
    for path in internal:
        panels.extend(internal_panels(Path(path)))
    for kind, path in (("openrca", openrca), ("gemma4", gemma4)):
        if path:
            panels.extend(matrix_panels(Path(path), kind))
    if swebench:
        for path in swebench if isinstance(swebench, list) else [swebench]:
            panels.extend(swe_panels(Path(path)))

    seen = set()
    for panel in panels:
        key = (panel["benchmark"], panel["split"], panel["mode"], panel.get("runtime"))
        if key in seen:
            raise ValueError(f"duplicate panel or different manifest_id for the same comparison {key}")
        seen.add(key)
    evolution = registry_stats(Path(registry)) if registry else None
    notes = evidence(panels)
    if evolution:
        for group in evolution["groups"]:
            blocked = sum(group["regressions_blocked"].values())
            notes.append(f'离线双门禁（{group["mode"]}）晋升 {group["promoted_versions"]} 个版本，'
                         f'拦截 {blocked} 个出现退化的候选或组合。')
    return {"panels": panels, "evolution": evolution, "resume_evidence": notes}


def _live_evidence(panel: Record, size: int, arms: tuple[str, ...]) -> str:
    """Release numbers only when every required arm and pair is fully graded."""
    if panel["planned"] != size:
        return PENDING
    if any(panel["arms"].get(arm, {}).get("known") != size for arm in arms):
        return PENDING
    pairs = panel["pairs"]
    if arms == GEMMA_ARMS:
        pairs = [p for p in pairs if p.get("left") not in GEMMA_OPTIONAL_ARMS
                 and p.get("right") not in GEMMA_OPTIONAL_ARMS]
    if any(pair["paired_known"] != size for pair in pairs):
        return PENDING
    return "，".join(f'{arm} {panel["arms"][arm]["passed"]}/{size}' for arm in arms)


def evidence(panels: list[Record]) -> list[str]:
    lines = []
    for panel in panels:
        if panel["benchmark"] != "internal":
            continue
        for name, stats in panel["arms"].items():
            lines.append(
                f'{panel["split"]}（{panel["mode"]}，{name}）已知结果通过 {stats["passed"]}/{stats["known"]}，'
                f'未知 {stats["unknown"]}。'
            )

    for kind, split, size, arms in (
        ("openrca", "test_250", 250, OPENRCA_ARMS),
        ("gemma4", "holdout_99", 99, GEMMA_ARMS),
        ("swebench", "lite", 300, SWE_ARMS),
        ("swebench", "verified", 500, SWE_ARMS),
    ):
        matches = [
            panel for panel in panels
            if (panel["benchmark"], panel["split"], panel["mode"]) == (kind, split, "live_llm")
        ]
        if not matches:
            lines.append(f"{kind} {split}（live_llm）{PENDING}")
        for panel in matches:
            runtime = f'，{panel["runtime"]}' if panel.get("runtime") else ""
            result = _live_evidence(panel, size, arms)
            lines.append(f"{kind} {split}（live_llm{runtime}）{result}")
    return lines


def _fmt(value: float | None) -> str:
    return "未知" if value is None else f"{value:.6g}"


def _metric_rows(arm: str, stats: Record) -> Iterator[str]:
    for name, count in sorted(stats["failure_class_counts"].items()):
        yield f'|{arm}|{name}|{count}|{stats["n"]}|'
    if "nonempty_patches" in stats:
        yield f'|{arm}|非空补丁|{stats["nonempty_patches"]}|{stats["n"]}|'
    for name, metric in stats["metrics"].items():
        yield f'|{arm}|{name} 均值|{_fmt(metric["mean"])}|{metric["n"]}|'
    scores = stats.get("scores", stats.get("effectiveness", {}))
    denominators = stats.get("denominators", scores.get("denominators", {}))
    for name, count in denominators.items():
        if name in scores:
            yield f'|{arm}|{name}|{_fmt(scores[name])}|{count}|'


def _pair_lines(pair: Record) -> list[str]:
    return [
        "", f'### {pair["left"]} → {pair["right"]}', "",
        f'有效配对 {pair["paired_known"]}/{pair["matched"]}。'
        f'失败转通过 {len(pair["gains"])} 题，通过转失败 {len(pair["losses"])} 题。',
        "", "新增通过题 " + ("、".join(pair["gains"]) or "无"),
        "", "退化题 " + ("、".join(pair["losses"]) or "无"),
        "", "|原分类|新分类|数量|", "|---|---|---:|",
        *(f'|{item["from"]}|{item["to"]}|{item["n"]}|' for item in pair["transitions"]),
    ]


def _panel_lines(panel: Record) -> list[str]:
    title = f'{panel["benchmark"]} · {panel["split"]} · {panel["mode"]}'
    if panel.get("runtime"):
        title += f' · {panel["runtime"]}'
    lines = [
        "", f"## {title}", "",
        f'每组计划 {panel["planned"] or "未知"} 题，终点为 `{panel["outcome"]}`。'
        f'模型 `{panel["model"]}`，评分器 `{panel["grade_version"]}`，清单 `{panel["manifest_id"]}`。', "",
        "|组|实收|通过/已判|通过率|未知|耗时 n|P50|P95|已知费用|费用未知次数|每次成功成本|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, stats in panel["arms"].items():
        rate = f'{stats["rate"]:.2%}' if stats["known"] else "未知"
        fraction = f'{stats["passed"]}/{stats["known"]}' if stats["known"] else "未判分"
        lines.append(
            f'|{arm}|{stats["n"]}|{fraction}|{rate}|{stats["unknown"]}|{stats["latency_n"]}|'
            f'{_fmt(stats["p50_s"])}|{_fmt(stats["p95_s"])}|{_fmt(stats["known_cost_usd"])}|'
            f'{stats["unknown_cost_runs"]}|{_fmt(stats["usd_per_success"])}|'
        )
    lines.extend(["", "|组|指标|值|分母|", "|---|---|---:|---:|"])
    for arm, stats in panel["arms"].items():
        lines.extend(_metric_rows(arm, stats))
    for pair in panel["pairs"]:
        lines.extend(_pair_lines(pair))
    return lines


def _evolution_lines(evolution: Record) -> list[str]:
    lines = [
        "", "## 离线进化", "",
        f'当前版本 `{evolution["current"]}`。初始快照不计晋升。'
        "组合复验按组合计一次，无增益或证据不足不等于已证实的退化。",
    ]
    if not evolution["groups"]:
        lines.append("\n尚无晋升或拒绝记录。")
    for group in evolution["groups"]:
        lines.extend([
            "", f'### {group["mode"]} · {group["suite_sha256"]}', "",
            f'晋升 {group["promoted_versions"]} 个版本，提案预检拒绝 {group["rejected"]["proposal"]} 次。',
            "", "|阶段|全部拒绝|其中拦截退化|", "|---|---:|---:|",
        ])
        for gate, label in (("gate1", "Gate 1"), ("gate2", "Gate 2"), ("compose_gate2", "Compose")):
            lines.append(f'|{label}|{group["rejected"][gate]}|{group["regressions_blocked"][gate]}|')
    return lines


def _resume_lines(report: Record) -> list[str]:
    return ["- " + line for line in report["resume_evidence"]]


def markdown(report: Record) -> str:
    lines = [
        "# OpsGuard 配对消融报告", "",
        "通过率分母为有明确判定的目标题。未知不计通过，未完成题数可由计划数与实收数相减。"
        "配对按题号及重复序号取交集，只统计双方均有判定的题。P50 为中位数，P95 为最近秩，单位秒。",
        "费用单位为美元，含依赖任务。单次成功成本为完整总费用除以通过数。费用或判定不全时留为未知。"
        "OpenRCA 的全量统计含开发和门禁题，Gemma 公开题不代表隐藏榜。",
    ]
    for panel in report["panels"]:
        lines.extend(_panel_lines(panel))
    if report["evolution"]:
        lines.extend(_evolution_lines(report["evolution"]))
    lines.extend(["", "## 简历证据要点", "", *_resume_lines(report)])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--internal", type=Path, action="append", default=[], help="one experiment directory per panel")
    parser.add_argument("--swebench", type=Path, action="append", help="repeat for Lite and Verified")
    for name in ("openrca", "gemma4", "registry"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("runs/report-suite"))
    params = vars(parser.parse_args(argv))
    output = params.pop("output_dir")
    if not any(params.values()):
        parser.error("provide at least one experiment or registry")
    report = build_report(**params)
    rendered = markdown(report)
    atomic_write_json(output / "report.json", report)
    (output / "report.md").write_text(rendered, encoding="utf-8")
    (output / "resume.md").write_text("\n".join(_resume_lines(report)) + "\n", encoding="utf-8")
    print(output / "report.json", output / "report.md", output / "resume.md")


if __name__ == "__main__":
    main()
