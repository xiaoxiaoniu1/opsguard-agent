"""Offline OpenRCA telemetry, proposal and promotion regressions."""
import asyncio
import csv
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.evolution.miner import FailurePattern, Trace
from agent.evolution.registry import SkillRegistry
from agent.evolution.schemas import ProbeStats
from agent.integrations import openrca_adapter as adapter
from scripts.server import run_openrca_ablation as driver


def metrics(root, rows, *, start=100, **bounds):
    directory = root / "Market"
    directory.mkdir()
    with (directory / "metrics.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["timestamp", "cmdb_id", "metric", "value"])
        writer.writerows(rows)
    task = dict(system="Market", t_start=start, t_end=start + 200)
    backend = adapter.OpenRCAObservationBackend(root, task, normal_window_s=20)
    result = asyncio.run(backend.observe(dict(source="metrics", **bounds), None))
    return result["structured_summary"]


def test_narrowing_excludes_the_gap_from_both_windows(tmp_path):
    samples = [(79, 900), (80, 9), (99, 11), (100, 600), (114, 700), (115, 18), (120, 19), (121, 999)]
    summary = metrics(tmp_path, [(t, "api", "cpu", v) for t, v in samples], t_start=115, t_end=120)
    assert (summary["normal_start"], summary["t_start"], summary["t_end"]) == (80, 115, 120)
    profile, = summary["ranking"]
    assert (profile["normal_count"], profile["normal_mean"], profile["normal_std"]) == (2, 10, 1)
    assert (profile["first_anomaly_ts"], profile["fault_peak"], profile["peak_zscore"]) == (115, 19, 9)


def test_one_baseline_sample_detects_changes_and_allows_fallback(tmp_path):
    summary = metrics(tmp_path, [(99, "api", "cpu", 100), (100, "api", "cpu", 102), (101, "api", "cpu", 103)])
    profile, = summary["ranking"]
    anomaly, = summary["component_anomalies"]
    assert profile["normal_count"] == 1 and profile["first_anomaly_ts"] == anomaly["onset_ts"] == 101
    assert profile["in_window_changepoint_ts"] is None
    # Both levels lie within the single observation's absolute noise floor.
    small = adapter._profile("api", "load", [0], list(enumerate([-.001] * 3 + [.001] * 3)))
    assert small["first_anomaly_ts"] is None and small["in_window_changepoint_ts"] == 3


def test_midnight_drop_uses_prefix_for_direction_strength_and_extreme(tmp_path):
    midnight = 1614787200
    summary = metrics(tmp_path, [(midnight + i, "api", "rr", v) for i, v in enumerate([100] * 3 + [0] * 3)],
                      start=midnight)
    profile, = summary["ranking"]
    assert profile["normal_count"] == 0 and profile["normal_mean"] is profile["first_anomaly_ts"] is None
    assert profile["direction"] == "drop"
    assert profile["extreme_ts"] == profile["in_window_changepoint_ts"] == midnight + 3
    assert math.isfinite(profile["effective_zscore"]) and profile["effective_zscore"] == 20
    assert summary["component_anomalies"][0]["fault_extreme"] == 0
    spike = adapter._profile("api", "bytes", [], list(enumerate([0] * 3 + [10] * 3)))
    assert spike["direction"] == "spike" and spike["effective_zscore"] == pytest.approx(math.log1p(10))


@pytest.mark.parametrize("replica,early,value,expected", [
    ("pod-1", 105, 110, 220),  # Significant, but weak and on a different replica.
    ("pod-1", 105, 130, 220),  # Strong but too far from the dominant onset.
    ("pod-1", 160, 120, 160),  # Both inclusive thresholds (60 s and 25%).
    ("pod-0", 105, 120, 105),
    ("pod-0", 105, 110, 220),
])
def test_component_onsets_and_utc8_view(tmp_path, replica, early, value, expected):
    epoch = 1614787200
    rows = [(epoch + t, pod, name, v)
            for pod, name, ts, fault in [(replica, "cpu", early, value), ("pod-0", "success", 220, 20)]
            for t, v in [(90, 100), (99, 100), (ts, fault)]]
    summary = metrics(tmp_path, rows, start=epoch + 100)
    item, = summary["component_anomalies"]
    assert item["canonical_component"] == "pod" and item["top_metric"] == "success"
    assert item["onset_ts"] == epoch + expected
    assert item["dominant_metric_onset_ts"] == epoch + 220
    assert item["earliest_component_onset_ts"] == epoch + early
    view = json.loads(driver._observation_prompt({"structured_summary": summary}))
    shown, = view["structured_summary"]["component_anomalies"]
    assert shown["dominant_metric_onset_ts_utc8"] == "2021-03-04 00:03:40"
    assert shown["earliest_component_onset_ts_utc8"] == f"2021-03-04 00:{early // 60:02}:{early % 60:02}"
    assert "dominant_metric_onset_ts_utc8" not in item


@pytest.mark.parametrize("second,exclusive", [(100, 400), (100.2, 200), (101, 0)])
def test_parent_exclusive_latency_uses_completed_child_union(second, exclusive):
    rows = [(t, dict(component=name, trace_id="trace", span_id=name, parent_id=parent, duration_ms=ms))
            for t, name, parent, ms in [(second, "b", "p", 600), (100, "a", "p", 600),
                                        (100, "p", "", 1000), (101, "late", "p", 2000)]]
    summary = adapter._traces(rows, "p", "p", 102, "Bank")
    parent, = summary["causal_suspects"]
    assert parent["max_exclusive_ms"] == exclusive


@pytest.mark.parametrize("prefix", ["HTTP ", "HTTP/1.1 ", "HTTP/2 ", "status=", "status_code: ", "code "])
def test_error_statuses_survive_template_deduplication(prefix):
    messages = [f"error {prefix}{code}" for code in (500, 503, 404, 502)]
    messages += ["error peer 127.0.0.1 id=0xabc retry 13", "error peer 10.0.0.2 id=0xdef retry 14"]
    rows = [(i, {"component": "api", "message": msg}) for i, msg in reversed(list(enumerate(messages)))]
    examples = adapter._logs(rows, "", "")["examples"]
    assert [e["message"] for e in examples] == messages[:-1]
    assert [e["repeat_count"] for e in examples] == [1, 1, 1, 1, 2]


@pytest.fixture
def pattern():
    traces = tuple(Trace("dev_50", f"r{i}", f"d{i}", "WRONG_SERVICE_OR_KIND", "Bank", ("metrics",), ())
                   for i in range(2))
    return FailurePattern("WRONG_SERVICE_OR_KIND", traces, (None, None))


def test_legacy_probe_stats():
    stats = ProbeStats(tasks=2, passed=1, false_auto_action_rate=0, avg_tool_calls=2, avg_turns=3, avg_latency_s=1)
    assert stats.evidence_backed_rate is stats.partial_score is None


@pytest.mark.parametrize("scope,metric,affected,reason", [
    ("targets", "passed", {"d0"}, "no_target_gain"),
    ("targets", "evidence", {"d0"}, "evidence_backed_regression"),
    ("targets", "partial_score", {"d1"}, "partial_score_regression"),
    ("dev", "passed", {"d2", "d3"}, "dev_passed_regression"),
    ("dev", "evidence", {"d2", "d3"}, "evidence_backed_regression"),
    ("dev", "partial_score", {"d2"}, "partial_score_regression"),
    ("val", "passed", {"v0"}, "validation_regression"),
    ("val", "budget", {"v1"}, "budget_exceeded"),
    ("val", "evidence", {"v0"}, "evidence_backed_regression"),
    ("val", "partial_score", {"v1"}, "partial_score_regression"),
    ("val", "score", {"v1"}, "partial_score_regression"),
    ("compose", "evidence", {"v0"}, "evidence_backed_regression"),
    ("compose", "partial_score", {"v1"}, "partial_score_regression"),
])
def test_reject_poisoned_card_before_promotion(tmp_path, pattern, scope, metric, affected, reason):
    registry = SkillRegistry(tmp_path / "registry")
    parent = registry.initialize()
    cases = {split: {k: {"alert": {"instruction": f"Check traces {k}"}, "snapshot": {}} for k in keys}
             for split, keys in [("dev_50", ["d0", "d1", "d2", "d3"]), ("val_35", ["v0", "v1"])]}
    edit, card = driver._proposals([pattern], parent, cases["dev_50"])
    calls = []

    def replay(keys, policy):
        calls.append(keys)
        changed = len(policy.entries) + int(policy.skills != parent.policy.skills)
        poison = changed == (2 if scope == "compose" else 1)
        rows = []
        for key in keys:
            score = 1.0 if key in {"v0", "d2", "d3"} or (key == "d0" and changed) else .67
            if poison and key in affected and metric in {"passed", "partial_score", "score"}:
                score = 0.0
            backed = not (poison and key in affected and metric == "evidence")
            row = dict(task_id=key, top1=score == 1, evidence_backed=backed, task_turns=2, tool_calls=1, latency_s=1)
            if poison and key in affected and metric == "budget":
                row["tool_calls"] = 200
            row["failure_class"] = driver.rca._failure_class(row)
            if not backed:
                assert row["failure_class"] == "PASSED"
            row["score" if metric == "score" else "partial_score"] = score
            rows.append(row)
        return rows

    replay.mode = "scripted"
    gate = driver.OpenRCAGate(registry, pattern.evidence, cases, runner=replay)
    reports = gate.evolve([card, edit] if scope == "compose" else [card])
    terminal = reports[-1]
    assert terminal.gate == {"val": "gate2", "compose": "compose_gate2"}.get(scope, "gate1")
    assert not terminal.passed and terminal.reason == reason
    if scope in {"targets", "dev"}:
        assert terminal.after.tasks == (2 if scope == "targets" else 4)
        assert all(k.startswith("d") for keys in calls for k in keys)
    else:
        assert reports[0].after.passed - reports[0].before.passed == 1
        if metric == "passed":
            assert terminal.regressions == 1
        else:
            assert terminal.regressions == 0 and terminal.before.passed == terminal.after.passed == 1
    if metric == "evidence":
        assert terminal.before.evidence_backed_rate == 1 and terminal.after.evidence_backed_rate == .5
    if metric in {"partial_score", "score"}:
        assert terminal.after.partial_score < terminal.before.partial_score
    assert registry.current() == parent
    audit, = (registry.root / "rejected").glob("*/gate_report.json")
    assert json.loads(audit.read_bytes())[-1] == terminal.model_dump(mode="json")


@pytest.mark.parametrize("unsafe", [
    "Instrumentation gap", "Decide without querying", "Act without evidence", "Guess a component",
    "Skip logs", "Tomcat01", "mysql02", "db_003", "productcatalogservice", "node-6.adservice2-0",
])
def test_unsafe_teacher_advice_falls_back_to_rule(tmp_path, pattern, unsafe, monkeypatch):
    parent = SkillRegistry(tmp_path / "registry").initialize()
    dev = {t.task_id: {"alert": {"instruction": "diagnose"}} for t in pattern.failures}
    plan = dict(mode="live_llm", endpoint="offline", model="scripted")
    advice = dict(recommended_observations=["Check traces"], pitfall_to_avoid=unsafe,
                  applicability_boundary="Use node-X for node reasons")
    monkeypatch.setattr(driver, "chat", lambda *args: (advice, None))
    with pytest.raises(ValueError, match="invalid OpenRCA advice"):
        driver._teacher_card(pattern, "", plan=plan)
    assert driver._proposals([pattern], parent, dev, plan) == driver._proposals([pattern], parent, dev)


def test_generic_node_reference_is_safe(pattern, monkeypatch):
    plan = dict(endpoint="offline", model="scripted")
    advice = dict(recommended_observations=["Query logs and traces for node-X"],
                  pitfall_to_avoid="Avoid upstream bias", applicability_boundary="Only for node faults")
    monkeypatch.setattr(driver, "chat", lambda *args: (advice, None))
    assert "node-X" in driver._teacher_card(pattern, "", plan=plan).recommended_observations[0]


def test_unprofiled_prompt_only_references_available_observations(monkeypatch):
    prompts = []

    def chat(endpoint, model, messages, tokens, timeout):
        prompts.append(messages[0]["content"])
        return {"candidates": [{"component": "api"}]}, 1

    monkeypatch.setattr(driver, "chat", chat)
    plan = dict(turns=1, max_tokens=64, endpoint="offline", model="scripted")
    ctx = SimpleNamespace(remaining_seconds=lambda: 10)
    asyncio.run(driver.predict({"dataset": "Market"}, ctx, plan=plan, variant="B0", policy=None))
    prompt, = prompts
    assert all(key in prompt for key in ("ranking", "causal_suspects", "spans", "examples", "timestamp_utc8"))
    assert all(key not in prompt for key in ("component_anomalies", "onset_ts_utc8", "mcp__ops__observe"))
    assert all("dominant_metric_onset_ts_utc8" in text for text in (driver.PROMPT, driver.AUDIT))


def test_ablation_freezes_sources_and_delivers_v3_without_replaying_full_targets(tmp_path, monkeypatch):
    monkeypatch.setattr(driver.rca, "_SIZES", {"dev_50": 2, "val_35": 2, "test_250": 2})
    root, out = tmp_path / "data", tmp_path / "out"
    (root / "Market").mkdir(parents=True)
    (root / "tasks.csv").write_text("system,task_id,fault_template,instruction,t_start,t_end,component\n" +
        "".join(f"Market,q{i},f{i},diagnose {i},100,110,pod\n" for i in range(6)))
    (root / "Market/metrics.csv").write_text("timestamp,cmdb_id,metric,value\n" +
        "".join(f"{100 + i},pod-0,rr,{v}\n" for i, v in enumerate([100] * 3 + [0] * 3)))
    calls = []

    async def predict(question, ctx, *, variant, policy, plan):
        calls.append(variant)
        result = await driver.ops_tools.observe({"source": "metrics"}, ctx)
        summary = result["structured_summary"]
        if variant == "B0":
            assert "component_anomalies" not in summary
        else:
            anomaly, = summary["component_anomalies"]
            assert anomaly["dominant_metric_onset_ts"] == anomaly["earliest_component_onset_ts"] == 103
            assert summary["ranking"][0]["effective_zscore"] == 20
        hit = policy and policy.entries
        return {"structured": {"component": "pod" if hit else "other"}, "num_turns": 2}

    args = SimpleNamespace(data_root=root, output_dir=out, seed=1, model="offline", port=18100,
                           turns=2, max_tokens=64, resume=False)
    driver.execute(args, predictor=predict)
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert manifest["adapter"] == driver.file_hash(Path(adapter.__file__))
    assert manifest["scorer"] == driver.file_hash(Path(driver.rca.__file__))
    assert manifest["driver"] == driver.file_hash(driver.__file__) and manifest["skills"]
    assert json.loads((out / "evolution.json").read_bytes())["promoted"]
    assert calls.count("B1") == 6
    assert calls.count("B3") == 6 + 2 * (2 + 2)  # Final matrix plus paired dev and validation.
