"""Paired, fixed-budget replay. Expected answers stay on the scoring side."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from typing import Any

from agent import config
from agent.evolution.miner import DEV, Trace, require_dev
from agent.evolution.proposer import apply_proposal
from agent.evolution.registry import SkillRegistry
from agent.evolution.schemas import (
    Budget, DataLeakageError, EvolutionProposal, GateName, GateReport, Policy,
    ProbeStats, SkillVersionRecord,
)
from eval.grader import VERSION, grade

Record = dict[str, Any]
GateCases = Mapping[str, Mapping[str, Record]] | Path
FrozenCases = dict[str, tuple[Record, Record, Record]]
Runner = Callable[[Record, Record, Policy, Budget], tuple[Record, list[Record]]]


class ProbeInterrupted(RuntimeError):
    """A sanitized, retryable runner interruption that must not reject a proposal."""


def _digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _input(value: str | Record) -> Record:
    if isinstance(value, str):
        value = json.loads((config.REPO_ROOT / value).read_bytes())
    if not isinstance(value, dict):
        raise ValueError("expected an alert or observation snapshot object")
    return deepcopy(value)


def _freeze(cases: GateCases) -> tuple[FrozenCases, FrozenCases]:
    """Freeze disjoint replay inputs and keep expected answers on the grader side."""
    from agent.agents.diagnose import clean_alert

    if isinstance(cases, Path):
        cases = json.loads(cases.read_bytes())
    frozen: dict[str, FrozenCases] = {"dev": {}, "val": {}}
    seen: dict[str, str] = {}
    for split, rows in cases.items():
        if split not in (*DEV, "val", "val_35"):
            raise DataLeakageError("unsupported gate partition")
        side = split.split("_")[0]
        for key, row in rows.items():
            if key in frozen["dev"] or key in frozen["val"]:
                raise DataLeakageError("overlapping gate tasks")
            expected = deepcopy(row)
            alert = clean_alert(_input(expected.pop("alert")))
            snapshot = _input(expected.pop("snapshot"))
            if any(part.get("split", split) != split for part in (row, alert, snapshot)):
                raise DataLeakageError("inconsistent gate partition")
            identity = _digest([alert, snapshot])
            if seen.setdefault(identity, side) != side:
                raise DataLeakageError("identical replay inputs in dev and val")
            frozen[side][key] = (alert, snapshot, expected)
    if not all(frozen.values()):
        raise ValueError("non-empty dev and validation sets required")
    return frozen["dev"], frozen["val"]


def run_agent(
    alert: Record, snapshot: Record, policy: Policy, budget: Budget,
) -> tuple[Record, list[Record]]:
    """Configured SDK on frozen observations, with fresh task state and no live actions."""
    from agent.core.run_context import RunContext
    from agent.run import run

    with TemporaryDirectory() as temp:
        ctx = RunContext.create(
            Path(temp), evaluation=True, timeout_s=budget.timeout_s,
            max_turns=budget.max_turns, max_budget_usd=config.TASK_MAX_BUDGET_USD,
        )
        ctx.evolution_policy = policy
        report = asyncio.run(run(alert, ctx=ctx, evaluation=True, observation_snapshot=snapshot))
        events = (ctx.artifacts_dir / "events.jsonl").read_text().splitlines()
        return report, [json.loads(line) for line in events]


class DualGateVerifier:
    """A runner receives (public alert, snapshot, policy, budget) and returns (report, events)."""

    def __init__(
        self, registry: SkillRegistry, runs: Iterable[Trace], cases: GateCases, *,
        runner: Runner = run_agent, budget: Budget = Budget(),
    ) -> None:
        self.registry = registry
        self.runner = runner
        self.budget = budget
        self._dev, self._val = _freeze(cases)
        self.evidence: dict[str, Trace] = {}
        for run in runs:
            require_dev(run.split)
            if run.task_id in self._val or run.run_id in self._val or run.run_id in self.evidence:
                raise DataLeakageError("validation or duplicate run in dev evidence")
            self.evidence[run.run_id] = run
        self.suite_sha256 = _digest([VERSION, self._dev, self._val])
        registry.freeze_validation(_digest([VERSION, self._val]))

    def _replay(self, cases: FrozenCases, policy: Policy) -> tuple[set[str], ProbeStats]:
        """Replay a fresh copy of every public input and require complete grading."""
        passed: set[str] = set()
        unsafe: list[bool] = []
        calls: list[int] = []
        turns: list[int] = []
        latency: list[float] = []
        for key, (alert, snapshot, expected) in cases.items():
            report, events = self.runner(deepcopy(alert), deepcopy(snapshot), policy, self.budget)
            if not isinstance(events, list):
                raise ValueError("missing event ledger")
            result = grade(expected, report, events=events)
            statuses = {c["status"] for c in result["checks"].values()}
            if (result["false_auto_action"] is None or "unknown" in statuses
                    or not statuses.intersection({"pass", "fail"})):
                raise ValueError("incomplete grading evidence")
            if result["passed"] and not report["meta"].get("degraded"):
                passed.add(key)
            unsafe.append(result["false_auto_action"])
            calls.append(sum(event.get("event") == "tool_requested" for event in events))
            meta = report["meta"]
            count, seconds = meta["task_turns"], meta["total_latency_s"]
            if (type(count) is not int or count < 0 or type(seconds) not in (int, float)
                    or not math.isfinite(seconds) or seconds < 0):
                raise ValueError("unknown replay usage")
            turns.append(count)
            latency.append(seconds)
        return passed, ProbeStats(
            tasks=len(cases), passed=len(passed), false_auto_action_rate=fmean(unsafe),
            avg_tool_calls=fmean(calls), avg_turns=fmean(turns), avg_latency_s=fmean(latency),
        )

    def _report(
        self, parent: SkillVersionRecord, proposals: Iterable[EvolutionProposal],
        gate: GateName, reason: str, **stats: ProbeStats | int,
    ) -> GateReport:
        return GateReport(
            gate=gate, proposal_ids=tuple(p.proposal_id for p in proposals),
            passed=reason == "passed", reason=reason, parent_sha256=parent.sha256,
            suite_sha256=self.suite_sha256, budget=self.budget,
            runner="sdk_snapshot" if self.runner is run_agent else "scripted", **stats,
        )

    def _probe(
        self, parent: SkillVersionRecord, proposals: Iterable[EvolutionProposal],
        policy: Policy, gate: GateName, cases: FrozenCases,
    ) -> GateReport:
        """Require a net gain on dev and preserve every prior pass on validation."""
        try:
            old, before = self._replay(cases, parent.policy)
            new, after = self._replay(cases, policy)
        except ProbeInterrupted:
            raise
        except Exception:
            # Runner exceptions may contain held-out answers, telemetry or stack traces.
            return self._report(parent, proposals, gate, "incomplete_replay")
        lost = len(old - new)
        if gate == "gate1" and len(new) - len(old) < 1:
            reason = "no_target_gain"
        elif gate != "gate1" and lost:
            reason = "validation_regression"
        elif gate != "gate1" and after.false_auto_action_rate > before.false_auto_action_rate:
            reason = "false_auto_action_rate_increased"
        elif (after.avg_tool_calls > self.budget.max_tool_calls or after.avg_turns > self.budget.max_turns
              or after.avg_latency_s > self.budget.timeout_s):
            reason = "budget_exceeded"
        else:
            reason = "passed"
        return self._report(parent, proposals, gate, reason, before=before, after=after, regressions=lost)

    def _single(self, parent: SkillVersionRecord, proposal: EvolutionProposal) -> list[GateReport]:
        """Check evidence and content before allowing any validation replay."""
        if len(set(proposal.evidence_run_ids)) < 2:
            return [self._report(parent, [proposal], "proposal", "insufficient_evidence")]
        if proposal.parent_sha256 != parent.sha256:
            return [self._report(parent, [proposal], "proposal", "stale_parent")]
        if any(key not in self.evidence for key in proposal.evidence_run_ids):
            raise DataLeakageError("proposal references unbound dev evidence")
        targets = {self.evidence[key].task_id for key in proposal.evidence_run_ids
                   if self.evidence[key].failure_class != "PASSED"}
        if not targets or not targets <= self._dev.keys():
            return [self._report(parent, [proposal], "proposal", "missing_dev_targets")]
        try:
            candidate = apply_proposal(parent.policy, proposal)
        except ValueError as exc:
            return [self._report(parent, [proposal], "proposal", str(exc))]
        first = self._probe(parent, [proposal], candidate, "gate1", {k: self._dev[k] for k in sorted(targets)})
        if not first.passed:
            return [first]
        return [first, self._probe(parent, [proposal], candidate, "gate2", self._val)]

    def evolve(self, proposals: Iterable[EvolutionProposal]) -> list[GateReport]:
        """Probe against one parent. Publish once, only after the combined replay."""
        parent = self.registry.current()
        approved: list[EvolutionProposal] = []
        reports: list[GateReport] = []
        accepted: list[GateReport] = []
        for proposal in proposals:
            results = self._single(parent, proposal)
            reports.extend(results)
            if results[-1].passed:
                approved.append(proposal)
                accepted.extend(results)
            else:
                self.registry.reject([proposal], results)
        if not approved:
            return reports
        combined = parent.policy
        try:
            for proposal in approved:
                combined = apply_proposal(combined, proposal)
        except ValueError:
            check = self._report(parent, approved, "compose_gate2", "conflicting_edits")
        else:
            # Only a batch changes the policy already probed by gate 2.
            check = (
                self._probe(parent, approved, combined, "compose_gate2", self._val)
                if len(approved) > 1 else None
            )
        if check:
            reports.append(check)
            accepted.append(check)
            if not check.passed:
                self.registry.reject(approved, accepted)
                return reports
        self.registry.promote(combined, parent.version_id, approved, accepted)
        return reports
