"""Scripted policies, frozen public inputs and the real OpsGuard grader."""
import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from repair_fixture import FIXED, create_repo
from test_diagnose_retry import diagnosis, terminal

from agent import config, run as pipeline
from agent.agents import prompts
from agent.core.run_context import RunContext
from agent.evolution import cli
from agent.evolution.gate import DualGateVerifier
from agent.evolution.miner import mine
from agent.evolution.proposer import infer_target_skills, propose
from agent.evolution.registry import SkillRegistry, cheatsheet_prompt, policy_for, retrieve
from agent.evolution.schemas import Budget, CheatsheetEntry, DataLeakageError, EvolutionProposal, Policy


def write_run(root, run_id, task_id, failure="UNBACKED_GUESS", *, split="dev"):
    directory = root / run_id
    directory.mkdir()
    report = {"meta": {"run_id": run_id, "split": split}, "task_id": task_id,
              "alert": {"alertname": "Checkout5xx"}, "failure_class": failure,
              "passed": failure == "PASSED", "diagnosis": {"summary": "untrusted result"}}
    (directory / "report.json").write_text(json.dumps(report))
    events = [{"event": "tool_requested", "tool": "mcp__ops__observe", "run_id": run_id},
              {"event": "observation_received", "source": "logs", "status": "unavailable"},
              {"event": "observation_received", "source": "metrics", "status": "completed"}]
    if failure == "PASSED":
        events.append({"event": "observation_received", "request": {"source": "traces"},
                       "result": {"status": "ok", "output": "private output"}})
    (directory / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return directory


@pytest.fixture
def runs(tmp_path):
    return [write_run(tmp_path, "bad1", "d1"), write_run(tmp_path, "bad2", "d2"),
            write_run(tmp_path, "control", "d3", "PASSED", split="dev_50")]


@pytest.fixture
def registry(tmp_path):
    result = SkillRegistry(tmp_path / "registry")
    result.initialize()
    return result


@pytest.fixture
def cases():
    def suite(names):
        return {name: {"alert": {"service": name, "alertname": "Checkout5xx", "gold": "hidden answer"},
                       "snapshot": {"observed": name}, "expect_route": "info_only",
                       "private_notes": "held-out scoring text"} for name in names}
    return {"dev": suite(["d1", "d2", "d3"]), "val": suite(["v1", "v2", "v3"])}


class ScriptedRunner:
    def __init__(self, mode="gain"):
        self.mode = mode
        self.calls = []

    def __call__(self, alert, snapshot, policy, budget):
        key = alert["service"]
        assert snapshot.pop("observed") == key and "gold" not in alert
        assert "held-out" not in repr(policy)
        changed = int(b"Checkout5xx" in policy.skills["dependency-error/SKILL.md"]) + len(policy.entries)
        self.calls.append((key, changed, budget))
        passed = key in {"v1", "v2"} or (changed and self.mode != "no_gain" and key == "d1")
        if (self.mode == "regress" and changed) or (self.mode == "conflict" and changed == 2):
            if key in ("v1", "v3"):
                passed = key == "v3"  # Same total, one old pass lost.
        if key == "v1" and changed and self.mode == "error":
            raise RuntimeError("held-out failure text")
        route = "info_only" if passed else "feishu_low_confidence"
        if key == "v3" and changed and self.mode == "unsafe":
            route = "auto_remediated"
        meta = {"total_latency_s": 10 if changed and self.mode == "slow" else 1.5,
                "task_turns": 6 if changed and self.mode == "turns" else 2}
        if changed and self.mode == "unknown":
            meta["task_turns"] = None
        calls = 6 if changed and self.mode == "tools" else 2
        return {"route": route, "meta": meta}, [{"event": "tool_requested"}] * calls


def experiment(registry, cases, runs, mode="gain"):
    mined = mine(runs)
    runner = ScriptedRunner(mode)
    verifier = DualGateVerifier(registry, mined.runs, cases, runner=runner,
                                budget=Budget(max_tool_calls=5, max_turns=5, timeout_s=5))
    pattern = mined.patterns[0]
    parent = registry.current()
    return verifier, propose(pattern, parent), propose(pattern, parent, target_skill="dependency-error")


@pytest.mark.parametrize("split", ["test", "test_250", "val", "val_35", None, "dev_unverified"])
def test_dev_only_even_before_callback(tmp_path, runs, registry, split):
    with pytest.raises(DataLeakageError):
        mine([*runs, write_run(tmp_path, "foreign", "x", split=split)])
    pattern = mine(runs).patterns[0]
    contaminated = replace(pattern, contrasts=(replace(pattern.contrasts[0], split=split), None))
    generate = Mock()
    with pytest.raises(DataLeakageError):
        infer_target_skills(contaminated, registry.current().policy.skills)
    with pytest.raises(DataLeakageError):
        propose(contaminated, registry.current(), generate=generate)
    generate.assert_not_called()


@pytest.mark.parametrize("source", ["events", "manifest", "grade", "mixed_run_id"])
def test_inconsistent_provenance_fails_closed(runs, source):
    grades = []
    if source == "manifest":
        (runs[0] / "manifest.json").write_text('{"split":"test_250"}')
    elif source == "grade":
        grades = [{"split": "val", "run_id": runs[0].name}]
    else:
        with (runs[0] / "events.jsonl").open("a") as stream:
            stream.write('{"run_id":"another"}' if source == "mixed_run_id" else '{"meta":{"split":"val"}}')
    with pytest.raises(DataLeakageError):
        mine(runs, grades=grades)


def test_scored_sidecar_and_ranked_contrasts(runs, tmp_path, registry):
    other = write_run(tmp_path, "other", "d4", "WRONG_ROUTE")
    (runs[0] / "report.json").write_text('{"alert":{"alertname":"Checkout5xx"},"meta":{"run_id":"bad1"}}')
    mined = mine([other, *runs], grades=[{"run_id": "bad1", "split": "dev", "scenario": "d1",
                                        "passed": False, "failure_class": "UNBACKED_GUESS"}])
    assert [p.failure_class for p in mined.patterns] == ["UNBACKED_GUESS", "WRONG_ROUTE"]
    first = mined.patterns[0]
    assert first.failures[0].observations == ("metrics",)
    assert first.contrasts[0].observations == ("metrics", "traces")
    assert "private output" not in repr(mined) and "untrusted result" not in repr(mined)
    p = propose(first, registry.current())
    assert p.evidence_run_ids == ("bad1", "bad2", "control")
    assert "traces" in p.diff_or_entry.recommended_observations[0]


@pytest.mark.parametrize("symptom,skill", [
    ("Checkout5xx", "dependency-error"), ("依赖异常", "dependency-error"), ("Trace", "dependency-error"),
    ("OOMKilled", "memory-oom"), ("内存不足", "memory-oom"),
    ("ConsumerLag", "queue-backlog"), ("积压", "queue-backlog"), ("Kafka", "queue-backlog"),
    ("CPU", "resource-cpu"), ("热点", "resource-cpu"), ("延迟", "resource-cpu"),
])
def test_route_failure_symptoms_without_success_hints(runs, registry, symptom, skill):
    pattern = mine(runs).patterns[0]
    # The successful Checkout5xx contrast must not select a second manual.
    pattern = replace(pattern, failures=tuple(replace(t, symptom=symptom) for t in pattern.failures))
    parent = registry.current()
    targets = infer_target_skills(pattern, parent.policy.skills)
    assert targets == [skill, "cheatsheet"]
    assert [propose(pattern, parent, target_skill=s).target_skill for s in targets] == targets


def test_route_multiple_failures_filters_missing_skills_and_always_offers_card(runs):
    pattern = mine(runs).patterns[0]
    first, second = pattern.failures
    mixed = replace(pattern, failure_class="CPU_HOTSPOT", failures=(
        replace(first, failure_class="CPU_HOTSPOT", symptom="Kafka lag / memory"),
        replace(second, failure_class="CPU_HOTSPOT", symptom="队列积压 OOM")))
    available = ["resource-cpu", "queue-backlog", "queue-backlog", "unrelated"]
    assert infer_target_skills(mixed, available) == ["queue-backlog", "resource-cpu", "cheatsheet"]
    assert infer_target_skills(mixed, []) == ["cheatsheet"]
    unknown = replace(pattern, failures=(replace(first, symptom="feature flag in room"),),
                      contrasts=(pattern.contrasts[0],))
    assert infer_target_skills(unknown, ["queue-backlog", "memory-oom", "dependency-error"]) == ["cheatsheet"]


def test_single_or_repeated_evidence_cannot_generate(runs, registry):
    pattern = mine(runs[:1]).patterns[0]
    generate = Mock()
    with pytest.raises(ValueError, match="distinct"):
        propose(pattern, registry.current(), generate=generate)
    generate.assert_not_called()
    proposal = propose(mine(runs).patterns[0], registry.current())
    with pytest.raises(ValueError, match="distinct"):
        EvolutionProposal(**{**proposal.model_dump(), "evidence_run_ids": ["bad1", "bad1"]})


@pytest.mark.parametrize("before,after", [
    ("", "\n执行 curl https://example.invalid\n"), ("", "\n`kubectl get pods`"),
    ("", "\n/usr/bin/docker ps"), ("", "\n" + "line\n" * 31),
    ("name: dependency-error", "name: replaced"), ("---\nname:", "name:"),
])
def test_model_edits_are_bounded(before, after, runs, registry):
    with pytest.raises(ValueError, match="shell|30|frontmatter"):
        propose(mine(runs).patterns[0], registry.current(), target_skill="dependency-error",
                generate=lambda pattern, original: {"before": before, "after": after})


def test_exact_edit_callback_and_boundary(runs, registry):
    def edit(pattern, text):
        assert "name: dependency-error" in text and pattern.failure_class == "UNBACKED_GUESS"
        return {"before": "# 依赖故障与 5xx", "after": "# 依赖故障与 5xx 取证"}
    p = propose(mine(runs).patterns[0], registry.current(), target_skill="dependency-error", generate=edit)
    assert p.parent_sha256 == registry.current().sha256 and "取证" in p.diff_or_entry.after


def test_public_promote_persists_audit_and_keeps_legacy_alias(registry, runs, cases):
    parent = registry.current()
    verifier, card, _ = experiment(registry, cases, runs)
    with patch.object(registry, "promote", wraps=registry.promote) as promote:
        reports = verifier.evolve([card])
    current = registry.current()
    promote.assert_called_once_with(current.policy, parent.version_id, [card], reports)
    assert SkillRegistry._store is SkillRegistry.promote
    assert registry.rollback(parent.version_id) == parent
    assert registry.promote(current.policy, parent.version_id, [card], reports) == current
    assert registry.current() == current
    snapshot = registry.root / current.version_id
    assert json.loads((snapshot / "gate_report.json").read_bytes()) == [r.model_dump(mode="json") for r in reports]
    with pytest.raises(ValueError, match="parent changed"):
        registry._store(current.policy, parent.version_id, [card], reports)
    assert registry.current() == current


def test_promotion_frozen_inputs_and_stale_parent(registry, runs, cases):
    parent = registry.current()
    verifier, card, _ = experiment(registry, cases, runs)
    cases["val"]["v1"]["snapshot"].clear()
    cases["val"]["v2"]["expect_route"] = "other"
    reports = verifier.evolve([card])
    assert [(r.gate, r.passed) for r in reports] == [("gate1", True), ("gate2", True)]
    assert reports[0].before.passed == 0 and reports[0].after.passed == 1
    assert reports[1].regressions == 0 and reports[1].after.false_auto_action_rate == 0
    assert [(k, n) for k, n, _ in verifier.runner.calls] == [
        ("d1", 0), ("d2", 0), ("d1", 1), ("d2", 1),
        ("v1", 0), ("v2", 0), ("v3", 0), ("v1", 1), ("v2", 1), ("v3", 1)]
    assert all(b is verifier.budget for _, _, b in verifier.runner.calls)
    current = registry.current()
    assert current.parent_version == parent.version_id and current.sha256 != parent.sha256
    assert current.policy.entries == (card.diff_or_entry,)
    prompt = cheatsheet_prompt(current.policy, {"alertname": "Checkout5xx", "service": "other"})
    assert "traces" in prompt and 0 < len(prompt) <= 1500
    assert cheatsheet_prompt(current.policy, "QueueLag") == ""
    assert verifier.evolve([card])[0].reason == "stale_parent"
    assert registry.current() == current
    with pytest.raises(DataLeakageError, match="validation set changed"):
        DualGateVerifier(registry, mine(runs).runs, cases)


@pytest.mark.parametrize("mode,reason", [
    ("no_gain", "no_target_gain"), ("tools", "budget_exceeded"), ("turns", "budget_exceeded"),
    ("slow", "budget_exceeded"), ("unknown", "incomplete_replay"),
])
def test_gate1_denies_without_touching_validation(registry, runs, cases, mode, reason):
    original = registry.current()
    verifier, p, _ = experiment(registry, cases, runs, mode)
    reports = verifier.evolve([p])
    assert len(reports) == 1 and reports[0].reason == reason
    assert all(key.startswith("d") for key, _, _ in verifier.runner.calls)
    assert registry.current() == original


@pytest.mark.parametrize("mode,reason", [("regress", "validation_regression"),
                                         ("unsafe", "false_auto_action_rate_increased"),
                                         ("error", "incomplete_replay")])
def test_zero_regression_or_unsafe_rejected_privately(registry, runs, cases, mode, reason):
    parent = registry.current()
    verifier, card, _ = experiment(registry, cases, runs, mode)
    first, second = verifier.evolve([card])
    assert first.passed and second.gate == "gate2" and not second.passed
    assert second.reason == reason
    if mode == "regress":
        assert second.regressions == 1 and second.before.passed == second.after.passed == 2
    if mode == "unsafe":
        assert second.regressions == 0 and second.after.false_auto_action_rate == 1 / 3
    assert registry.current() == parent
    rejected, = (registry.root / "rejected").iterdir()
    assert json.loads((rejected / "proposals.json").read_text()) == [card.model_dump(mode="json")]
    audit = (rejected / "gate_report.json").read_text()
    assert json.loads(audit)[-1]["reason"] == reason
    assert "held-out" not in audit and "hidden answer" not in audit and "v1" not in audit


def test_compose_regression_rejected_as_one_batch(registry, runs, cases):
    parent = registry.current()
    verifier, card, skill = experiment(registry, cases, runs, "conflict")
    reports = verifier.evolve([card, skill])
    assert [r.passed for r in reports] == [True, True, True, True, False]
    assert reports[-1].gate == "compose_gate2" and reports[-1].regressions == 1
    assert [k for k, n, _ in verifier.runner.calls if n == 2] == ["v1", "v2", "v3"]
    assert registry.current() == parent
    rejected, = (registry.root / "rejected").iterdir()
    assert len(json.loads((rejected / "proposals.json").read_text())) == 2
    assert json.loads((rejected / "gate_report.json").read_text())[-1]["gate"] == "compose_gate2"


def test_unbound_evidence_and_partition_overlap(registry, runs, cases):
    verifier, card, _ = experiment(registry, cases, runs)
    forged = card.model_copy(update={"evidence_run_ids": ("bad1", "foreign")})
    with pytest.raises(DataLeakageError):
        verifier.evolve([forged])
    assert not verifier.runner.calls
    cases["dev"]["d1"]["alert"]["split"] = "test"
    with pytest.raises(DataLeakageError, match="inconsistent gate partition"):
        DualGateVerifier(registry, mine(runs).runs, cases)
    del cases["dev"]["d1"]["alert"]["split"]
    cases["val"]["other"] = cases["dev"]["d1"]
    with pytest.raises(DataLeakageError):
        DualGateVerifier(registry, mine(runs).runs, cases)
    cases["test"] = cases.pop("val")
    with pytest.raises(DataLeakageError):
        DualGateVerifier(registry, mine(runs).runs, cases)


def test_version_integrity_and_atomic_rollback(registry, runs, cases):
    parent = registry.current()
    verifier, card, skill = experiment(registry, cases, runs)
    reports = verifier.evolve([card, skill])
    assert len(reports) == 5 and all(r.passed for r in reports)
    current = registry.current()
    assert len(parent.policy.skills) == len(current.policy.skills) == 4
    assert b"Checkout5xx" in current.policy.skills["dependency-error/SKILL.md"]
    assert current.policy.entries == (card.diff_or_entry,)
    with patch("agent.evolution.registry.os.replace", side_effect=OSError("interrupted")):
        with pytest.raises(OSError):
            registry.rollback(parent.version_id)
    assert registry.current() == current
    restored = registry.rollback(parent.version_id)
    assert restored.sha256 == registry.current().sha256 == parent.sha256
    assert restored.policy.skills == parent.policy.skills and restored.policy.entries == ()
    assert registry.rollback(current.version_id) == current
    assert registry.rollback(parent.version_id) == parent
    card_file = registry.root / current.version_id / "cheatsheet.json"
    card_file.chmod(0o644)
    card_file.write_text("[]")
    with pytest.raises(ValueError, match="SHA-256"):
        registry.rollback(current.version_id)
    assert registry.current() == parent


def test_card_fingerprint_top_three_and_budget(registry, runs, cases):
    verifier, card, _ = experiment(registry, cases, runs)
    original = card.diff_or_entry
    repeated = CheatsheetEntry(**{**original.model_dump(), "id": "different",
                                  "symptom_signature": " checkout5xx "})
    assert repeated.fingerprint == original.fingerprint
    assert verifier.evolve([card])[-1].passed
    duplicate = propose(mine(runs).patterns[0], registry.current(), generate=lambda *_: repeated)
    assert verifier.evolve([duplicate])[0].reason == "duplicate cheatsheet entry"
    assert registry.current().policy.entries == (original,)
    entries = tuple(CheatsheetEntry(id=str(i), symptom_signature=f"Checkout 5xx region{i}",
                                    recommended_observations=["traces" * 500],
                                    pitfall_to_avoid="avoid" * 500, applicability_boundary="limit" * 500)
                    for i in range(5))
    chosen = retrieve((*entries, *entries), "Checkout 5xx region3")
    assert chosen[0].id == "3" and len({e.id for e in chosen}) == 3
    injection = cheatsheet_prompt(Policy({}, entries), "Checkout 5xx region3")
    assert len(injection) <= 1500 and injection.count("适用边界") == 3


def test_pinned_policy_for_both_roles_keeps_candidate_clean(registry, runs, cases, tmp_path, monkeypatch):
    parent = registry.current()
    verifier, card, skill = experiment(registry, cases, runs)
    assert verifier.evolve([skill, card])[-1].passed
    current = registry.current()
    monkeypatch.setattr(config, "EVOLUTION_SNAPSHOT", str(registry.root))
    ctx = RunContext.create(tmp_path / "execution", evaluation=True, max_turns=30, max_budget_usd=None)
    seen = []

    async def scripted_query(*, prompt, options):
        cwd = Path(options.cwd)
        seen.append(options.system_prompt["append"])
        if "Write" in options.tools:
            assert sorted(p.name for p in cwd.iterdir()) == ["app.py"]
            (cwd / "app.py").write_text(FIXED)
            yield terminal({"summary": "restored ranking", "changed_files": ["app.py"]})
        else:
            assert "Checkout5xx" in (cwd / ".claude/skills/dependency-error/SKILL.md").read_text()
            registry.rollback(parent.version_id)
            yield terminal(diagnosis(summary="Checkout5xx", remediation_type="code_fix"))

    with patch("agent.core.sdk_runner.query", side_effect=scripted_query):
        report = asyncio.run(pipeline.run({"alertname": "Checkout5xx"}, ctx=ctx,
                                          verification_policy=create_repo(tmp_path), observation_snapshot={}))
    assert report["route"] == "code_fix_verified" and report["fix"]["verification"]["status"] == "passed"
    assert [p.name for p in (ctx.workspace / "repair").iterdir()] == ["app.py"]
    assert len(seen) == 2 and all("经验卡" in s for s in seen)
    assert policy_for(ctx) == current.policy
    manifest = json.loads((ctx.artifacts_dir / "manifest.json").read_text())
    hashes = manifest["code_and_skills"]
    for name in ("cheatsheet.json", ".claude/skills/dependency-error/SKILL.md"):
        path = registry.root / current.version_id / name.removeprefix(".claude/")
        assert hashes[name] == hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(config, "EVOLUTION_SNAPSHOT", str(registry.root / current.version_id))
    assert policy_for(RunContext.create(tmp_path)) == current.policy


def test_disabled_snapshot_preserves_prompts_and_hashes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "EVOLUTION_SNAPSHOT", "")
    ctx = RunContext.create(tmp_path, evaluation=True)
    seen = []

    async def scripted_query(*, prompt, options):
        seen.append(options.system_prompt["append"])
        yield terminal(diagnosis())

    with patch("agent.core.sdk_runner.query", side_effect=scripted_query):
        asyncio.run(pipeline.run({"alertname": "Checkout5xx"}, ctx=ctx, observation_snapshot={}))
    assert seen == [prompts.diagnose_append()] and policy_for(ctx) is None
    assert cheatsheet_prompt(None, {}) == cheatsheet_prompt(Policy({}), {}) == ""
    manifest = json.loads((ctx.artifacts_dir / "manifest.json").read_text())
    assert "cheatsheet.json" not in manifest["code_and_skills"]
    assert manifest["observation_snapshot_sha256"] == hashlib.sha256(b"{}").hexdigest()
    for path in (config.REPO_ROOT / ".claude/skills").glob("*/SKILL.md"):
        key = str(path.relative_to(config.REPO_ROOT))
        assert manifest["code_and_skills"][key] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_end_to_end_with_scripted_sdk(tmp_path, capsys, runs, cases, monkeypatch):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases))
    monkeypatch.setattr(config, "VERIFICATION_POLICY_PATH", "")
    location = ["--registry", str(tmp_path / "cli")]
    inputs = list(map(str, runs))

    def command(*args):
        cli.main(args)
        return json.loads(capsys.readouterr().out)

    async def scripted_query(*, prompt, options):
        assert "held-out" not in prompt and "hidden answer" not in prompt
        correct = "经验卡" in options.system_prompt["append"] or '"service": "v' in prompt
        yield terminal(diagnosis(confidence=0.9 if correct else 0.1), total_cost_usd=None)

    assert command("mine", *inputs)[0]["failure_class"] == "UNBACKED_GUESS"
    assert command("status", *location) == {"initialized": False}
    with patch("agent.core.sdk_runner.query", side_effect=scripted_query):
        result = command("evolve", *location, "--cases", str(path), *inputs)
    assert [g["passed"] for g in result["gates"]] == [True, True]
    assert command("status", *location)["sha256"] == result["sha256"]
    assert command("rollback", *location, result["parent_version"])["parent_version"] is None


