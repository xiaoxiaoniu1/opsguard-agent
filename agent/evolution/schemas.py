"""Immutable inputs and audit records shared by the offline evolution stages."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from types import MappingProxyType
from typing import Annotated, Literal, Mapping, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class DataLeakageError(ValueError):
    """Missing, conflicting or out-of-partition provenance."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GateName = Literal["proposal", "gate1", "gate2", "compose_gate2"]


class CheatsheetEntry(_Frozen):
    """Deduplicate on normalized advice, independent of ID and observation order."""

    id: Text
    symptom_signature: Text
    recommended_observations: tuple[Text, ...] = Field(min_length=1)
    pitfall_to_avoid: Text
    applicability_boundary: Text
    fingerprint: Digest = ""

    @model_validator(mode="after")
    def _fingerprint(self) -> Self:
        def normalize(text: str) -> str:
            return re.sub(r"\s+", " ", text.casefold())

        key = [
            normalize(self.symptom_signature),
            sorted(set(map(normalize, self.recommended_observations))),
            normalize(self.pitfall_to_avoid),
            normalize(self.applicability_boundary),
        ]
        digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
        if self.fingerprint and self.fingerprint != digest:
            raise ValueError("cheatsheet fingerprint mismatch")
        object.__setattr__(self, "fingerprint", digest)
        return self


class SkillEdit(_Frozen):
    """One exact replacement. Empty 'before' means append at EOF."""

    before: str
    after: str


class EvolutionProposal(_Frozen):
    """Bind one candidate to a parent snapshot and distinct development runs."""

    proposal_id: Text
    target_skill: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    parent_sha256: Digest
    evidence_run_ids: tuple[Text, ...] = Field(min_length=2)
    trigger_condition: Text
    diff_or_entry: SkillEdit | CheatsheetEntry
    rationale: Text

    @model_validator(mode="after")
    def _atomic(self) -> Self:
        if len(set(self.evidence_run_ids)) != len(self.evidence_run_ids):
            raise ValueError("distinct dev run IDs required")
        if (self.target_skill == "cheatsheet") != isinstance(self.diff_or_entry, CheatsheetEntry):
            raise ValueError("payload does not match target")
        return self


class Budget(_Frozen):
    """Fixed replay limits applied to the candidate's mean resource usage."""

    max_tool_calls: int = Field(default=60, gt=0)
    max_turns: int = Field(default=60, gt=0)
    timeout_s: float = Field(default=1200, gt=0)


class ProbeStats(_Frozen):
    """Aggregate pass, safety and resource measurements for one replay arm."""

    tasks: int
    passed: int
    false_auto_action_rate: float
    avg_tool_calls: float
    avg_turns: float
    avg_latency_s: float
    evidence_backed_rate: float | None = None
    partial_score: float | None = None


class GateReport(_Frozen):
    """Audit one decision without publishing individual validation examples."""

    gate: GateName
    proposal_ids: tuple[str, ...]
    passed: bool
    reason: str
    parent_sha256: Digest
    suite_sha256: Digest
    budget: Budget
    runner: str
    before: ProbeStats | None = None
    after: ProbeStats | None = None
    regressions: int | None = None


@dataclass(frozen=True)
class Policy:
    """All files relative to .claude/skills, plus the only cards visible to a runner."""

    skills: Mapping[str, bytes]
    entries: tuple[CheatsheetEntry, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "skills", MappingProxyType(dict(self.skills)))


@dataclass(frozen=True)
class SkillVersionRecord:
    """Pair a verified policy with the manifest used for promotion and rollback."""

    version_id: str
    parent_version: str | None
    sha256: str
    policy: Policy

    def metadata(self) -> dict[str, str | None]:
        return {
            "version_id": self.version_id,
            "parent_version": self.parent_version,
            "sha256": self.sha256,
        }
