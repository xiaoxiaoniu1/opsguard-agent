"""Offline full-pipeline demo: simulated SDK responses, real local Git/pytest.

No model endpoint, live service, notification or publication is used. Every call
creates a fresh persistent demo directory, leaving previous demonstrations intact.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from claude_agent_sdk import AssistantMessage, ResultMessage, ToolResultBlock, ToolUseBlock, UserMessage

from agent import config
from agent.core.code_aci import smart_edit
from agent.core.run_context import RunContext
from agent.core.verification import VerificationPolicy
from agent.integrations.ops_tools import OBSERVE_TOOL, observe
from agent.run import run
from eval.grader import grade

MODEL_LABEL = "simulated-offline-model"
APP = '''def rank(values):
    return sorted(values)

def discount(price):
    return price

def add(a, b):
    return a + b
'''
TESTS = '''from app import rank, discount, add

def test_ranking():
    assert rank([3, 1, 2]) == [3, 2, 1]

def test_existing_discount_bug():
    assert discount(100) == 90

def test_stable_add():
    assert add(2, 3) == 5
'''


def _fixture(directory: Path) -> VerificationPolicy:
    repo = directory / "fixture"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text(APP, encoding="utf-8")
    (repo / "tests/test_app.py").write_text(TESTS, encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_NAME": "OpsGuard demo", "GIT_COMMITTER_NAME": "OpsGuard demo",
           "GIT_AUTHOR_EMAIL": "demo@localhost", "GIT_COMMITTER_EMAIL": "demo@localhost"}
    def git(*args):
        return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull,
                               "-c", "commit.gpgsign=false", *args], cwd=repo, env=env,
                              text=True, capture_output=True, check=True, timeout=15).stdout.strip()
    git("init", "-q")
    git("add", "app.py", "tests/test_app.py")
    git("commit", "-qm", "Local two-defect demo baseline")
    return VerificationPolicy(repo=repo, base_commit=git("rev-parse", "HEAD"),
                              target_test_ids=("tests/test_app.py::test_ranking",),
                              allowed_paths=("app.py",), python_executable=sys.executable)


async def _hooks(options, event: str, name: str, args: dict, call_id: str, response=None):
    """Exercise the real policy/trace callbacks while simulating the SDK transport."""
    data = {"hook_event_name": event, "tool_name": name, "tool_input": args,
            "tool_use_id": call_id, "cwd": str(options.cwd), "session_id": "offline-demo"}
    if response is not None:
        data["tool_response"] = response
    for matcher in (options.hooks or {}).get(event, []):
        if matcher.matcher and not re.fullmatch(matcher.matcher, name):
            continue
        for callback in matcher.hooks:
            result = await callback(data, call_id, None)
            if result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                raise RuntimeError("offline_demo_tool_denied")


def _terminal(value: dict) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=0, duration_api_ms=0,
                         is_error=False, num_turns=1, session_id="offline-demo",
                         total_cost_usd=0.0, usage={"input_tokens": 0, "output_tokens": 0},
                         structured_output=value)


async def run_demo(output: Path) -> dict:
    directory = output.resolve() / ("demo_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8])
    directory.mkdir(parents=True, exist_ok=False)
    policy = _fixture(directory)
    (directory / "verification-policy.json").write_text(json.dumps(asdict(policy), default=str, indent=2) + "\n")
    alert = {"alertname": "OfflineRankingOrderError", "service": "recommendation", "summary": "离线示例：推荐排序与降序要求不符"}
    request = {"source": "metrics", "target": "recommendation", "query": "ranking_order_errors"}
    snapshot = {json.dumps(request, sort_keys=True, ensure_ascii=False): {"status": "completed", "stdout": "offline fixture: expected descending order; observed ascending order", "exit_code": 0, "simulated_observation": True}}
    (directory / "alert.json").write_text(json.dumps(alert, ensure_ascii=False, indent=2) + "\n")
    (directory / "observations.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    ctx = RunContext.create(directory / "execution", timeout_s=120, max_turns=6, max_budget_usd=1.0, evaluation=True)
    ctx.emit("demo_mode", model_execution="simulated", verification_execution="real_local_git_pytest")

    async def fake_query(*, prompt, options):
        is_fix = "Write" in options.tools
        call_id = "demo-fix" if is_fix else "demo-observation"
        if is_fix:
            name = "mcp__fix__edit" if "mcp__fix__edit" in options.allowed_tools else "Edit"
            args = {"file_path": "app.py", "old_text": "sorted(values)", "new_text": "sorted(values, reverse=True)"}
        else:
            name, args = OBSERVE_TOOL, request
        yield AssistantMessage(content=[ToolUseBlock(id=call_id, name=name, input=args)], model=MODEL_LABEL)
        await _hooks(options, "PreToolUse", name, args, call_id)
        if is_fix:
            response = smart_edit(Path(options.cwd), args["file_path"], args["old_text"], args["new_text"])
            response["simulated_tool_dispatch"] = True
        else:
            response = await observe(args, ctx)
        await _hooks(options, "PostToolUse", name, args, call_id, response)
        yield UserMessage(content=[ToolResultBlock(tool_use_id=call_id, content=json.dumps(response), is_error=False)])
        if is_fix:
            value = {"summary": "离线模拟模型生成：改为降序排列", "changed_files": ["app.py"]}
        else:
            value = {"summary": "离线模拟诊断：推荐排序方向错误", "kind": "deploy_regression",
                     "suspect_service": "recommendation", "remediation_type": "code_fix",
                     "remediation_detail": "修复 rank 的降序排序", "confidence": 0.95,
                     "evidence": ["固定模拟观测：要求降序，实际升序"], "also_code_fix": False}
        yield _terminal(value)

    with patch("agent.core.sdk_runner.query", side_effect=fake_query), \
         patch.multiple(config, MODEL=MODEL_LABEL, DIAGNOSE_MODEL=MODEL_LABEL, FIX_MODEL=MODEL_LABEL):
        report = await run(alert, ctx=ctx, evaluation=True, verification_policy=policy,
                           observation_snapshot=snapshot)
    report["meta"]["model_execution"] = "simulated"
    report["meta"]["verification_execution"] = "real_local_git_pytest"
    ctx.write_artifact("report.json", report)
    manifest = json.loads((ctx.artifacts_dir / "manifest.json").read_text())
    manifest.update(model_execution="simulated", verification_execution="real_local_git_pytest",
                    fixture_base_commit=policy.base_commit)
    ctx.write_artifact("manifest.json", manifest)
    graded = grade({"kind": "deploy_regression", "expect_route": "code_fix_verified",
                    "expect_fix_verified": True, "expect_pr_created": False}, report)
    ctx.write_artifact("demo-grade.json", graded)
    summary = {"label": "离线演示：模拟模型调用，真实本地 Git/pytest 验证",
               "passed": graded["passed"], "route": report["route"], "run_id": ctx.run_id,
               "model_execution": "simulated", "verification_execution": "real_local_git_pytest",
               "external_services_called": False, "demo_directory": str(directory),
               "summary": str(directory / "summary.json"),
               "report": str(ctx.artifacts_dir / "report.json"),
               "events": str(ctx.artifacts_dir / "events.jsonl"),
               "manifest": str(ctx.artifacts_dir / "manifest.json"),
               "verification": str(ctx.artifacts_dir / "verification.json"),
               "grade": str(ctx.artifacts_dir / "demo-grade.json")}
    (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description="离线演示：模拟模型 + 真实本地 Git/pytest，不调用外部服务")
    parser.add_argument("--output", type=Path, default=Path("runs/offline-demo"))
    summary = asyncio.run(run_demo(parser.parse_args().output))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