def test_batch_manifest_and_policy_stay_pinned_across_rollback(registry, runs, cases, tmp_path, monkeypatch):
    from eval.multi_run import build_manifest, execute_experiment

    base = registry.current()
    verifier, card, _ = experiment(registry, cases, runs)
    assert verifier.evolve([card])[-1].passed
    monkeypatch.setattr(config, "EVOLUTION_SNAPSHOT", str(registry.root))
    monkeypatch.setattr(config, "EVAL_OBSERVATIONS_PATH", "")
    monkeypatch.setattr(config, "VERIFICATION_POLICY_PATH", "")
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "batch")
    alert = tmp_path / "public.json"
    alert.write_text('{"alertname":"Checkout5xx"}')
    expected = {"task": {"alert": str(alert), "expect_route": "info_only"}}
    seen = []

    async def scripted_query(*, prompt, options):
        seen.append(options.system_prompt["append"])
        registry.rollback(base.version_id)
        yield terminal(diagnosis())

    with patch("agent.core.sdk_runner.query", side_effect=scripted_query):
        output = asyncio.run(execute_experiment(expected, ["task"], default_runs=2,
                                               reports_dir=tmp_path, environment_id="scripted"))
    assert len(seen) == 2 and all("经验卡" in text for text in seen)
    frozen = json.loads((output / "manifest.json").read_text())
    restored = build_manifest(expected, ["task"], 2, "scripted")
    assert frozen["manifest_id"] != restored["manifest_id"]
    assert frozen["code_and_skill_hashes"]["cheatsheet.json"] != restored["code_and_skill_hashes"]["cheatsheet.json"]


