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
from agent.integrations import ops_tools
from eval import grader, multi_run, openrca_runner, report_suite as suite
from scripts.server import gemma_matrix, run_openrca_ablation as rca, run_swebench_eval as swe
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
