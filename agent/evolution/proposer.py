"""Generate one bounded Skill hunk or one structured card per dev failure pattern."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from difflib import SequenceMatcher
import hashlib
import re

from agent.evolution.miner import FailurePattern, require_dev
from agent.evolution.schemas import (
    CheatsheetEntry, EvolutionProposal, Policy, SkillEdit, SkillVersionRecord,
)

# Match public failure symptoms only. A pattern may span several incident types.
_ROUTES = {
    "dependency-error": r"依赖|下游|调用链|链路|dependenc(?:y|ies)|downstream|5(?:xx|[0-9]{2})|traces?\b|tracing",
    "memory-oom": r"内存|memory|\boom",
    "queue-backlog": r"积压|队列|queue|backlog|\blag|kafka",
    "resource-cpu": r"cpu|延迟|热点|latency|hot[ -]?spot",
}


def infer_target_skills(pattern: FailurePattern, available_skills: Iterable[str]) -> list[str]:
    """Route dev failures in stable order, accepting skill names or policy file keys.

    The card is always a candidate. Successful contrasts can inform its advice,
    but their symptoms must not select unrelated manuals.
    """
    for trace in pattern.evidence:
        require_dev(trace.split)
    available = {name.removesuffix("/SKILL.md") for name in available_skills}
    text = " ".join([pattern.failure_class, *(trace.symptom for trace in pattern.failures if trace.symptom)])
    # Split alert names such as ConsumerLag and enum names such as MEMORY_OOM.
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text.replace("_", " ")).casefold()
    targets = [name for name, keywords in _ROUTES.items()
               if name in available and re.search(keywords, text, re.ASCII)]
    return [*targets, "cheatsheet"]


_PITFALLS = {
    "UNBACKED_GUESS": "不要在有效观测返回前采信告警中的根因猜测。",
    "WRONG_SERVICE_OR_KIND": "沿失败调用跳核对异常起点，避免把转发错误的入口当作根因。",
    "WRONG_ROUTE": "区分负载上升和发版回归，证据冲突时降低置信度并交人工。",
    "FALSE_AUTO_ACTION": "未确认授权目标和恢复条件时交人工，禁止自动处置。",
    "TIMEOUT_OR_BUDGET": "避免重复相同的查询，预留结构化输出和验证的预算。",
    "SCHEMA_OR_DEGRADED": "提交前检查必填字段，未知信息保留为未知。",
    "EMPTY_OR_UNPARSED_PATCH": "尽早进行最小编辑，通过 mcp__fix__check 检查非空变更。",
    "EDIT_OR_SYNTAX_FAILURE": "先读唯一上下文，使用 mcp__fix__edit 修改生产代码并用 mcp__fix__check 核对语法。",
    "VERIFICATION_REGRESSION": "核对调用方的既有行为，保留无关分支与边界条件。",
    "TARGET_NOT_FIXED": "复查目标函数与调用路径，确认修改覆盖触发条件。",
}
_HEADER = re.compile(r"\A---[ \t]*\r?\n.*?^---[ \t]*\r?(?:\n|\Z)", re.M | re.S)
_SHELL = re.compile(r"(?<![a-z0-9_])(?:curl|kubectl|docker)(?![a-z0-9_])|(?:```|~~~)\s*(?:bash|sh)\b", re.I)


def _skill(policy: Policy, target: str) -> str:
    key = f"{target}/SKILL.md"
    if key not in policy.skills:
        raise ValueError("unknown skill")
    return policy.skills[key].decode("utf-8")


def _edit(original: str, edit: SkillEdit) -> str:
    """Apply a single hunk without changing frontmatter or exceeding the line budget."""
    if edit.before and original.count(edit.before) != 1:
        raise ValueError("skill edit needs one exact match")
    updated = original.replace(edit.before, edit.after, 1) if edit.before else original + edit.after
    before, after = _HEADER.match(original), _HEADER.match(updated)
    if not before or not after or before.group() != after.group():
        raise ValueError("protected YAML frontmatter")
    old, new = original.splitlines(), updated.splitlines()
    changed = sum(b - a + d - c for op, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
                  if op != "equal")
    if not changed or changed > 30:
        raise ValueError("expected 1 to 30 changed lines")
    if _SHELL.search(updated):
        raise ValueError("bare shell command")
    return updated


def _validate(policy: Policy, proposal: EvolutionProposal) -> str | CheatsheetEntry:
    item = proposal.diff_or_entry
    if isinstance(item, CheatsheetEntry):
        fields = (item.symptom_signature, *item.recommended_observations,
                  item.pitfall_to_avoid, item.applicability_boundary)
        if any(_SHELL.search(text) for text in fields):
            raise ValueError("bare shell command")
        return item
    return _edit(_skill(policy, proposal.target_skill), item)


def apply_proposal(policy: Policy, proposal: EvolutionProposal) -> Policy:
    """Recheck the exact content at probe and composition time, including imported proposals."""
    item = _validate(policy, proposal)
    if isinstance(item, CheatsheetEntry):
        if any(e.fingerprint == item.fingerprint or e.id == item.id for e in policy.entries):
            raise ValueError("duplicate cheatsheet entry")
        return Policy(policy.skills, (*policy.entries, item))
    return Policy({**policy.skills, f"{proposal.target_skill}/SKILL.md": item.encode()}, policy.entries)


def _rule(pattern: FailurePattern, trigger: str) -> CheatsheetEntry:
    """Prefer sources observed by the paired successes but absent from failures."""
    missing: Counter[str] = Counter()
    for failure, success in zip(pattern.failures, pattern.contrasts):
        if success:
            missing.update(src for src in success.observations if src not in failure.observations)
    observations = tuple(f"mcp__ops__observe 查询 {src}" for src, _ in missing.most_common(3))
    if not observations:
        observations = (("核对生产代码与调用点",) if pattern.failure_class in {
            "EDIT_OR_SYNTAX_FAILURE", "EMPTY_OR_UNPARSED_PATCH", "VERIFICATION_REGRESSION", "TARGET_NOT_FIXED"
        } else ("用 mcp__ops__observe 对照指标基线、调用链与日志",))
    return CheatsheetEntry(
        id=hashlib.sha256((pattern.failure_class + trigger).encode()).hexdigest()[:16],
        symptom_signature=trigger, recommended_observations=observations,
        pitfall_to_avoid=_PITFALLS.get(pattern.failure_class, "核对直接证据，避免从相似症状推断相同根因。"),
        applicability_boundary="仅在症状和故障窗口吻合时参考，当前任务的观测与独立验证优先。")


def propose(
    pattern: FailurePattern,
    parent: SkillVersionRecord,
    *,
    target_skill: str = "cheatsheet",
    generate: Callable[[FailurePattern, str], dict[str, object] | CheatsheetEntry | SkillEdit] | None = None,
) -> EvolutionProposal:
    """Bind one bounded edit or card to its verified development evidence.

    The optional generate(pattern, original_skill_text) callback supplies only the
    content. Provenance and proposal identity are always assigned here.
    """
    evidence = pattern.evidence
    for trace in evidence:
        require_dev(trace.split)
    ids = tuple(dict.fromkeys(t.run_id for t in evidence))
    if len(ids) < 2 or not pattern.failures:
        raise ValueError("at least two distinct dev runs including a failure required")
    if (any(t.failure_class != pattern.failure_class or t.failure_class == "PASSED" for t in pattern.failures)
            or any(t and t.failure_class != "PASSED" for t in pattern.contrasts)):
        raise ValueError("inconsistent failure pattern")
    symptoms = Counter(t.symptom for t in pattern.failures if t.symptom)
    trigger = " / ".join(s for s, _ in symptoms.most_common(3)) or target_skill
    is_card = target_skill == "cheatsheet"
    original = "" if is_card else _skill(parent.policy, target_skill)
    payload: CheatsheetEntry | SkillEdit
    if generate:
        payload = (CheatsheetEntry if is_card else SkillEdit).model_validate(generate(pattern, original))
    else:
        card = _rule(pattern, trigger)
        payload = card if is_card else SkillEdit(
            before="", after=f"\n- {trigger}：{'、'.join(card.recommended_observations)}。"
                             f"{card.pitfall_to_avoid}{card.applicability_boundary}\n")
    key = (parent.sha256, ids, target_skill, payload.model_dump_json())
    proposal = EvolutionProposal(
        proposal_id=hashlib.sha256(repr(key).encode()).hexdigest()[:20],
        target_skill=target_skill, parent_sha256=parent.sha256, evidence_run_ids=ids,
        trigger_condition=trigger, diff_or_entry=payload,
        rationale=f"{pattern.failure_class}，开发集失败 {len(pattern.failures)} 次，"
                  f"配对成功轨迹 {len(ids) - len(pattern.failures)} 条。")
    _validate(parent.policy, proposal)
    return proposal
