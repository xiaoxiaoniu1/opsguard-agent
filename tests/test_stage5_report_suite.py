"""Offline Stage 5 tests. No cluster, model, credentials or benchmark download."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_stage1_alignment import CONTRASTIVE
from test_stage4_evolution import cases, experiment, registry, runs

from agent import config
from agent.evolution.miner import FailurePattern, Trace
from agent.evolution.proposer import apply_proposal
from agent.evolution.registry import cheatsheet_prompt
from agent.evolution.schemas import DataLeakageError, Policy
from agent.integrations import ops_tools
from eval import grader, multi_run, openrca_runner, report_suite as suite
from scripts.server import common, gemma_matrix, run_openrca_ablation as rca, run_swebench_eval as swe
from scripts.server.common import ROOT, file_hash, freeze, write


def lines(path, *rows):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def read(path):
    return json.loads(path.read_bytes())


def test_contrastive_real_driver_to_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "VERIFICATION_POLICY_PATH", "")
    monkeypatch.setattr(config, "EVOLUTION_SNAPSHOT", "")
    calls = []

    async def blind(alert, *, observation_snapshot, **kwargs):
        calls.append(alert)
        assert observation_snapshot
        return {"route": "info_only", "diagnosis": {"suspect_service": alert["service"]},
                "meta": {"total_latency_s": len(calls), "task_cost_usd": .5 if len(calls) > 1 else None}}

    root = asyncio.run(multi_run.execute_experiment(CONTRASTIVE, list(CONTRASTIVE), default_runs=1,
                       reports_dir=tmp_path, environment_id="offline", runner=blind))
    write(root / "metrics.json", {"rows": 999})  # Never trust cached aggregates.
    output = tmp_path / "suite"
    suite.main(["--internal", str(root), "--output-dir", str(output)])
    panel, = read(output / "report.json")["panels"]
    assert (panel["split"], panel["mode"], panel["planned"]) == ("contrastive", "scripted", 9)
    stats = panel["arms"]["OpsGuard"]
    assert stats["failure_class_counts"] == {"UNBACKED_GUESS": 9}
    assert stats["denominators"]["evidence_backed_accuracy"] == 9
    assert (stats["passed"], stats["p50_s"], stats["p95_s"]) == (0, 5, 9)
    assert stats["known_cost_usd"] == 4 and stats["unknown_cost_runs"] == 1
    assert stats["total_cost_usd"] is stats["usd_per_success"] is None
    assert (output / "resume.md").read_text().count(suite.PENDING) == 4
    assert "UNBACKED_GUESS" in (output / "report.md").read_text()


def internal(tmp_path):
    m = {"manifest_id": "one", "grade_version": grader.VERSION}
    write(tmp_path / "manifest.json", m)
    return dict(m, scenario="x", checks={}, mode="scripted", passed=False, failure_class="OTHER_FAILURE")


@pytest.mark.parametrize("change", [{"manifest_id": "other"}, {"grade_version": "reliability-v1"},
                                   {"grader_version": "obsolete"}, {"mode": "unverified"}])
def test_reject_foreign_records_including_dependencies(tmp_path, change):
    row = internal(tmp_path)
    lines(tmp_path / "multi_run_a.jsonl", row)
    lines(tmp_path / "multi_run_b.jsonl", {**row, **change, "record_type": "dependency"})
    with pytest.raises(ValueError, match="manifest_id|grader|mode"):
        suite.build_report(internal=[tmp_path])


def test_no_pooling_or_cross_mode_pairs(tmp_path):
    r = internal(tmp_path)
    lines(tmp_path / "multi_run_x.jsonl", r, dict(r, mode="replay"), dict(r, mode="live_llm", passed=True,
          cost_usd=.25), dict(r, mode="live_llm", record_type="dependency", cost_usd=.5))
    panels = suite.internal_panels(tmp_path)
    assert {p["mode"] for p in panels} == set(suite.MODES)
    assert all(not p["pairs"] and p["arms"]["OpsGuard"]["n"] == 1 for p in panels)
    live = next(p for p in panels if p["mode"] == "live_llm")["arms"]["OpsGuard"]
    assert live["usd_per_success"] == .75 and live["dependency_runs"] == 1


def test_openrca_real_gates_labels_resume_and_aggregate(tmp_path, monkeypatch):
    monkeypatch.setattr(openrca_runner, "_SIZES", {"dev_50": 2, "val_35": 2, "test_250": 2})
    root = tmp_path / "input"
    (root / "Bank").mkdir(parents=True)
    (root / "tasks.csv").write_text("system,task_id,fault_template,instruction,t_start,t_end,component\n" +
        "".join(f"Bank,q{i},f{i},diagnose {i},100,110,db\n" for i in range(6)))
    (root / "Bank/metrics.csv").write_text("timestamp,service,metric,value\n90,db,pool,1\n105,db,pool,7\n")
    out = tmp_path / "matrix"
    args = SimpleNamespace(data_root=root, output_dir=out, model="script", port=18100, seed=1,
                           turns=3, max_tokens=100, resume=False)
    calls = []

    async def predictor(question, ctx, *, variant, policy, plan):
        assert "component" not in question and "db" not in str(question)
        assert plan["mode"] == "scripted"
        calls.append(variant)
        if len(calls) == 2:
            raise InterruptedError
        if calls.count("B3") == 2:
            raise ConnectionError
        result = await ops_tools.observe({"source": "metrics"}, ctx)
        metric = result["structured_summary"]["ranking"][0]
        assert ("normal_mean" in metric) == (variant != "B0")
        hit = policy and (policy.entries or b"Bank" in policy.skills["dependency-error/SKILL.md"])
        return {"structured": {"component": "db" if hit else "api"}, "num_turns": 2, "total_tokens": 120}

    with pytest.raises(InterruptedError):
        rca.execute(args, predictor=predictor)
    args.resume = True
    with pytest.raises(RuntimeError, match="probe interrupted"):
        rca.execute(args, predictor=predictor)
    assert not (out / "evolution.json").exists()
    assert not (out / "evolution_registry/rejected").exists()
    rca.execute(args, predictor=predictor)
    count = len(calls)
    rca.execute(args, predictor=predictor)
    assert len(calls) == count and calls.count("B1") == 7
    assert read(out / "evolution.json")["promoted"]
    write(out / "B1/summary.json", {"tasks": 999})
    report = suite.build_report(openrca=out, registry=out / "evolution_registry")
    assert report["evolution"]["groups"][0]["promoted_versions"] == 1
    test = next(p for p in report["panels"] if p["split"] == "test_250")
    assert test["arms"]["B3"]["scores"]["top1_accuracy"] == 1
    assert test["arms"]["B3"]["metrics"]["total_tokens"]["mean"] == 120
    assert all(s["n"] == 6 for s in report["panels"][-1]["arms"].values())
    pair = test["pairs"][-1]
    assert pair["left"] == "B2" and pair["right"] == "B3" and len(pair["gains"]) == 2
    assert pair["transitions"] == [{"from": "UNBACKED_GUESS", "to": "PASSED", "n": 2}]
    assert suite.PENDING in suite.markdown(report)
    args.turns += 1
    with pytest.raises(ValueError, match="manifest"):
        rca.execute(args, predictor=predictor)


def test_registry_terminal_decisions_only(registry, runs, cases):
    for mode in ("no_gain", "regress", "conflict", "gain"):
        verifier, card, skill = experiment(registry, cases, runs, mode)
        verifier.evolve([card, skill] if mode == "conflict" else [card])
    report = suite.build_report(registry=registry.root)
    group, = report["evolution"]["groups"]
    assert group["mode"] == "scripted" and group["promoted_versions"] == 1
    assert group["rejected"] == {"proposal": 0, "gate1": 1, "gate2": 1, "compose_gate2": 1}
    assert group["regressions_blocked"] == {"gate1": 0, "gate2": 1, "compose_gate2": 1}
    assert "|Compose|1|1|" in suite.markdown(report)


def test_gemma_frozen_split_and_pairing(tmp_path):
    tasks = [{"instance_id": f"x{i}", "repo": f"repo{i%4}"} for i in range(129)]
    splits = gemma_matrix.split_ids(tasks, tmp_path)
    assert splits == gemma_matrix.split_ids(tasks[::-1], tmp_path)
    assert {k: len(v) for k, v in splits.items()} == gemma_matrix.SIZES
    (tmp_path / "train_30.txt").write_text("x0\n" * 30)
    with pytest.raises(ValueError, match="disjoint"):
        gemma_matrix.split_ids(tasks, tmp_path)
    directory = tmp_path / "results"
    m = freeze(directory, dict(splits=splits, mode="scripted", grade_version="swegemma-0.2.11"), False)
    for arm, passed in (("C0", True), ("C5", False)):
        lines(directory / arm / "holdout_99/task_results.jsonl", *[
            dict(m, instance_id=k, resolved=outcome, duration_seconds=1, paid_calls=4,
                 failure_class="WRONG_FIX") for k, outcome in zip(splits["holdout_99"], [passed, None])])
    panel = suite.build_report(gemma4=directory)["panels"][0]
    assert panel["arms"]["C5"]["metrics"]["paid_calls"] == {"mean": 4, "n": 2}
    assert panel["pairs"][0]["losses"] == splits["holdout_99"][:1]
    assert panel["pairs"][0]["paired_known"] == 1


def test_swebench_no_credit_before_grading_and_pair_resume(tmp_path):
    out = tmp_path / "swe"
    args = SimpleNamespace(subset="lite", output_dir=out, port=18101, turns=4, max_tokens=32, resume=False)
    tasks = [{"instance_id": f"repo__case-{i}", "problem_statement": "fix it", "patch": "hidden"}
             for i in range(2)]
    calls = []

    def fake(arm, public, plan):
        assert set(public) == {"problem_statement", "instance_id"}
        calls.append((arm, public["instance_id"]))
        if len(calls) == 3:
            raise InterruptedError
        return "diff --git a/a b/a\n", {"task_turns": 1}

    with pytest.raises(InterruptedError):
        swe.evaluate(args, tasks, predictor=fake)
    args.resume = True
    swe.evaluate(args, tasks, predictor=fake)
    swe.evaluate(args, tasks, predictor=fake)
    assert len(calls) == 5
    panel, = suite.swe_panels(out)
    assert panel["arms"]["mini"]["nonempty_patches"] == panel["arms"]["mini"]["unknown"] == 2
    assert panel["arms"]["mini"]["rate"] is None
    for arm in swe.ARMS:
        path = out / arm / "predictions.jsonl"
        assert set(json.loads(path.read_text().splitlines()[0])) == {"instance_id", "model_patch", "model_name_or_path"}
        grade = read(out / "manifest.json")
        ids = grade["instance_ids"][::1 if arm == "mini" else -1]
        write(path.parent / "grading-docker.json", dict(grade, predictions_sha256=file_hash(path),
              runtime="docker", resolved_ids=ids[:1], unresolved_ids=ids[1:]))
    panel, = suite.swe_panels(out)
    assert panel["pairs"][0]["gains"] == ["repo__case-1"]
    assert panel["pairs"][0]["losses"] == ["repo__case-0"]
    docker = read(path.parent / "grading-docker.json")
    write(path.parent / "grading-singularity.json", dict(docker, runtime="singularity"))
    docker_panel, singularity = suite.swe_panels(out)
    assert docker_panel["runtime"] == "docker" and singularity["runtime"] == "singularity"
    assert singularity["pairs"][0]["paired_known"] == 0
    path.write_text(path.read_text() + "\n")
    with pytest.raises(ValueError, match="stale"):
        suite.swe_panels(out)


def test_swebench_actual_aci_isolates_analyzer_and_rejects_bad_edit(tmp_path, monkeypatch):
    src = tmp_path / "app.py"
    src.write_text("x = 1\n")
    requests = []
    actions = iter([{"action": "locate", "terms": ["x"]}, {"action": "read", "path": "../private"},
                    {"action": "analyze", "paths": ["app.py"]}, {"location": "app.py"},
                    {"action": "analyze", "paths": ["app.py"]},
                    {"action": "edit", "path": "app.py", "old": "x = 1", "new": "x = ("},
                    {"action": "edit", "path": "app.py", "old": "x = 1", "new": "x = 2"},
                    {"action": "check"}, {"action": "submit"}])

    def chat(url, model, messages, tokens, timeout):
        requests.append(messages)
        return next(actions), None

    monkeypatch.setattr(swe, "chat", chat)
    diff, stats = swe.opsguard("fix x", tmp_path, dict(endpoint="offline", model="script", turns=9, max_tokens=40))
    assert stats == {"task_turns": 9, "analyzed": True}
    assert len(requests[3]) == 2 and "code_analyzer" in requests[3][0]["content"]
    assert "syntax_error" in str(requests[6]) and "+x = 2" in diff
    assert list(tmp_path.iterdir()) == [src]


def command(argv, **env):
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=15,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env})


@pytest.mark.parametrize("name,arm", [("run_openrca_ablation.py", "B3"), ("run_swebench_eval.py", "opsguard")])
def test_drivers_are_offline_without_assets(name, arm, tmp_path):
    driver = [sys.executable, str(ROOT / "scripts/server" / name)]
    help_result = command([*driver, "--help"])
    assert help_result.returncode == 0 and "--resume" in help_result.stdout
    result = command([*driver, "--dry-run", "--output-dir", str(tmp_path / "no-write")])
    assert result.returncode == 0 and arm in result.stdout and "dry-run" in result.stdout
    assert not list(tmp_path.iterdir())
    assert command([*driver, "--dry-run", "--port", "8000"]).returncode != 0


def test_shell_syntax_and_offline_plans():
    server = ROOT / "scripts/server"
    for path in [*server.glob("*.sh"), *server.glob("*.sbatch")]:
        assert command(["bash", "-n", path]).returncode == 0
    sync = command(["bash", server / "sync_to_server.sh", "--dry-run"])
    assert sync.returncode == 0 and all(s in sync.stdout for s in
        ("rsync", "--exclude=.git", "--exclude=runs/", "--exclude=.venv/", "__pycache__", "analyze_results.py", ".whl"))
    for path in server.glob("*.sbatch"):
        assert "#SBATCH --gres=gpu:2" in path.read_text()
        result = command(["bash", path, "--dry-run"], OPSGUARD_PORT="18110")
        assert result.returncode == 0 and "--port 18110" in result.stdout and "--max-model-len 32768" in result.stdout
        assert command(["bash", path, "--dry-run"], OPSGUARD_PORT="8000").returncode != 0
    gemma = command(["bash", server / "run_gemma4_ablation.sh", "--dry-run"])
    assert gemma.returncode == 0 and "swegemma eval --sandbox subprocess" in gemma.stdout


def test_no_embedded_credentials_across_repository():
    secret = re.compile(
        r"""(?ix)(?:\b(?:[\w-]*_)?(?:password|passwd|api[_-]?key|token|secret|sshpass)["']?\s*[:=]\s*
        ["'][^"'{}$\s\[]+["']|^\s*(?:export\s+)?\w*(?:password|passwd|api_key|token|secret)\s*=\s*[a-z0-9_./+-]+\s*$
        |(?:password|passwd|api_key)=[\w.-]+['"]|https?://[^/\s:@]+:[^/@\s{$]+@
        |-----BEGIN\s(?:\w+\s)?PRIVATE\sKEY-----|\b(?:sk-|ghp_|github_pat_)[\w-]{20,}|sshpass\s+-p\s+)""")
    hits = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [
            d for d in dirs
            if d not in {".git", "runs", "data", "workspace", "reports", "logs", "models",
                         ".pytest_cache", "__pycache__", "node_modules"}
            and not d.startswith(".venv")
        ]
        for name in files:
            path = Path(folder) / name
            if path.is_symlink() or path.suffix.lower() in {".jpg", ".png", ".pdf"}:
                continue
            for n, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                if secret.search(line):
                    hits.append((path.relative_to(ROOT), n))
    assert hits == []


def test_gemma_resume_recovers_torn_patch_and_preserves_completed_tasks(tmp_path):
    identity = {"manifest_id": "m", "mode": "scripted", "grade_version": "swegemma-0.2.11"}
    write(tmp_path / "batch-0/identity.json", identity)
    lines(tmp_path / "batch-0/task_results.jsonl", {"instance_id": "old", "resolved": False},
          {"instance_id": "torn", "resolved": True, "agent_patch_size": 8})
    ids = ["old", "torn"]
    calls = []

    def fake(argv, check):
        calls.append(argv[argv.index("--task-ids")+1:])
        directory = Path(argv[argv.index("--results-dir")+1])
        lines(directory / "task_results.jsonl", {"instance_id": "torn", "resolved": False})

    def analyze(directory, reference):
        return {k: {"failure_class": "EMPTY_PATCH_NO_EDIT", "sequence": ""} for k in ids}

    for _ in range(2):
        gemma_matrix.run_cell(tmp_path, ids, ["swegemma", "eval"], identity, analyze, {}, fake)
    assert calls == [["torn"]]
    assert read(tmp_path / "summary.json") == {"total_tasks": 2, "resolved": 0}
    write(tmp_path / "batch-0/identity.json", dict(identity, manifest_id="foreign"))
    with pytest.raises(ValueError, match="manifest"):
        gemma_matrix.run_cell(tmp_path, ids, [], identity, analyze, {}, fake)


@pytest.mark.parametrize("variant", ["B0", "B1", "B2", "B3"])
def test_openrca_actual_prompt_tools_and_fixed_budget(tmp_path, monkeypatch, variant):
    from agent.core.run_context import RunContext
    from agent.evolution.registry import SkillRegistry

    policy = SkillRegistry(tmp_path / "policy").initialize().policy
    ctx = RunContext.create(tmp_path / "runs", evaluation=True)
    question = {"dataset": "Bank", "instruction": "diagnose"}
    calls = []

    def fake(endpoint, model, messages, tokens, timeout):
        calls.append(messages)
        assert ("mcp__ops__observe" in messages[0]["content"]) == (variant != "B0")
        if len(calls) % 2 == 1:
            return {"source": "metrics", "target": "", "query": ""}, 4
        return {"candidates": [[{"component": "api"}]]}, 9

    monkeypatch.setattr(rca, "chat", fake)
    plan = {"turns": 2, "max_tokens": 64, "endpoint": "offline", "model": "stub"}
    reply = asyncio.run(rca.predict(question, ctx, plan=plan, variant=variant, policy=policy))
    attempts = 1 if variant in ("B0", "B1") else 2
    assert len(ctx.observations) == attempts and reply["num_turns"] == attempts * 2
    assert reply["total_tokens"] == attempts * 13 and not reply["cost_known"]


def test_external_endpoint_transport_and_compatibility(monkeypatch):
    import httpx

    url = "https://provider.invalid/v1"
    assert common.resolve_endpoint("18110", "") == common.endpoint(18110)
    assert common.resolve_endpoint(8000, url + "//") == url
    with pytest.raises(ValueError):
        common.resolve_endpoint(8000)
    with pytest.raises(ValueError):
        common.resolve_endpoint(18100, "file:///tmp")
    with pytest.raises(ValueError, match="loopback"):
        common.chat(url, "model", [], 100, 3)

    calls = []
    delays = []
    responses = iter([None, 503, 400, 200, 200, 200])

    def post(path, **kwargs):
        calls.append((path, kwargs))
        status = next(responses)
        if status is None:
            raise httpx.ConnectError("interrupted")
        data = {"choices": [{"message": {"content": '```json\n{"a":{"b":1}}\n```'}}], "usage": {"total_tokens": 9}}
        if status == 400:
            data = {"error": "unsupported response_format"}
        return httpx.Response(status, json=data, request=httpx.Request("POST", path))

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(common.time, "sleep", delays.append)
    monkeypatch.delenv("OPSGUARD_USE_ENV_PROXY", raising=False)
    keys = ("OPSGUARD_API_KEY", "OPSGUARD_VLLM_API_KEY", "OPENAI_API_KEY")
    for name in keys:
        monkeypatch.setenv(name, os.urandom(16).hex())
    assert common.chat(url, "other", [], 100, 3, allow_external=True) == ({"a": {"b": 1}}, 9)
    assert len(delays) == 2 and all(path == url + "/chat/completions" for path, _ in calls)
    assert ["response_format" in req["json"] for _, req in calls] == [True, True, True, False]
    assert not any(req["trust_env"] for _, req in calls)
    assert calls[-1][1]["headers"]["Authorization"].split()[-1] == os.getenv(keys[0])
    monkeypatch.setenv("OPSGUARD_USE_ENV_PROXY", "1")
    monkeypatch.delenv(keys[0])
    common.chat(url, "other", [], 100, 3, allow_external=True)
    assert calls[-1][1]["trust_env"] and calls[-1][1]["headers"]["Authorization"].split()[-1] == os.getenv(keys[1])
    monkeypatch.delenv(keys[1])
    common.chat(common.endpoint(18100), "other", [], 100, 3)
    assert not calls[-1][1]["trust_env"] and calls[-1][1]["headers"]["Authorization"].split()[-1] == os.getenv(keys[2])


@pytest.mark.parametrize("status,attempts", [(429, 3), (502, 3), (504, 3), (400, 2), (401, 1)])
def test_external_retry_limits(monkeypatch, status, attempts):
    import httpx

    calls = []

    def post(url, **kwargs):
        calls.append(kwargs)
        return httpx.Response(status, text="response_format", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(common.time, "sleep", lambda delay: None)
    with pytest.raises(httpx.HTTPStatusError):
        common.chat("http://provider.invalid/v1", "model", [], 100, 3, allow_external=True)
    assert len(calls) == attempts


@pytest.mark.parametrize("driver", ["run_swebench_eval.py", "run_openrca_ablation.py", "gemma_matrix.py"])
def test_external_dry_runs(driver):
    args = [sys.executable, ROOT / "scripts/server" / driver, "--dry-run", "--model", "other-model"]
    url = "https://provider.invalid/v1"
    result = command([*args, "--api-base", url + "/"], OPSGUARD_PORT="8000")
    assert result.returncode == 0 and "other-model" in result.stdout and url in result.stdout
    assert command(args, OPSGUARD_PORT="8000", OPSGUARD_API_BASE="").returncode != 0


def test_swebench_external_model_in_plan_call_and_predictions(tmp_path, monkeypatch):
    url = "https://provider.invalid/v1"
    args = SimpleNamespace(subset="lite", output_dir=tmp_path / "out", port=8000, model="other",
                           api_base=url + "/", turns=2, max_tokens=32, resume=False)
    calls = []

    def fake(endpoint, model, messages, tokens, timeout, *, allow_external):
        calls.append((endpoint, model, allow_external))
        return {"action": "submit"}, None

    def predict(arm, public, plan):
        return swe.opsguard(public["problem_statement"], tmp_path, plan)

    monkeypatch.setattr(swe, "chat", fake)
    swe.evaluate(args, [dict(instance_id="repo__task", problem_statement="fix")], predictor=predict)
    assert calls == [(url, "other", True)] * 2
    assert read(args.output_dir / "opsguard/predictions.jsonl")["model_name_or_path"] == "opsguard-other"


def test_gemma_model_override_is_staged(tmp_path, monkeypatch):
    out = tmp_path / "out"
    lines(tmp_path / "tasks.jsonl", *[dict(instance_id=f"x{i}", repo="repo") for i in range(129)])
    model = "org/model"
    url = "https://provider.invalid/v1"
    seen = []

    def inspect(directory, ids, cmd, identity, *args):
        submission = Path(cmd[cmd.index("--submission-dir") + 1])
        assert submission.is_relative_to(out)
        assert os.getenv("MODEL_PROXY_URL") == url
        paths = [submission / "agent.yaml"]
        if identity["variant"] == "C5":
            paths.append(submission / "sub_agents/code_analyzer.yaml")
        for path in paths:
            assert f"model: {json.dumps(model)}" in path.read_text()
        seen.append(submission)

    monkeypatch.setattr(sys, "argv", ["gemma_matrix", "--data-root", str(tmp_path), "--output-dir", str(out),
                                     "--model", model, "--api-base", url])
    monkeypatch.setattr(gemma_matrix, "run_cell", inspect)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    gemma_matrix.main(evaluator=inspect)
    assert len(seen) == 10 and not any(path.exists() for path in seen)
    assert read(out / "manifest.json")["model"] == model


@pytest.mark.parametrize("instruction,count", [
    ("diagnose", None), ("12 failures", None), ("a single system failure", 1), ("ONE recorded failure", 1),
    ("a failure", 1), ("two system failures", 2), ("2 recorded failures", 2),
    ("Three failures", 3), ("3 system failures", 3),
])
def test_openrca_public_fault_count(instruction, count):
    assert rca.parse_question_contract(instruction) == count


def test_openrca_canonical_candidates_and_utc8_summary():
    action = {"candidates": [[
        dict(component="node-6.productcatalogservice2-0", reason=" Container  cpu LOAD ", datetime="2021-03-24T12:36:00"),
        dict(component="node-5.adservice-0", reason="NODE cpu spike", datetime="2021-03-24 12:36"),
    ], [dict(component="Frontend2-0"), dict(component="adservice-0"), dict(component="NODE-2")]]}
    result, error = rca.normalize_and_validate_candidates(action, "Market", 2)
    assert error is None and result["candidates"][0] == [
        dict(component="productcatalogservice", reason="container CPU load", datetime="2021-03-24 12:36:00"),
        dict(component="node-5", reason="node CPU spike", datetime="2021-03-24 12:36:00"),
    ]
    assert [row["component"] for row in result["candidates"][1]] == ["frontend", "adservice", "node-2"]
    assert action["candidates"][0][0]["component"].startswith("node-6.")
    for system, component, reason in (("Bank", "Mysql02", "high disk I/O read usage"),
                                      ("Telecom", "db_013", "CPU fault")):
        flat = {"candidates": [dict(component=component.swapcase(), reason=reason.lower())]}
        assert rca.normalize_and_validate_candidates(flat, system, 1) == (
            {"candidates": [[dict(component=component, reason=reason)]]}, None)
    times = {k: 1_600_000_000 for k in ("first_anomaly_ts", "onset_ts", "in_window_changepoint_ts",
                                        "peak_ts", "extreme_ts", "timestamp", "t_start", "normal_start", "t_end")}
    source = {"structured_summary": {"ranking": [times] * 8, "component_anomalies": [times]}}
    view = json.loads(rca._observation_prompt(source))["structured_summary"]
    assert all(view["component_anomalies"][0][f"{k}_utc8"] == "2020-09-13 20:26:40" for k in times)
    assert len(source["structured_summary"]["ranking"]) == 8


def test_openrca_retry_and_second_attempt_audit(monkeypatch):
    question = {"dataset": "Market/cloudbed-1", "instruction": "two recorded failures"}
    fault = {"component": "node-6.frontend2-0", "reason": "container cpu LOAD"}
    node = {"component": "node-5.adservice-0", "reason": "NODE CPU SPIKE"}
    actions = iter([[fault], [[fault, node]], [[fault, dict(node, reason="bad")]], [[fault, node]]])
    calls = []

    def fake(endpoint, model, messages, tokens, timeout, *, allow_external):
        assert allow_external
        calls.append(messages)
        return {"candidates": next(actions)}, 5

    monkeypatch.setattr(rca, "chat", fake)
    plan = dict(turns=2, max_tokens=64, endpoint="https://provider.invalid", external_api=True, model="m")
    ctx = SimpleNamespace(remaining_seconds=lambda: 10)
    reply = asyncio.run(rca.predict(question, ctx, plan=plan, variant="B3", policy=Policy({})))
    assert "expected_simultaneous_faults" not in question
    assert json.loads(calls[0][1]["content"])["expected_simultaneous_faults"] == 2
    assert "Independent Causal & Onset Audit" in calls[2][-1]["content"]
    for messages in calls[1::2]:
        error = json.loads(messages[-2]["content"])["validation_error"]
        assert "2" in error and "POSSIBLE ROOT CAUSE REASONS" in error
    assert reply["total_tokens"] == 20 and reply["structured"]["candidates"] == [[
        dict(component="frontend", reason="container CPU load"), dict(component="node-5", reason="node CPU spike")]]


@pytest.mark.parametrize("instruction,turns,second,used", [
    ("diagnose", 3, {}, 1), ("two failures", 1, {}, 1), ("two failures", 2, {}, 2),
    ("two failures", 4, {"candidates": [{"component": "tomcat02"}]}, 2),
])
def test_openrca_guard_budget_and_fallback(monkeypatch, instruction, turns, second, used):
    actions = iter([{"candidates": [{"component": "tomcat02"}]}, second])
    monkeypatch.setattr(rca, "chat", lambda *args: (next(actions), 1))
    ctx = SimpleNamespace(remaining_seconds=lambda: 10)
    plan = dict(turns=turns, max_tokens=64, endpoint="offline", model="m")
    reply = asyncio.run(rca.predict(dict(dataset="Bank", instruction=instruction), ctx,
                                    plan=plan, variant="B0", policy=None))
    assert reply["num_turns"] == used and reply["structured"] == {"candidates": [[{"component": "Tomcat02"}]]}


def test_openrca_teacher_dev_only_retrieval_and_safe_fallback(registry, monkeypatch):
    parent = registry.current()
    traces = tuple(Trace("dev_50", f"run-{i}", str(i), "UNBACKED_GUESS", "Market/cloudbed-1", ("metrics",), ())
                   for i in range(2))
    pattern = FailurePattern("UNBACKED_GUESS", traces, (None, None))
    dev = {t.task_id: {"alert": {"instruction": "Check downstream traces", "scoring_points": "hidden answer"},
                       "snapshot": {"private": "hidden snapshot"}} for t in traces}
    calls = []
    advice = dict(recommended_observations=["Check leaf_error_count in traces"], pitfall_to_avoid="Avoid caller bias",
                  applicability_boundary="Only for completed calls")
    responses = iter([advice, {}, dict(advice, pitfall_to_avoid="curl"), dict(advice, pitfall_to_avoid=ops_tools.OBSERVE_TOOL)])

    def fake(endpoint, model, messages, tokens, timeout, **options):
        calls.append((endpoint, model, messages, options))
        return next(responses), None

    monkeypatch.setattr(rca, "chat", fake)
    scripted = rca._proposals([pattern], parent, dev, {"mode": "scripted"})
    assert not calls
    edit, card = scripted
    assert edit.target_skill == "dependency-error" and len(edit.diff_or_entry.after.splitlines()) <= 12
    policy = apply_proposal(apply_proposal(parent.policy, edit), card)
    assert policy.skills["dependency-error/SKILL.md"].startswith(parent.policy.skills["dependency-error/SKILL.md"])
    for dataset in ("Bank", "Market/cloudbed-1", "Telecom"):
        prompt = cheatsheet_prompt(policy, {"dataset": dataset, "instruction": "diagnose"})
        assert "causal_suspects" in prompt and "onset_ts_utc8" in prompt and "node-X" in prompt
        assert ops_tools.OBSERVE_TOOL not in prompt and "hidden" not in prompt
    args = SimpleNamespace(model="student", port=18100, proposer_model="teacher",
                           proposer_api_base="https://teacher.invalid/v1/")
    plan = dict(rca._model_plan(args), mode="live_llm")
    _, generated = rca._proposals([pattern], parent, dev, plan)
    endpoint, model, messages, options = calls[0]
    assert (endpoint, model, options) == ("https://teacher.invalid/v1", "teacher", {"allow_external": True})
    assert "hidden" not in str(messages) and "run-0" not in str(messages)
    assert json.loads(messages[1]["content"])["symptoms"][0]["missing_sources"] == ["logs", "traces"]
    assert "leaf_error_count" in cheatsheet_prompt(apply_proposal(parent.policy, generated), {"dataset": "Bank"})
    for _ in range(3):
        assert rca._proposals([pattern], parent, dev, plan) == scripted
    bad = Trace("val_35", "run-x", "0", "UNBACKED_GUESS", "Bank", (), ())
    with pytest.raises(DataLeakageError):
        rca._proposals([FailurePattern(pattern.failure_class, (bad, *traces), ())], parent, dev, plan)
    assert len(calls) == 4


def test_openrca_fallback_cards_compose_for_different_failures(registry):
    parent = registry.current()
    dev = {k: {"alert": {"instruction": "diagnose", "dataset": "Bank"}} for k in ("x", "y", "z")}
    patterns = []
    for failure, task in zip(("UNBACKED_GUESS", "WRONG_SERVICE_OR_KIND", "SCHEMA_OR_DEGRADED"), dev):
        trace = Trace("dev_50", task, task, failure, "Bank", ("metrics",), ())
        contrast = Trace("dev_50", "pass", "other", "PASSED", "Bank", ("traces",), ())
        patterns.append(FailurePattern(failure, (trace,), (contrast,)))
    policy = parent.policy
    for proposal in rca._proposals(patterns, parent, dev):
        policy = apply_proposal(policy, proposal)
    assert len(policy.entries) == 3
    prompt = cheatsheet_prompt(policy, {"dataset": "Bank"})
    assert all(field in prompt for field in ("causal_suspects", "onset_ts_utc8", "node-X", "simultaneous"))


def test_openrca_teacher_endpoint_defaults_and_local_override(registry, monkeypatch):
    args = SimpleNamespace(model="student", port=18100)
    assert rca._model_plan(args) == {"model": "student", "endpoint": common.endpoint(18100)}
    args.api_base = "https://provider.invalid/v1/"
    traces = tuple(Trace("dev_50", k, k, "UNBACKED_GUESS", "Bank", (), ()) for k in ("x", "y"))
    pattern = FailurePattern("UNBACKED_GUESS", traces, (None, None))
    dev = {t.task_id: {"alert": {"instruction": "diagnose"}} for t in traces}
    calls = []

    def offline(endpoint, model, messages, tokens, timeout, **kwargs):
        calls.append((endpoint, model, kwargs))
        raise ConnectionError

    monkeypatch.setattr(rca, "chat", offline)
    parent = registry.current()
    expected = rca._proposals([pattern], parent, dev)
    for port in (None, 18102):
        args.proposer_port = port
        plan = dict(rca._model_plan(args), mode="live_llm")
        assert rca._proposals([pattern], parent, dev, plan) == expected
    assert calls == [("https://provider.invalid/v1", "student", {"allow_external": True}),
                     (common.endpoint(18102), "student", {})]
    args.proposer_port = 8000
    with pytest.raises(ValueError):
        rca._model_plan(args)
