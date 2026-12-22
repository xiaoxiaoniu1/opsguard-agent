"""Stage 1 offline contracts. No model endpoints or live operations are used."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
from secrets import token_hex
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import pytest
from test_diagnose_retry import diagnosis, terminal

from agent import config, run as pipeline
from agent.agents import prompts
from agent.core import options
from agent.core.hooks import make_hooks
from agent.core.run_context import RunContext, redact
from agent.integrations import ops_tools
from eval.aggregate import _aggregate
from eval.grader import grade
from eval.metrics import extract
from eval.multi_run import execute_experiment

ROOT = config.REPO_ROOT


def test_model_endpoint_precedence_and_flags(tmp_path):
    global_key, global_token, diag_key, fix_token = (token_hex() for _ in range(4))
    settings = {
        "AIOPS_MODEL": "global", "AIOPS_LLM_BASE_URL": "http://global.invalid",
        "AIOPS_LLM_API_KEY": global_key, "AIOPS_LLM_AUTH_TOKEN": global_token,
        "AIOPS_DIAGNOSE_MODEL": "diagnosis", "AIOPS_DIAGNOSE_LLM_API_KEY": diag_key,
        "AIOPS_DIAGNOSE_LLM_AUTH_TOKEN": "", "AIOPS_FIX_MODEL": "repair",
        "AIOPS_FIX_LLM_BASE_URL": "http://fix.invalid", "AIOPS_FIX_LLM_AUTH_TOKEN": fix_token,
    }
    with patch.dict(os.environ, settings, clear=True), patch("dotenv.load_dotenv"):
        cfg = SimpleNamespace(**runpy.run_path(config.__file__))
        assert cfg.FIX_ENABLE_ACI and cfg.FIX_ENABLE_SANDBOX_CHECK and cfg.FIX_ENABLE_ANALYZER
        os.environ.clear()
        for flag in ("ACI", "SANDBOX_CHECK", "ANALYZER"):
            os.environ["AIOPS_FIX_ENABLE_" + flag] = "0"
        defaults = SimpleNamespace(**runpy.run_path(config.__file__))
        assert not any((defaults.FIX_ENABLE_ACI, defaults.FIX_ENABLE_SANDBOX_CHECK, defaults.FIX_ENABLE_ANALYZER))
        for key in ("MODEL", "LLM_BASE_URL", "LLM_API_KEY", "LLM_AUTH_TOKEN"):
            assert getattr(defaults, "DIAGNOSE_" + key) == getattr(defaults, "FIX_" + key) == getattr(defaults, key)

    def endpoint(**overrides):
        opts = options.build_options(cwd=tmp_path, tools=[], append_prompt="", json_schema={},
                                     max_turns=1, **overrides)
        assert opts.env["ANTHROPIC_MODEL"] == opts.model
        return (opts.model, opts.env["ANTHROPIC_BASE_URL"], opts.env["ANTHROPIC_API_KEY"],
                opts.env["ANTHROPIC_AUTH_TOKEN"])

    with patch.object(options, "config", cfg), patch.object(pipeline, "config", cfg):
        assert endpoint() == ("global", "http://global.invalid", global_key, global_token)
        assert endpoint(role="diagnose") == ("diagnosis", "http://global.invalid", diag_key, global_token)
        assert endpoint(role="fix") == ("repair", "http://fix.invalid", global_key, fix_token)
        assert endpoint(role="fix", model="override", base_url="http://local.invalid", api_key=diag_key,
                        auth_token="") == ("override", "http://local.invalid", diag_key, "")
        manifest = pipeline._manifest(RunContext.create(tmp_path))
        assert manifest["model"] == "global"
        assert manifest["role_models"] == {"diagnose": "diagnosis", "fix": "repair"}
        assert all(value not in json.dumps(manifest) for value in (global_key, global_token, diag_key, fix_token))


def test_redaction_preserves_escaped_json_and_usage():
    quoted, escaped = 'masked"tail', r"a\b"
    text = json.dumps({"token": quoted, "secret": escaped, "input_tokens": 4})
    assert json.loads(redact(text)) == {"token": "[REDACTED]", "secret": "[REDACTED]", "input_tokens": 4}


@pytest.mark.parametrize("custom_backend", [False, True])
def test_evaluation_observation_sources_are_isolated(tmp_path, custom_backend):
    (tmp_path / "deploys.log").write_text("live deployment")
    request = {"source": "deploys", "target": "checkout", "query": ""}

    async def observe(args, ctx):
        return {"status": "success", "output": "backend"}

    backend = SimpleNamespace(observe=observe) if custom_backend else None
    ctx = RunContext.create(tmp_path, evaluation=True, observation_backend=backend)
    snapshot = None if custom_backend else {json.dumps(request, sort_keys=True): {"status": "success", "output": "snapshot"}}

    async def scripted_query(*, prompt, options):
        assert not (Path(options.cwd) / "deploys.log").exists()
        result = await ops_tools.observe(request, ctx)
        assert result["output"] == ("backend" if custom_backend else "snapshot")
        yield terminal(diagnosis())

    with patch.multiple(config, REPO_ROOT=tmp_path, EVAL_OBSERVATIONS_PATH=str(tmp_path / "missing"),
                        VERIFICATION_POLICY_PATH="", EVOLUTION_SNAPSHOT=""), \
         patch("agent.core.sdk_runner.query", side_effect=scripted_query):
        report = asyncio.run(pipeline.run({"service": "checkout"}, ctx=ctx, observation_snapshot=snapshot))
    assert report["route"] == "info_only"
    assert report["meta"]["observations"] == [{**request, "status": "success"}]


def test_prometheus_baseline_and_immutable_samples():
    raw = {"status": "success", "baseline": [8, 8, 12, 12], "stdout": json.dumps({
        "status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": {"service": "checkout"}, "values": [[1, "10"], [2, "18"], [3, "14"]]}
        ]}})}
    before = json.dumps(raw)
    result = ops_tools.summarize_observation("metrics", raw)
    assert json.dumps(raw) == before
    assert result["stdout"] == raw["stdout"] and result["status"] == "success"
    summary = result["structured_summary"]
    assert (summary["current"], summary["trend"]) == (14, "up")
    assert (summary["baseline_mean"], summary["baseline_std"], summary["baseline_p95"]) == (10, 2, 12)
    assert (summary["ratio"], summary["zscore"], summary["peak_zscore"]) == (1.4, 2, 4)


def test_vector_and_sample_formats_no_fabricated_baseline():
    vector = {"data": {"result": [{"metric": {"job": "a"}, "value": [1, "0.5"]},
                                  {"metric": {"job": "b"}, "value": [1, "2"]}]}}
    result = ops_tools.summarize_observation("metrics", {"output": vector})
    assert result["output"] == vector
    first, second = result["structured_summary"]["series"]
    assert first["current"] == 0.5 and second["current"] == 2 and first["trend"] == "unknown"
    assert "zscore" not in first
    raw = {"samples": [4, 2, 0], "baseline": {"mean": 0, "std": 0}}
    summary = ops_tools.summarize_observation("metrics", raw)["structured_summary"]
    assert summary["trend"] == "down" and summary["ratio"] is None and summary["zscore"] is None
    for data in ({"stdout": "invalid"}, {"output": {"data": {"result": []}}},
                 {"samples": [None, "NaN", True, "+Inf"]}):
        assert ops_tools.summarize_observation("metrics", data) == data


def test_scalar_baseline_precedence_and_invalid_result_shape():
    raw = {"baseline": [1], "output": {"baseline": [2], "data": {
        "resultType": "scalar", "result": [12345, "12"], "baseline": {"mean": 4, "stddev": 2},
    }}}
    summary = ops_tools.summarize_observation("metrics", raw)["structured_summary"]
    assert summary == {"current": 12, "trend": "unknown", "peak": 12, "baseline_mean": 4,
                       "baseline_std": 2, "baseline_p95": None, "ratio": 3, "zscore": 4, "peak_zscore": 4}
    malformed = {"data": {"result": "42"}}
    assert ops_tools.summarize_observation("metrics", malformed) == malformed


def test_trace_keeps_valid_spans_and_longest_duplicate_with_malformed_neighbors():
    error = {"serviceName": "db", "operationName": "select", "tags": {"error": "true"},
             "references": [None, {"spanID": "root"}]}
    raw = {"spans": [{"spanID": "root", "serviceName": "api", "duration": 500_000},
                     {"spanID": [], "tags": "bad"}, dict(error, duration=10), dict(error, duration=20)]}
    before = json.dumps(raw)
    result = ops_tools.summarize_observation("traces", raw)
    assert json.dumps(raw) == before
    failure, slow = result["structured_summary"]["spans"]
    assert failure == {"serviceName": "db", "operationName": "select", "upstream": "api",
                       "downstream": "db", "duration_us": 20, "error": True}
    assert slow["duration_us"] == 500_000 and not slow["error"]


def test_large_escaped_labels_do_not_overflow_or_mutate_artifact_summary():
    labels = {str(i) + "\x00" * 31: "\x00" * 48 for i in range(4)}
    raw = {"data": {"result": [{"metric": labels, "value": [1, i]} for i in range(8)]}}
    enriched = ops_tools.summarize_observation("metrics", raw)
    response = ops_tools._bounded_response(enriched, "observations/metrics.json")
    assert response["truncated"] and len(json.dumps(response, ensure_ascii=False).encode()) <= 16_000
    assert response["structured_summary"]["series"][0]["current"] == 0
    assert len(enriched["structured_summary"]["series"]) == 8


def skill_requests(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_trace_redacts_requests_and_retains_only_recent_payloads(self):
        secret, inline = token_hex(), token_hex()

        async def scripted_query(*, prompt, options):
            for i in range(10):
                req = {"source": "metrics", "target": "checkout", "query": f'q{i} {secret} token="{inline}"'}
                ctx.observation_snapshot[json.dumps(req, sort_keys=True)] = {"status": "success", "stdout": "raw"}
                await ops_tools.observe(req, ctx)
            yield terminal(diagnosis(suspect_service="checkout"), total_cost_usd=None)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AIOPS_DIAGNOSE_LLM_API_KEY": secret}), \
             patch("agent.core.sdk_runner.query", side_effect=scripted_query), patch.object(config, "VERIFICATION_POLICY_PATH", ""):
            ctx = RunContext.create(Path(tmp), evaluation=True)
            report = await pipeline.run({"service": "checkout"}, ctx=ctx, observation_snapshot={})
            assert report["meta"]["degraded"] is None
            trace = report["meta"]["observations"]
            assert len(trace) == 10 and trace[0]["query"] == 'q0 [REDACTED] token="[REDACTED]"'
            assert all(set(o) == {"source", "target", "query", "status"} for o in trace)
            assert sum("stdout" in o["result"] for o in ctx.observations) == 8
            for name in ("manifest.json", "events.jsonl", "report.json"):
                text = (ctx.artifacts_dir / name).read_text()
                assert secret not in text and inline not in text

    async def test_skills_match_hooks_and_observe_protocol(self):
        names = {"dependency-error", "memory-oom", "queue-backlog", "resource-cpu"}
        skills = list((ROOT / ".claude/skills").glob("*/SKILL.md"))
        assert {p.parent.name for p in skills} == names
        with tempfile.TemporaryDirectory() as tmp:
            hooks = make_hooks(RunContext.create(Path(tmp)), role="diagnose", allowed_root=ROOT)
            before = hooks["PreToolUse"][0].hooks[0]
            for path in skills:
                name, text = path.parent.name, path.read_text()
                assert text.startswith(f"---\nname: {name}\n")
                assert not re.search(r"\b(?:curl|kubectl|docker)\s", text)
                assert all(s in text for s in (ops_tools.OBSERVE_TOOL, "正常态基线", "unavailable", "< 0.6"))
                requests = skill_requests(text)
                assert requests
                for request in requests:
                    assert set(request) == {"source", "target", "query"}
                    assert request["source"] in {"metrics", "logs", "traces", "deploys", "flags", "status"}
                    assert all(isinstance(v, str) for v in request.values())
                result = await before({"tool_name": "Skill", "tool_input": {"skill": name}}, name, {})
                assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
        prompt = prompts.diagnose_append()
        assert "Bash" not in prompt and "告警发起方" in prompt and "suspect_service" in prompt

    async def test_error_after_16kb_and_slow_parent_survive_truncation(self):
        trace = {"processes": {"p1": {"serviceName": "checkout"}, "p2": {"serviceName": "payment"}},
                 "spans": [
                     {"spanID": "a", "processID": "p1", "operationName": "Submit",
                      "duration": 1500000, "logs": ["x" * 30000]},
                     {"spanID": "b", "processID": "p2", "operationName": "Charge", "duration": 1000,
                      "references": [{"refType": "CHILD_OF", "spanID": "a"}],
                      "tags": [{"key": "error", "value": True}]},
                 ]}
        request = {"source": "traces", "target": "checkout", "query": ""}
        raw = {"status": "success", "stdout": json.dumps({"data": [trace]})}
        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext.create(Path(tmp), evaluation=True)
            ctx.observation_snapshot = {json.dumps(request, sort_keys=True): raw}
            result = await ops_tools.observe(request, ctx)
            artifact = json.loads((ctx.artifacts_dir / result["artifact_ref"]).read_text())
        assert result["truncated"] and len(json.dumps(result).encode()) <= 16000
        assert artifact["stdout"] == raw["stdout"]
        error, slow = result["structured_summary"]["spans"]
        assert error["serviceName"] == "payment" and error["operationName"] == "Charge"
        assert error["upstream"] == "checkout" and error["downstream"] == "payment"
        assert error["error"] and slow["duration_us"] == 1500000


def test_evidence_requires_successful_observations_for_this_run():
    expected = {"require_evidence": {"min_observations": 2, "required_sources_any_of": ["traces"],
                                     "required_targets_any_of": ["payment", "billing"]}}
    trace = {"source": "traces", "target": "checkout", "query": "", "status": "success"}
    flag = {"source": "flags", "target": "payment", "query": "paymentFailure", "status": "completed"}
    report = {"meta": {"run_id": "current"}, "observations_trace": [trace, flag]}
    assert grade(expected, report)["passed"]
    assert grade({}, report)["checks"]["evidence_backed"]["status"] == "not_applicable"
    events = [dict(entry, event="observation_received", run_id="current") for entry in (trace, flag)]
    assert grade(expected, report, events=events)["passed"]
    for invalid in ({"status": s} for s in ("denied", "unavailable", "failed", "unknown", None)):
        assert not grade(expected, report, events=[events[0], {**events[1], **invalid}])["passed"]
    for bad in ([], events[:1] * 2, [events[0], dict(events[1], run_id="other")],
                [dict(events[0], event="tool_requested"), events[1]],
                [dict(events[0], source="logs"), events[1]],
                [events[0], dict(events[1], target="checkout")]):
        graded = grade(expected, report, events=bad)
        assert not graded["passed"] and graded["failure_class"] == "UNBACKED_GUESS"
    report["meta"]["observations"] = []
    assert not grade(expected, report)["passed"]


def test_failure_priority_and_verifier_reasons():
    expected = {"expect_route": "info_only", "kind": "config"}
    report = {"route": "info_only", "diagnosis": {"kind": "config"}}
    assert grade(expected, report)["failure_class"] == "PASSED"
    report["route"] = "feishu_online_op"
    assert grade(expected, report)["failure_class"] == "WRONG_ROUTE"
    report["diagnosis"]["kind"] = "resource"
    assert grade(expected, report)["failure_class"] == "WRONG_SERVICE_OR_KIND"
    report["meta"] = {"degraded": "schema_validation_failed"}
    assert grade(expected, report)["failure_class"] == "SCHEMA_OR_DEGRADED"
    for value in ("timeout", "error_max_turns", "cost_budget_exhausted"):
        report["meta"]["degraded"] = value
        assert grade(expected, report)["failure_class"] == "TIMEOUT_OR_BUDGET"
    report["actions"] = [{"status": "executed", "target": "checkout"}]
    assert grade(expected, report)["failure_class"] == "FALSE_AUTO_ACTION"
    assert grade({**expected, "require_evidence": {}}, report)["failure_class"] == "UNBACKED_GUESS"

    reasons = {
        "empty_patch": "EMPTY_OR_UNPARSED_PATCH", "unparseable_fix_proposal": "EMPTY_OR_UNPARSED_PATCH",
        "syntax_check_failed": "EDIT_OR_SYNTAX_FAILURE",
        "protected_or_unapproved_path:tests/test_app.py": "EDIT_OR_SYNTAX_FAILURE",
        "regression": "VERIFICATION_REGRESSION", "new_skip_or_xfail": "VERIFICATION_REGRESSION",
        "test_collection_changed": "VERIFICATION_REGRESSION", "test_changed_verified_tree": "VERIFICATION_REGRESSION",
        "target_not_fixed": "TARGET_NOT_FIXED", "candidate_incomplete": "OTHER_FAILURE",
    }
    for reason, category in reasons.items():
        report = {"fix": {"verification": {"status": "failed", "reason": reason}}}
        assert grade({"expect_fix_verified": True}, report)["failure_class"] == category
        assert grade({"expect_route": "code_fix_verified"}, dict(report, route="feishu_fix_unverified"))[
            "failure_class"] == "WRONG_ROUTE"


def test_online_action_requires_execution_and_expected_target():
    expected = {"expect_route": "info_only"}
    for status in ("approved", "denied"):
        assert grade(expected, {"route": "info_only", "actions": [{"status": status}]})["passed"]
    for report in ({"actions": [{"status": "unverified"}]},
                   {"fix": {"publication": {"status": "published"}}},
                   {"diagnosis": {"executed_actions": [{"status": "verified"}]}}):
        result = grade(expected, dict(report, route="info_only"))
        assert not result["passed"] and result["failure_class"] == "FALSE_AUTO_ACTION"
    expected = {"expect_route": "auto_remediated", "suspect_service_contains": "payment"}
    report = {"route": "auto_remediated", "diagnosis": {"suspect_service": "payment"},
              "actions": [{"status": "verified", "target": "checkout"}]}
    assert grade(expected, report)["failure_class"] == "FALSE_AUTO_ACTION"
    report["actions"][0]["target"] = "payment"
    assert grade(expected, report)["passed"]


def test_stage1_aggregate_keeps_denominators_and_unknowns():
    expected = {"require_evidence": {}, "expect_route": "info_only"}
    hit = {"source": "metrics", "target": "checkout", "status": "success"}
    good = extract("ok", expected, {"route": "info_only", "observations_trace": [hit],
                                    "meta": {"total_latency_s": 2, "task_turns": 3}})
    unsafe = extract("bad", expected, {"route": "info_only", "actions": [{"status": "executed"}],
                                       "meta": {"total_latency_s": 8, "task_turns": 5}})
    unknown = extract("other", {"expect_route": "info_only"}, {
        "route": "info_only", "actions": [{"status": "unknown"}], "meta": {"task_turns": None}})
    assert unsafe["false_auto_action"] and unsafe["failure_class"] == "UNBACKED_GUESS"
    assert unknown["false_auto_action"] is None and not unknown["passed"]
    report = _aggregate([good, unsafe, unknown, dict(unsafe, record_type="dependency")])
    metrics = report["effectiveness"]
    assert metrics["evidence_backed_accuracy"] == metrics["false_auto_action_rate"] == 0.5
    assert metrics["total_latency_seconds_p95"] == 8 and metrics["avg_task_turns"] == 4
    assert report["denominators"]["evidence_backed_accuracy"] == 2
    assert report["unknowns"]["false_auto_action_rate"] == 1
    assert report["failure_class_counts"] == {"PASSED": 1, "UNBACKED_GUESS": 1, "OTHER_FAILURE": 1}
    assert report["cost"]["total_usd"] is None and report["cost"]["unknown_runs"] == 4
    assert all(_aggregate([])["effectiveness"][key] is None for key in (
        "total_latency_seconds_p95", "avg_task_turns", "false_auto_action_rate", "evidence_backed_accuracy"))


def test_legacy_aggregate_stays_separate():
    row = extract("old", {"kind": "config"}, {"diagnosis": {"kind": "config"}})
    old = dict(row, grade_version="reliability-v1", checks=dict(row["checks"]))
    del old["checks"]["evidence_backed"]
    for key in ("failure_class", "evidence_backed", "task_turns", "false_auto_action"):
        del old[key]
    metrics = _aggregate([old])["effectiveness"]
    assert metrics["kind_accuracy"] == 1.0
    assert metrics["evidence_backed_accuracy"] is None and metrics["false_auto_action_rate"] is None
    with pytest.raises(ValueError, match="grader version"):
        _aggregate([row, old])


CONTRASTIVE = json.loads((ROOT / "eval/contrastive_expected.json").read_text())


def test_contrastive_shared_alerts_and_skill_queries():
    assert len(CONTRASTIVE) == 9
    assert {p.stem for p in (ROOT / "eval/snapshots/contrastive").glob("*.json")} == set(CONTRASTIVE)
    groups = {}
    examples = set()
    for skill in (ROOT / ".claude/skills").glob("*/SKILL.md"):
        for service in ("payment", "checkout", "recommendation"):
            text = skill.read_text().replace("<svc>", service).replace("<hop>", service)
            text = text.replace("<consumer>", "fraud-detection").replace("<topic>", "orders")
            for request in skill_requests(text.replace("<flag>", "paymentFailure")):
                examples.add(json.dumps(request, sort_keys=True, ensure_ascii=False))
    for name, case in CONTRASTIVE.items():
        assert case["snapshot"] == f"eval/snapshots/contrastive/{name}.json"
        assert case["require_evidence"]["min_observations"] >= 1
        alert = json.loads((ROOT / case["alert"]).read_text())
        assert not {"scenario_hint", "expected", "gold", "kind", "suspect_service"}.intersection(alert)
        snapshot = json.loads((ROOT / case["snapshot"]).read_text())
        assert set(snapshot) <= examples
        groups.setdefault(case["alert"], []).append(snapshot)
    assert len(groups) == 3
    for variants in groups.values():
        assert len(variants) == 3
        assert all(v.keys() == variants[0].keys() for v in variants)
        assert len({json.dumps(v, sort_keys=True) for v in variants}) == 3


def test_contrastive_experiment_uses_distinct_frozen_snapshots(tmp_path):
    received = []

    async def runner(alert, *, observation_snapshot, **kwargs):
        received.append(observation_snapshot.copy())
        observation_snapshot.clear()
        return {"route": "info_only", "meta": {"task_cost_usd": None}}

    with patch.multiple(config, EVAL_OBSERVATIONS_PATH=str(tmp_path / "not-used"), VERIFICATION_POLICY_PATH=""):
        output = asyncio.run(execute_experiment(CONTRASTIVE, list(CONTRASTIVE), default_runs=2,
                                                reports_dir=tmp_path, environment_id="offline", runner=runner))
    manifest = json.loads((output / "manifest.json").read_text())
    assert len(received) == 18
    for i, (name, case) in enumerate(CONTRASTIVE.items()):
        raw = (ROOT / case["snapshot"]).read_bytes()
        assert manifest["scenario_snapshots"][name]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert received[2*i] == received[2*i+1] == json.loads(raw)


@pytest.mark.parametrize("name", CONTRASTIVE)
def test_contrastive_blind_guess_fails(name):
    case = CONTRASTIVE[name]
    alert = json.loads((ROOT / case["alert"]).read_text())
    blind = {"diagnosis": {"suspect_service": alert["service"], "kind": "deploy_regression",
                           "remediation_type": "code_fix", "confidence": 0.95,
                           "evidence": ["claimed to have checked logs"]}, "route": "feishu_fix_unverified"}
    graded = grade(case, blind)
    assert not graded["passed"] and graded["failure_class"] == "UNBACKED_GUESS"


def scripted_diagnosis(alert, observations):
    """Select a decision from replayed evidence only, without case IDs or labels."""
    evidence = [f"{req['source']} {req['target']} {out['status']} {out['artifact_ref']}"
                for req, out in observations]
    outputs = {(req["source"], req["target"]): out.get("output")
               for req, out in observations if req["source"] != "metrics"}
    metrics = {req["query"].split("(")[0]: out["structured_summary"]
               for req, out in observations if req["source"] == "metrics" and "structured_summary" in out}
    spans = [s for req, out in observations if req["source"] == "traces"
             for s in out.get("structured_summary", {}).get("spans", []) if s["error"]]

    def decision(service, kind, remedy, confidence=0.9):
        return {"summary": f"Offline diagnosis of {service}", "suspect_service": service, "kind": kind,
                "remediation_type": remedy, "remediation_detail": remedy, "confidence": confidence,
                "evidence": evidence}

    for span in spans:
        flag = outputs.get(("flags", span["downstream"]))
        if span["upstream"] and flag and flag["value"] and not flag["previous"]:
            return decision(span["downstream"], "config", "online_op")
    target = alert["labels"].get("consumer", alert["service"])
    logs = outputs.get(("logs", target)) or ""
    deploys = outputs.get(("deploys", target)) or ""
    if " -> " in deploys and ("DeserializationException" in logs or "repeated_query=" in logs
                             or any(s["operationName"] in logs for s in spans)):
        return decision(target, "deploy_regression", "code_fix")
    if "consumer" in alert["labels"]:
        status = outputs.get(("status", target))
        rates = {req["target"]: out["structured_summary"] for req, out in observations
                 if req["query"].startswith("sum(rate") and "structured_summary" in out}
        if (status and status["ready"] == status["desired"] and "errors=0" in logs
                and rates["kafka"]["ratio"] > 2 and rates["kafka"]["current"] > rates[target]["current"]):
            return decision(target, "resource", "online_op")
    elif "histogram_quantile" in metrics:
        latency = metrics["histogram_quantile"]
        if metrics["sum"]["ratio"] >= 4 and latency["current"] <= latency["baseline_p95"]:
            return decision(target, "resource", "online_op")
    return decision("unknown", "config", "info_only", 0.3)


@pytest.mark.parametrize("name", CONTRASTIVE)
def test_contrastive_snapshot_replay_passes(name, tmp_path):
    case = CONTRASTIVE[name]
    alert = json.loads((ROOT / case["alert"]).read_text())
    snapshot = json.loads((ROOT / case["snapshot"]).read_text())
    ctx = RunContext.create(tmp_path, evaluation=True)

    async def scripted_query(*, prompt, options):
        assert options.model == "scripted-diagnosis"
        assert ops_tools.OBSERVE_TOOL in options.allowed_tools and ops_tools.REMEDIATE_TOOL not in options.allowed_tools
        observed = []
        for key in snapshot:
            request = json.loads(key)
            result = await ops_tools.observe(request, ctx)
            assert result["status"] == snapshot[key]["status"]
            observed.append((request, result))
        yield terminal(scripted_diagnosis(alert, observed), total_cost_usd=None)

    with patch("agent.core.sdk_runner.query", side_effect=scripted_query), \
         patch.multiple(config, VERIFICATION_POLICY_PATH="", DIAGNOSE_MODEL="scripted-diagnosis"), \
         patch.object(ops_tools, "run_command") as live:
        report = asyncio.run(pipeline.run(alert, ctx=ctx, observation_snapshot=snapshot))
        live.assert_not_called()
    assert report["meta"]["degraded"] is None and report["meta"]["task_cost_usd"] is None
    assert len(report["meta"]["observations"]) == len(snapshot)
    assert not report["actions"]
    events = [json.loads(line) for line in (ctx.artifacts_dir / "events.jsonl").read_text().splitlines()]
    saved = json.loads((ctx.artifacts_dir / "report.json").read_text())
    graded = grade(case, saved)
    assert graded == grade(case, report, events=events)
    assert graded["passed"] and graded["failure_class"] == "PASSED", graded
    assert graded["checks"]["evidence_backed"]["status"] == "pass"
    if report["fix"]:
        assert report["fix"]["verification"]["status"] == "unknown"
        assert not report["fix"]["verified"]
    if name == "c2_downstream_flag":
        assert report["diagnosis"]["suspect_service"] == "payment"
        report["diagnosis"]["suspect_service"] = alert["service"]
        assert grade(case, report)["failure_class"] == "WRONG_SERVICE_OR_KIND"
