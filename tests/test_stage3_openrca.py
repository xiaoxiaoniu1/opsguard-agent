"""Offline OpenRCA checks. All faults and predictions here are synthetic."""
import asyncio
import csv
from hashlib import sha256
import json
from unittest.mock import patch

import pytest

from agent.core.run_context import RunContext
from agent.integrations import ops_tools
from agent.integrations.openrca_adapter import OpenRCAObservationBackend, load_tasks
from eval import aggregate, multi_run, openrca_runner, report_suite
from eval.openrca_runner import _predict, make_splits, run_tasks, score_task, summarize


def test_evaluation_api_keeps_existing_aliases():
    assert aggregate._aggregate is aggregate.aggregate_records
    assert aggregate._finite_nonnegative is aggregate.is_finite_nonnegative
    assert multi_run._digest is multi_run.manifest_digest
    assert multi_run._run_once is multi_run.run_once
    assert openrca_runner._VERSION == openrca_runner.OPENRCA_GRADER_VERSION
    assert openrca_runner._digest is openrca_runner.canonical_digest
    assert openrca_runner._id is openrca_runner.extract_task_id
    assert openrca_runner.extract_task_id({"id": 0}) == "0"


def test_frozen_json_encodings_and_atomic_replacement(tmp_path):
    value = {"中文": "银行", "a": 1.5, "b": [True, None]}
    # Separators and Unicode escaping both affect previously frozen IDs.
    compact = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    server = json.dumps(value, sort_keys=True).encode()
    internal = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    assert openrca_runner.canonical_digest(value) == sha256(compact).hexdigest()
    assert report_suite.digest(value) == sha256(server).hexdigest()
    assert multi_run.manifest_digest(value) == sha256(internal).hexdigest()
    with pytest.raises(ValueError):
        aggregate.canonical_digest({"score": float("nan")})

    path = tmp_path / "report" / "report.json"
    aggregate.atomic_write_json(path, value)
    expected = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    assert aggregate.sha256_file(path) == sha256(expected).hexdigest()
    with pytest.raises(ValueError):
        aggregate.atomic_write_json(path, {"score": float("inf")})
    assert path.read_bytes() == expected
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("checksum", [report_suite.digest, openrca_runner.canonical_digest])
def test_openrca_report_checks_both_manifest_formats(tmp_path, checksum):
    manifest = {
        "benchmark": "openrca", "driver": "离线", "mode": "scripted",
        "grade_version": openrca_runner.OPENRCA_GRADER_VERSION, "tasks_sha256": "tasks",
    }
    manifest["manifest_id"] = checksum(manifest)
    path = tmp_path / "manifest.json"
    aggregate.atomic_write_json(path, manifest)
    assert report_suite._manifest(tmp_path, "openrca") == manifest
    aggregate.atomic_write_json(path, dict(manifest, mode="live_llm"))
    with pytest.raises(ValueError, match="manifest_id checksum mismatch"):
        report_suite._manifest(tmp_path, "openrca")


