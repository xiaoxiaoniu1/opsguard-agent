"""Per-task state, evidence and shared model budget; no process-global ledger."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from agent.evolution.schemas import Policy


class BudgetExceeded(RuntimeError):
    """A new operation cannot start within the task's remaining limits."""


_SECRET_KEY = re.compile(r"(?:secret|password|api.?key|authorization|cookie|(?:^|[_-])(?:auth[_-]?|access[_-]?)?token(?:$|[_-]))", re.I)
_SECRET_ASSIGNMENT = re.compile(
    r"""(?i)((?:api[_-]?key|auth[_-]?token|password|secret|access[_-]?token|\btoken)["']?\s*[=:]\s*)"""
    r"""(?:(["'])(?:\\.|(?!\2)[^\\])*\2|[^\s,;&}]+)"""
)


def redact(value: Any) -> Any:
    """Redact before writing evidence, including credentials embedded in URLs."""
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if _SECRET_KEY.search(str(k)) else redact(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        result = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", value)
        result = re.sub(r"(?i)(Bearer\s+)[^\s\"']+", r"\1[REDACTED]", result)
        result = _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]\2", result)
        for key, secret in os.environ.items():
            if _SECRET_KEY.search(key) and len(secret) >= 6:
                result = result.replace(secret, "[REDACTED]")
        return result
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


@dataclass
class RunContext:
    run_id: str
    workspace: Path
    artifacts_dir: Path
    deadline: float
    max_turns: int
    max_budget_usd: float | None
    evaluation: bool = False
    actions: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)
    observation_snapshot: dict | None = None
    used_turns: int = 0
    spent_usd: float = 0.0
    cost_known: bool = True
    turns_known: bool = True
    usage: dict[str, int | float] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    sdk_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    action_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _sequence: int = 0
    observation_backend: Any = None
    evolution_policy: Policy | None = None

    @classmethod
    def create(cls, root: Path, *, timeout_s: float = 300,
               max_turns: int = 50, max_budget_usd: float | None = 1.0,
               evaluation: bool = False, observation_backend: Any = None) -> "RunContext":
        if not math.isfinite(timeout_s) or timeout_s <= 0 or max_turns <= 0:
            raise ValueError("positive finite timeout and positive turns required")
        if max_budget_usd is not None and (not math.isfinite(max_budget_usd) or max_budget_usd <= 0):
            raise ValueError("positive finite budget required")
        run_id = uuid4().hex
        artifacts = Path(root).resolve() / run_id
        workspace = artifacts / "workspace"
        workspace.mkdir(parents=True, exist_ok=False)
        ctx = cls(run_id, workspace, artifacts, time.monotonic() + timeout_s,
                  max_turns, max_budget_usd, evaluation, observation_backend=observation_backend)
        ctx.emit("run_started", evaluation=evaluation,
                 limits={"timeout_s": timeout_s, "max_turns": max_turns,
                         "max_budget_usd": max_budget_usd})
        return ctx

    def emit(self, event: str, **data: Any) -> None:
        self._sequence += 1
        row = {"run_id": self.run_id, "sequence": self._sequence,
               "event": event, "time_unix": time.time(),
               "elapsed_s": time.monotonic() - self.started, **redact(data)}
        with (self.artifacts_dir / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    def write_artifact(self, name: str, value: Any) -> str:
        destination = self.artifacts_dir / name
        if not destination.resolve().is_relative_to(self.artifacts_dir.resolve()):
            raise ValueError("artifact path escapes task directory")
        destination.parent.mkdir(parents=True, exist_ok=True)
        cleaned = redact(value)
        text = cleaned if isinstance(cleaned, str) else json.dumps(cleaned, ensure_ascii=False, indent=2)
        destination.write_text(text, encoding="utf-8")
        return str(destination.relative_to(self.artifacts_dir))

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def sdk_limits(self, role_timeout_s: float, role_max_turns: int | None,
                   role_max_budget_usd: float | None = None) -> dict[str, Any]:
        timeout = min(role_timeout_s, self.remaining_seconds())
        if timeout <= 0:
            raise BudgetExceeded("deadline_exceeded")
        if not self.turns_known:
            raise BudgetExceeded("turn_usage_unknown")
        turns = min(self.max_turns - self.used_turns,
                    role_max_turns if role_max_turns is not None else self.max_turns)
        if turns <= 0:
            raise BudgetExceeded("turn_budget_exhausted")
        budget = role_max_budget_usd
        if self.max_budget_usd is not None:
            if not self.cost_known:
                raise BudgetExceeded("cost_unknown")
            remaining = self.max_budget_usd - self.spent_usd
            budget = remaining if budget is None else min(budget, remaining)
        if budget is not None and budget <= 0:
            raise BudgetExceeded("cost_budget_exhausted")
        return {"timeout_s": timeout, "max_turns": turns, "max_budget_usd": budget}

    def settle_sdk(self, result: dict[str, Any]) -> None:
        """Called once by the SDK wrapper per started query, never per stream event."""
        cost, turns = result.get("cost_usd"), result.get("num_turns")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            self.spent_usd += cost
        else:
            self.cost_known = False
        if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
            self.used_turns += turns
        else:
            self.turns_known = False
        for key, value in (result.get("usage") or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                self.usage[key] = self.usage.get(key, 0) + value
