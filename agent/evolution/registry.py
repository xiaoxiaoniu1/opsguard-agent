"""Content-addressed policy snapshots. Only CURRENT moves on promotion or rollback."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import uuid4

from agent import config
from agent.evolution.schemas import (
    CheatsheetEntry, DataLeakageError, EvolutionProposal, GateReport, Policy, SkillVersionRecord,
)

if TYPE_CHECKING:
    from agent.core.run_context import RunContext


def _json(value: object) -> bytes:
    """Canonical snapshot bytes, including the trailing newline in each hash."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n").encode()


def _files(root: Path) -> dict[str, bytes]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a real directory")
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("symlink in policy")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _digest(files: Mapping[str, bytes], parent: str | None) -> str:
    """Bind policy bytes, audit files and parent identity to a single version."""
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return hashlib.sha256(_json([parent, hashes])).hexdigest()


def _audit(proposals: Iterable[EvolutionProposal], reports: Iterable[GateReport]) -> dict[str, bytes]:
    return {
        "proposals.json": _json([p.model_dump() for p in proposals]),
        "gate_report.json": _json([r.model_dump() for r in reports]),
    }


def write_skills(skills: Mapping[str, bytes], root: Path) -> None:
    """Materialize files beneath the supplied workspace or staging directory."""
    for name, data in skills.items():
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("path escapes policy directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class SkillRegistry:
    """Maintain immutable version directories and an atomically replaced CURRENT."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or config.RUNS_DIR / "evolution_registry")
        self.pointer = self.root / "CURRENT"

    def initialize(self, skills_dir: str | Path | None = None) -> SkillVersionRecord:
        """Seed a new registry once, or verify and return the current snapshot."""
        if self.pointer.exists():
            return self.current()
        skills = _files(Path(skills_dir or config.REPO_ROOT / ".claude/skills"))
        if not any(name.endswith("/SKILL.md") for name in skills):
            raise ValueError("missing Skills")
        return self.promote(Policy(skills), None, (), ())

    def current(self) -> SkillVersionRecord:
        """Resolve CURRENT and verify all referenced files."""
        return self.load(self.pointer.read_text().strip())

    def freeze_validation(self, digest: str) -> None:
        """Pin the validation suite and grading version for this registry."""
        path = self.root / "validation.sha256"
        if not path.exists():
            with path.open("x") as stream:
                stream.write(digest + "\n")
        if path.read_text().strip() != digest:
            raise DataLeakageError("validation set changed for this registry")

    def load(self, version_id: str) -> SkillVersionRecord:
        """Verify the exact manifest and full snapshot digest before deserialization."""
        if not re.fullmatch(r"v-[0-9a-f]{64}", version_id):
            raise ValueError("invalid version_id")
        files = _files(self.root / version_id)
        manifest = files.pop("manifest.json", b"{}")
        parent = json.loads(manifest).get("parent_version")
        digest = _digest(files, parent)
        if version_id != "v-" + digest or manifest != _json({
            "version_id": version_id, "parent_version": parent, "sha256": digest
        }):
            raise ValueError("snapshot SHA-256 mismatch")
        skills = {k.removeprefix("skills/"): v for k, v in files.items() if k.startswith("skills/")}
        entries = tuple(CheatsheetEntry.model_validate(e) for e in json.loads(files["cheatsheet.json"]))
        return SkillVersionRecord(version_id, parent, digest, Policy(skills, entries))

    def rollback(self, version_id: str) -> SkillVersionRecord:
        """Verify the requested version before replacing CURRENT on the same volume."""
        record = self.load(version_id)
        with TemporaryDirectory(dir=self.root) as temp:
            pointer = Path(temp) / "CURRENT"
            pointer.write_text(version_id + "\n")
            os.replace(pointer, self.pointer)
        return record

    def promote(
        self, policy: Policy, parent: str | None, proposals: Iterable[EvolutionProposal],
        reports: Iterable[GateReport],
    ) -> SkillVersionRecord:
        """Publish a verified policy and its audit trail, then switch CURRENT.

        The caller supplies the gate-approved proposals and reports. The parent
        is the expected CURRENT version ID, or None for the initial snapshot.
        """
        files = {f"skills/{k}": v for k, v in policy.skills.items()}
        files["cheatsheet.json"] = _json([e.model_dump() for e in policy.entries])
        files.update(_audit(proposals, reports))
        digest = _digest(files, parent)
        version_id = "v-" + digest
        record = SkillVersionRecord(version_id, parent, digest, policy)
        files["manifest.json"] = _json(record.metadata())
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / version_id).exists():
            with TemporaryDirectory(dir=self.root) as temp:
                stage = Path(temp) / version_id
                write_skills(files, stage)
                for name in files:
                    (stage / name).chmod(0o444)
                stage.rename(self.root / version_id)
        if parent and self.current().version_id != parent:
            raise ValueError("parent changed during verification")
        return self.rollback(version_id)

    _store = promote

    def reject(self, proposals: Iterable[EvolutionProposal], reports: Iterable[GateReport]) -> None:
        """Keep failed proposals and their gate decisions outside the active policy."""
        directory = self.root / "rejected" / uuid4().hex
        write_skills(_audit(proposals, reports), directory)


def configured_policy() -> Policy | None:
    """Resolve a registry root or a pinned version directory from configuration."""
    if not config.EVOLUTION_SNAPSHOT:
        return None
    path = Path(config.EVOLUTION_SNAPSHOT)
    record = (SkillRegistry(path).current() if (path / "CURRENT").is_file()
              else SkillRegistry(path.parent).load(path.name))
    return record.policy


def policy_for(ctx: RunContext) -> Policy | None:
    """Pin one read-only policy for both roles. Gate runners supply their own candidate."""
    if ctx.evolution_policy is None:
        ctx.evolution_policy = configured_policy()
    return ctx.evolution_policy


def policy_hashes(policy: Policy) -> dict[str, str]:
    """Return content hashes keyed by the paths used in evaluation manifests."""
    hashes = {f".claude/skills/{k}": hashlib.sha256(v).hexdigest() for k, v in policy.skills.items()}
    hashes["cheatsheet.json"] = hashlib.sha256(_json([e.model_dump() for e in policy.entries])).hexdigest()
    return hashes


def _terms(text: str) -> set[str]:
    """Split camel case, numeric alert codes and Chinese character bigrams."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).casefold()
    terms = set(re.findall(r"[a-z]+|[0-9]+[a-z]*", text))
    for word in re.findall(r"[\u4e00-\u9fff]+", text):
        terms.update(word[i:i+2] for i in range(len(word) - 1))
    return terms


def retrieve(entries: Iterable[CheatsheetEntry], problem: object) -> tuple[CheatsheetEntry, ...]:
    """Return up to three unique matches with a deterministic fingerprint tie-break."""
    text = json.dumps(problem, ensure_ascii=False)
    query = _terms(text)
    ranked: list[tuple[float, CheatsheetEntry]] = []
    seen: set[str] = set()
    for entry in entries:
        terms = _terms(entry.symptom_signature)
        matches = len(query & terms)
        exact = entry.symptom_signature.casefold() in text.casefold()
        if (exact or matches) and entry.fingerprint not in seen:
            ranked.append((exact + matches / max(len(terms), 1), entry))
            seen.add(entry.fingerprint)
    ranked.sort(key=lambda pair: (-pair[0], pair[1].fingerprint))
    return tuple(entry for _, entry in ranked[:3])


def cheatsheet_prompt(policy: Policy | None, problem: object) -> str:
    """Render retrieved cards within a shared 1,500-character prompt budget."""
    cards = retrieve(policy.entries, problem) if policy else ()
    if not cards:
        return ""
    heading = "\n经验卡仅供参考，请核对当前证据。"
    # Allocate space to every field, including the applicability boundary.
    limit = ((1500 - len(heading)) // len(cards) - 32) // 4

    def compact(value: str) -> str:
        return value if len(value) <= limit else value[:limit - 1] + "…"

    lines = [heading]
    for card in cards:
        lines.append(
            f"症状：{compact(card.symptom_signature)}。核查：{compact('、'.join(card.recommended_observations))}。"
            f"避坑：{compact(card.pitfall_to_avoid)}。适用边界：{compact(card.applicability_boundary)}"
        )
    return "\n".join(lines)
