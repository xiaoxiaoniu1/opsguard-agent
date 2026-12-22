"""两个 Agent 的结构化输出数据模型。

整条路由都押在 故障诊断处置 Agent 输出的这份 JSON 上，所以它必须经过 schema 校验 + 重试。
用 pydantic 定义类型（好在 Python 侧做校验），同时手写一份 JSON schema 交给 SDK
强制模型按格式输出——两者要保持一致。
"""
from __future__ import annotations

import json
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

Kind = Literal["dependency", "resource", "deploy_regression", "config"]
RemediationType = Literal["online_op", "code_fix", "info_only"]


def model_payload(structured: Any, raw: Any) -> Any:
    """Prefer SDK structured output and accept a JSON object inside a Markdown fence."""
    if structured is not None:
        return structured
    if not isinstance(raw, str):
        raise ValueError("missing_json_output")
    text = raw.strip()
    if text.startswith("```"):
        text = text[text.find("{"):text.rfind("}") + 1]
    return json.loads(text)


class TimeWindow(BaseModel):
    from_: str = Field(alias="from")
    to: str

    model_config = {"populate_by_name": True}


class ExecutedAction(BaseModel):
    """由编排层回填的操作状态；批准、执行与健康验证分别记录。"""

    action: str  # 操作 ID：restart_instance / migrate_instance / scale_resources
    target: str  # 被操作的实例名
    command: str  # 实际放行执行的命令
    ts: Optional[str] = None
    action_id: Optional[str] = None
    status: str = "approved"
    exit_code: Optional[int] = None
    verified: bool = False
    reason: Optional[str] = None


class Diagnosis(BaseModel):
    """故障诊断处置 Agent 的产出。经过校验；反复失败时会合成一个 confidence=0 的兜底，
    让编排层的低置信度逃生口把它交给人工。"""

    summary: str
    kind: Kind
    suspect_service: str
    # 当 remediation_type=code_fix 或 also_code_fix=true 时，若已定位到具体可疑仓库/commit/文件
    # （如通过 deploys.log 关联的 git log/show），填这三项，帮代码修复 Agent 直接对上目标；
    # 定位不到就留 None，不强填。
    suspect_repo: Optional[str] = None
    suspect_commit_hint: Optional[str] = None
    suspect_file_hint: Optional[str] = None
    remediation_type: RemediationType
    remediation_detail: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(min_length=1)
    time_window: Optional[TimeWindow] = None
    # 混合根因：online_op 负责止血，但代码也需要改才能根治。
    # 当 remediation_type=online_op 且此项为 True 时，编排层会「两条腿走路」：
    # 既发飞书卡片（回滚/重启止血），又触发 代码修复 Agent 去提一个改码 PR。
    also_code_fix: bool = False
    # 操作台账不由模型填写；编排层回填批准、执行与健康验证状态。
    # 故意不放进 DIAGNOSIS_JSON_SCHEMA，路由只认可 verified 状态。
    executed_actions: list[ExecutedAction] = Field(default_factory=list)

    @staticmethod
    def fallback(reason: str) -> "Diagnosis":
        """校验失败/触发成本上限时用的 confidence=0 兜底结果，会被路由到人工。"""
        return Diagnosis(
            summary=f"诊断未能产出可信结果: {reason}",
            kind="config",
            suspect_service="unknown",
            remediation_type="info_only",
            remediation_detail="自动诊断失败/降级，需人工介入排查。",
            confidence=0.0,
            evidence=[f"degraded: {reason}"],
        )


# 交给 SDK output_format 的 JSON schema（强制模型按此结构化输出）。
# 这里手写而不是用 model_json_schema，是为了能精确控制 additionalProperties
# 以及 "from" 别名，符合 SDK 的期望。
DIAGNOSIS_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "summary",
        "kind",
        "suspect_service",
        "remediation_type",
        "remediation_detail",
        "confidence",
        "evidence",
    ],
    "properties": {
        "summary": {"type": "string"},
        "kind": {
            "type": "string",
            "enum": ["dependency", "resource", "deploy_regression", "config"],
        },
        "suspect_service": {"type": "string"},
        "suspect_repo": {"type": ["string", "null"]},
        "suspect_commit_hint": {"type": ["string", "null"]},
        "suspect_file_hint": {"type": ["string", "null"]},
        "remediation_type": {
            "type": "string",
            "enum": ["online_op", "code_fix", "info_only"],
        },
        "remediation_detail": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "evidence": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
        },
        "time_window": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "from": {"type": "string"},
                "to": {"type": "string"},
            },
        },
        "also_code_fix": {"type": "boolean"},
    },
}


class CodeAnalysis(BaseModel):
    """只读分析角色返回给修复者的有限上下文。"""

    model_config = {"extra": "forbid"}
    location: str = Field(min_length=1, max_length=300)
    evidence: list[str] = Field(min_length=1, max_length=5)
    root_cause: str = Field(min_length=1, max_length=600)
    fix_plan: str = Field(min_length=1, max_length=600)
    confidence: float = Field(ge=0.0, le=1.0)


class FixProposal(BaseModel):
    """模型只负责说明候选修改，不能决定可信验证或发布状态。"""

    summary: str
    changed_files: list[str] = Field(default_factory=list)


class VerificationResult(BaseModel):
    status: Literal["passed", "failed", "unknown", "not_attempted"] = "not_attempted"
    reason: str = "not_attempted"
    base_commit: Optional[str] = None
    patch_sha256: Optional[str] = None
    verified_commit: Optional[str] = None
    changed_files: list[str] = Field(default_factory=list)
    baseline: dict[str, str] = Field(default_factory=dict)
    after: dict[str, str] = Field(default_factory=dict)
    report_path: Optional[str] = None


class PublicationResult(BaseModel):
    status: Literal["disabled", "published", "failed", "unknown"] = "disabled"
    pr_url: Optional[str] = None
    head_sha: Optional[str] = None
    reason: Optional[str] = None


class FixResult(BaseModel):
    """可信编排器结果；模型不能直接构造此结果。"""

    verified: bool = False
    pr_url: Optional[str] = None
    build_cmd: Optional[str] = None
    test_cmd: Optional[str] = None
    verify_log: Optional[str] = None
    changed_files: list[str] = Field(default_factory=list)
    degraded: Optional[str] = None
    proposal: Optional[FixProposal] = None
    verification: VerificationResult = Field(default_factory=VerificationResult)
    publication: PublicationResult = Field(default_factory=PublicationResult)

    @model_validator(mode="after")
    def derive_trusted_flags(self):
        v = self.verification
        self.verified = bool(v.status == "passed" and v.base_commit and v.patch_sha256
                             and v.verified_commit and v.report_path)
        p = self.publication
        self.pr_url = (p.pr_url if self.verified and p.status == "published"
                       and p.head_sha == v.verified_commit else None)
        return self


FIX_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "changed_files"],
    "properties": {
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
    },
}