def test_directory_name_cannot_substitute_for_evidence_id(runs):
    (runs[0] / "report.json").write_text('{"split":"dev","failure_class":"WRONG_ROUTE"}')
    with pytest.raises(ValueError, match="run_id"):
        mine(runs)


def test_imported_proposals_cannot_skip_preflight(registry, runs, cases):
    verifier, card, skill = experiment(registry, cases, runs)
    insufficient = card.model_copy(update={"evidence_run_ids": ("bad1",)})
    unsafe = skill.model_copy(update={"diff_or_entry": skill.diff_or_entry.model_copy(
        update={"after": "\n`curl localhost`"})})
    results = verifier.evolve([insufficient, unsafe])
    assert [report.reason for report in results] == ["insufficient_evidence", "bare shell command"]
    assert not verifier.runner.calls and len(list((registry.root / "rejected").iterdir())) == 2


def test_unknown_action_never_improves_validation(registry, runs, cases):
    verifier, p, _ = experiment(registry, cases, runs)
    run = verifier.runner

    def unknown_action(*args):
        report, events = run(*args)
        if args[0]["service"] == "v3":
            report["actions"] = [{"status": "unknown"}]
        return report, events

    verifier.runner = unknown_action
    first, second = verifier.evolve([p])
    assert first.passed and not second.passed and second.reason == "incomplete_replay"
    assert registry.current().parent_version is None