def table(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows(rows)


@pytest.fixture
def cascade(tmp_path):
    root = tmp_path / "dataset"
    directory = root / "Bank"
    table(directory / "tasks.csv", ["task_id", "fault_template", "t_start", "t_end", "component", "metric"],
          ["case1", "connection limit", 100, 130, "db-service", "pool"],
          ["case2", "replica limit", 100, 130, "db-service", "pool"])
    table(directory / "metrics.csv", ["timestamp", "cmdb_id", "kpi_name", "value"],
          *[(t, service, name, value)
            for service, name, values in [
                ("order-service", "latency", [10, 9, 11, 10, 10, 900, 700, 90000]),
                ("db-service", "pool", [10, 9, 11, 13, 14, 16, 15, 99999])]
            for t, value in reversed(list(zip([79, 80, 90, 100, 101, 104, 130, 131], values)))],
          ["", "db-service", "pool", 99999], [120, "db-service", "pool", "NaN"])
    table(directory / "log" / "log_service.csv", ["timestamp", "cmdb_id", "log_name", "value"],
          [99, "db-service", "app", "before"], [101, "db-service", "app", "pool exhausted"],
          [130, "order-service", "app", "timeout"], [131, "db-service", "app", "future"],
          ["bad", "db-service", "app", "future"])
    table(directory / "trace" / "trace_span.csv",
          ["timestamp", "cmdb_id", "trace_id", "span_id", "parent_id", "duration", "status_code"],
          [102, "db-service", "a", "s", "p", 900, 500],
          [100, "order-service", "a", "p", "", 4000, 200],
          [131, "future", "a", "p", "", 99999, 500],
          [129, "future", "b", "s", "p", 3000, 500])
    table(root / "Telecom" / "metrics.csv", ["timestamp", "service", "metric", "value"],
          [101, "future", "pool", 90000])
    return root


def context(root, **kwargs):
    backend = OpenRCAObservationBackend(root, load_tasks(root)[0], **kwargs)
    return RunContext.create(root.parent / "runs", evaluation=True, observation_backend=backend)


def observe(ctx, source, target="", query="", **kwargs):
    return asyncio.run(ops_tools.observe(dict(source=source, target=target, query=query, **kwargs), ctx))


def test_profile_ranks_earliest_and_preserves_stage1_evidence(cascade):
    ctx = context(cascade, normal_window_s=20)
    with patch.object(ops_tools, "run_command") as live:
        result = observe(ctx, "metrics")
        live.assert_not_called()
    assert result["status"] == "success"
    assert ctx.observations[0]["result"] == result
    saved = json.loads((ctx.artifacts_dir / result["artifact_ref"]).read_text())
    assert result["structured_summary"] == saved["structured_summary"]
    db, order = result["structured_summary"]["ranking"]
    assert db["component"] == "db-service" and db["metric"] == "pool"
    assert (db["normal_count"], db["normal_mean"], db["normal_std"], db["normal_p95"]) == (2, 10, 1, 11)
    assert db["fault_peak"] == 16 and db["peak_zscore"] == 6
    assert db["first_anomaly_ts"] == 101 < order["first_anomaly_ts"] == 104
    assert order["peak_zscore"] == 890
    result = observe(ctx, "metrics", "db-service", '{"metric":"pool","t_end":101}')
    assert [x["fault_peak"] for x in result["structured_summary"]["ranking"]] == [14]
    assert observe(ctx, "metrics", "*", "nonexistent")["status"] == "unavailable"


def test_only_in_window_logs_and_completed_spans(cascade):
    ctx = context(cascade)
    logs = observe(ctx, "logs")["structured_summary"]["examples"]
    assert {x["message"] for x in logs} == {"pool exhausted", "timeout"}
    assert observe(ctx, "logs", "db-service", "timeout")["status"] == "unavailable"
    spans = observe(ctx, "traces", "db-service")["structured_summary"]["spans"]
    assert len(spans) == 1 and spans[0]["error"]
    assert (spans[0]["upstream"], spans[0]["downstream"]) == ("order-service", "db-service")
    assert "future" not in json.dumps(ctx.observations)
    assert observe(ctx, "deploys")["status"] == "denied"


def test_trace_parent_must_finish_in_same_trace_before_query_cutoff(cascade):
    table(cascade / "Bank/trace/trace_span.csv",
          ["timestamp", "cmdb_id", "trace_id", "span_id", "parent_id", "duration_ms", "endTime"],
          [105, "db", "one", "child", "parent", 5000, 110],
          [100, "late", "one", "parent", "", 1, 111],
          [100, "unrelated", "two", "parent", "", 1, 101])
    response = observe(context(cascade), "traces", "db", '{"end":110}')
    span, = response["structured_summary"]["spans"]
    assert span["downstream"] == "db" and span["upstream"] is None


def test_baseline_disabled_does_not_rank_using_pre_window_samples(cascade):
    table(cascade / "Bank/metrics.csv", ["timestamp", "service", "metric", "value"],
          [90, "z", "cpu", 1], [95, "z", "cpu", 1], [100, "z", "cpu", 50],
          [101, "a", "cpu", 3], [131, "a", "cpu", 999])
    result = observe(context(cascade, profiles=False), "metrics")["structured_summary"]
    assert "normal_start" not in result
    assert result["ranking"] == [
        {"component": "a", "metric": "cpu", "fault_peak": 3},
        {"component": "z", "metric": "cpu", "fault_peak": 50},
    ]


@pytest.mark.parametrize("source", ["metrics", "logs", "traces"])
def test_invalid_or_future_window_fails_before_io(cascade, source):
    ctx = context(cascade)
    with patch("agent.integrations.openrca_adapter._rows", side_effect=AssertionError):
        for args in [{"t_end": 131}, {"query": '{"start":101,"end":131}'},
                     {"query": '{"t_end":"NaN"}'}, {"query": '{"t_start":103,"t_end":102}'},
                     {"query": '{"end":131}', "t_end": 110}, {"t_start": 99}]:
            assert observe(ctx, source, **args)["status"] == "denied"


def test_constant_missing_and_decreasing_baselines(cascade):
    table(cascade / "Bank" / "metrics.csv", ["timestamp", "service", "metric", "value"],
          [90, "api", "success_rate", 100], [95, "api", "success_rate", 100],
          [100, "api", "success_rate", 60], [101, "api", "latency", 55])
    rate, latency = observe(context(cascade), "metrics")["structured_summary"]["ranking"]
    assert rate["normal_std"] == 0 and rate["peak_zscore"] is None and rate["first_anomaly_ts"] == 100
    assert latency["normal_mean"] is latency["first_anomaly_ts"] is latency["peak_zscore"] is None


def test_parquet_is_lazy_and_uses_the_same_cutoff(cascade):
    path = cascade / "Bank" / "metric_node.parquet"
    ctx = context(cascade)
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        path.touch()
        with pytest.raises(RuntimeError, match="pyarrow"):
            observe(ctx, "metrics")
        assert observe(ctx, "logs")["status"] == "success"
    else:
        pq.write_table(
            pa.table({
                "timestamp": [-2000, -1900, 80, 90, 130, 131, 500, 600],
                "cmdb_id": ["node"] * 8,
                "kpi_name": ["load"] * 8,
                "value": [99, 99, 1, 3, 7, 999, 999, 999],
            }),
            path,
            row_group_size=2,
        )
        profile, = observe(ctx, "metrics", "node")["structured_summary"]["ranking"]
        assert profile["first_anomaly_ts"] == 130 and profile["peak_zscore"] == 5


@pytest.mark.parametrize("system", ["Telecom", "Market/cloudbed-1", "Bank"])
def test_official_layout_mixed_time_units_and_isolation(tmp_path, system):
    directory = tmp_path / system
    instruction = "On March 4, 2021, between 00:00 and 00:30, identify the component."
    table(directory / "query.csv", ["task_index", "instruction", "scoring_points"],
          ["task_3", instruction, "The only predicted root cause component is a"])
    start = 1614787200
    table(directory / "record.csv", ["timestamp", "component", "reason"], [start + 1, "a", "CPU fault"])
    today = directory / "telemetry/2021_03_04"
    yesterday = directory / "telemetry/2021_03_03"
    for folder, ts, value in [(today, start, 25), (yesterday, start - 30, 1), (today, start + 1800.001, 999)]:
        if system == "Telecom":
            header, row = ["serviceName", "startTime", "avg_time"], ["a", round(ts * 1000), value]
        elif system == "Bank":
            header, row = ["timestamp", "tc", "mrt"], [ts, "a", value]
        else:
            header, row = ["timestamp", "cmdb_id", "kpi_name", "value"], [ts, "node-1.a", "cpu", value]
        table(folder / "metric" / f"metric_{value}.csv", header, row)
    if system.startswith("Market"):
        table(tmp_path / "Market/cloudbed-2/telemetry/2021_03_04/metric/metric_node.csv",
              header, [start, "node-1.a", "cpu", 999])
    task, = load_tasks(tmp_path)
    assert (task["t_start"], task["t_end"]) == (start, start + 1800)
    assert task["system"] == system.split("/")[0] and task["dataset"] == system
    profile, = observe(context(tmp_path), "metrics", "a")["structured_summary"]["ranking"]
    assert (profile["normal_mean"], profile["fault_peak"]) == (1, 25)
    assert score_task(task, {"component": "a"})["score"] == 1


def simulated_tasks():
    rows = []
    for system, total in [("Telecom", 51), ("Bank", 136), ("Market", 148)]:
        for i in range(total):
            rows.append({"task_id": f"{system}:{i}", "system": system,
                         "fault_template": f"{system}/fault{i // 3 if i < total - 7 else i}"})
    # Two questions about a single incident also link their respective templates.
    rows[0]["incident"] = rows[3]["incident"] = "same-window"
    return rows


def test_exact_stratification_without_splitting_templates(tmp_path):
    tasks = simulated_tasks()
    path = tmp_path / "split_manifest.json"
    result = make_splits(tasks, manifest_path=path)
    assert {key: len(rows) for key, rows in result.items()} == {"dev_50": 50, "val_35": 35, "test_250": 250}
    assert make_splits(tasks[::-1], seed=20261222) == result
    assert make_splits(tasks, seed=42) != result
    manifest = json.loads(path.read_text())
    checksum = manifest.pop("sha256")
    assert sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == checksum
    assert manifest["splits"] == {k: [row["task_id"] for row in v] for k, v in result.items()}
    assert len({i for ids in manifest["splits"].values() for i in ids}) == 335
    assignments = {}
    for split, rows in result.items():
        for system, n in [("Telecom", 51), ("Bank", 136), ("Market", 148)]:
            actual = sum(t["system"] == system for t in rows)
            assert abs(actual - n * len(rows) / 335) <= 3
        for row in rows:
            assert assignments.setdefault(row["fault_template"], split) == split
    assert assignments["Telecom/fault0"] == assignments["Telecom/fault1"]


def test_split_fails_closed_on_bad_ids_or_impossible_groups():
    rows = simulated_tasks()
    with pytest.raises(ValueError, match="335"):
        make_splits(rows[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        make_splits(rows[:-1] + [rows[0]])
    with pytest.raises(ValueError, match="infeasible"):
        make_splits([dict(row, fault_template="one") for row in rows])


def test_shared_template_ids_do_not_cross_systems_or_splits():
    tasks = [{"id": i, "system": ["Bank", "Telecom", "Market"][i % 3], "template_id": i // 5}
             for i in range(335)]
    assignments = {}
    for name, rows in make_splits(tasks).items():
        assert {row["system"] for row in rows} == {"Bank", "Telecom", "Market"}
        for row in rows:
            assert assignments.setdefault(row["template_id"], name) == name
    assert len(assignments) == 67


def test_official_scoring_best_joint_assignment_and_time_tolerance():
    task = {"scoring_points": "\n".join(
        f"The {i}-th predicted root cause component is {component}\n"
        f"The {i}-th predicted root cause reason is {reason}\n"
        f"The {i}-th root cause occurrence time is within 1 minutes (i.e., <=1min) of 2021-03-04 12:0{i}:00"
        for i, component, reason in [(1, "db", "CPU fault"), (2, "cache", "network loss")])}
    answer = {"1": {"root cause occurrence datetime": "2021-03-04 12:03:00",
                    "root cause component": "cache", "root cause reason": "network loss"},
              "2": {"root cause occurrence datetime": "2021-03-04 12:00:00",
                    "root cause component": "db", "root cause reason": "CPU fault"}}
    assert score_task(task, json.dumps(answer))["score"] == 1
    assert score_task(task, answer["1"])["score"] == 0
    answer["1"]["root cause occurrence datetime"] = "2021-03-04 12:03:01"
    partial = score_task(task, answer)
    assert partial["score"] == 0.83 and partial["component_hit"] and partial["reason_hit"]
    assert not partial["top1"] and not partial["time_hit"]
    answer["2"]["root cause reason"] = "network loss"
    answer["1"]["root cause reason"] = "CPU fault"
    assert score_task(task, answer)["score"] == 0.5


def test_ranked_alternatives_require_joint_answers_and_actual_observations():
    task = {"component": "db", "reason": "CPU fault"}
    candidates = [{"component": "api", "reason": "CPU fault"},
                  {"component": "db", "reason": "cpu fault"}, task]
    obs = {"request": {"source": "metrics", "target": "api"},
           "result": {"status": "success", "structured_summary": {"ranking": [{"component": "api"}]}}}
    result = score_task(task, {"candidates": candidates}, observations=[obs], cost_usd=0.25, latency_s=2)
    assert not result["component_hit"] and result["reason_hit"]
    assert not result["top1"] and result["top3"] and result["score"] == 0.5
    assert result["evidence_backed"]
    assert not score_task(task, dict(task, evidence=["claimed"]), observations=[obs])["evidence_backed"]
    assert not score_task(task, {"candidates": candidates[:2] * 2 + [task]})["top3"]
    unknown = score_task(task, None)
    assert unknown["score"] is unknown["top1"] is unknown["cost_usd"] is None
    missing = score_task({"metric": "CPU fault"}, {"reason": "CPU fault"}, latency_s=4)
    assert missing["component_hit"] is None and missing["top1"] and not missing["evidence_backed"]
    report = summarize([result, missing, unknown])
    assert report["top1_accuracy"] == report["evidence_backed_rate"] == 0.5
    assert report["top3_accuracy"] == 1 and report["avg_latency_s"] == 3
    assert report["denominators"]["component_hit_rate"] == 1
    assert report["total_cost_usd"] is None and report["unknown_costs"] == 2
    assert summarize([result])["total_cost_usd"] == 0.25
    assert score_task(task, "unknown", cost_usd=float("nan")) == unknown
    with pytest.raises(ValueError, match="modes"):
        summarize([dict(result, mode="scripted"), dict(result, mode="model")])


def test_interruption_and_resume_do_not_leak_labels_or_repeat_completed_work(cascade, tmp_path):
    path = tmp_path / "test.jsonl"
    tasks = load_tasks(cascade)
    calls = []

    async def predict(question, ctx):
        assert set(question) == {"dataset", "instruction", "t_start", "t_end"}
        assert ctx.evaluation
        calls.append(ctx.run_id)
        if len(calls) == 2:
            raise InterruptedError
        observed = await ops_tools.observe({"source": "metrics"}, ctx)
        first = observed["structured_summary"]["ranking"][0]
        for _ in range(8):
            await ops_tools.observe({"source": "logs", "target": "order-service"}, ctx)
        assert ctx.observations[0]["result"] == {"status": "success"}
        return {"structured": {"component": first["component"], "metric": first["metric"]},
                "cost_usd": None}

    def run(resume, split="dev_50"):
        return asyncio.run(run_tasks(tasks, cascade, path, split=split, predict=predict, resume=resume))

    with pytest.raises(InterruptedError):
        run(False)
    first = path.read_bytes()
    assert len(first.splitlines()) == 1
    with path.open("ab") as stream:
        stream.write(b'{"task_id":"ca')
    rows = run(True)
    assert rows == run(True) and len(calls) == 3 and path.read_bytes().startswith(first)
    assert [r["task_id"] for r in rows] == ["case1", "case2"]
    assert all(r["mode"] == "scripted" and r["top1"] and r["evidence_backed"] for r in rows)
    assert all(r["cost_usd"] is None and r["latency_s"] >= 0 for r in rows)
    assert rows == [json.loads(line) for line in path.read_text().splitlines()]
    with pytest.raises(ValueError, match="mismatch"):
        run(True, split="test_250")
    with pytest.raises(FileExistsError):
        run(False)


def test_sdk_path_is_read_only_and_only_receives_public_fields(cascade, tmp_path):
    task = dict(load_tasks(cascade)[0], instruction="Identify the cause.")

    async def fake_sdk(prompt, *, ctx, options, **kwargs):
        assert json.loads(prompt) == {"dataset": "Bank", "instruction": task["instruction"],
                                     "t_start": 100, "t_end": 130}
        assert options.allowed_tools == [ops_tools.OBSERVE_TOOL] and ctx.evaluation
        before = options.hooks["PreToolUse"][0].hooks[0]
        denied = await before({"tool_name": ops_tools.REMEDIATE_TOOL, "tool_input": {}}, "tool", {})
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
        await ops_tools.observe({"source": "logs", "target": "db-service"}, ctx)
        return {"raw": json.dumps({"candidates": [[{"component": "db-service", "reason": "pool"}]]}),
                "cost_usd": 0.25}

    with patch("agent.core.sdk_runner.run_sdk", side_effect=fake_sdk):
        row, = asyncio.run(run_tasks([task], cascade, tmp_path / "mock.jsonl", split="dev_50", predict=_predict))
    assert row["mode"] == "scripted" and row["cost_usd"] == 0.25
    assert row["top1"] and row["evidence_backed"]


def test_degraded_reply_cannot_earn_credit_or_fabricate_cost(cascade, tmp_path):
    async def degraded(question, ctx):
        return {"structured": {"component": "db-service", "metric": "pool"},
                "degraded": "timeout", "cost_known": False, "cost_usd": 0}

    row, = asyncio.run(run_tasks(load_tasks(cascade)[:1], cascade, tmp_path / "degraded.jsonl",
                                 split="dev_50", predict=degraded))
    assert row["degraded"] == "timeout" and row["score"] is row["top1"] is row["cost_usd"] is None
    summary = summarize([row])
    assert summary["top1_accuracy"] is summary["total_cost_usd"] is None
    assert summary["unknown_results"] == summary["unknown_costs"] == 1
