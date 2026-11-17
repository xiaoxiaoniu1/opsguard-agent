"""线上处置操作白名单：把「Agent 能自动执行的线上操作」收敛成一份可枚举的有限清单。

这是「让诊断 Agent 从只读升级为能自动止血」的安全底座。核心设计原则：
**不靠提示词约束，靠代码把可执行的操作枚举死。** 提示词只是「告知」Agent 有哪些手段，
真正决定「这条命令能不能跑」的，是这里的白名单正则 + PreToolUse hook（agent/core/hooks.py）。

## 风险分级（这份文件只放「低风险、可自动执行」的）
- **低风险（Agent 可自动执行）**：滚动重启/迁移单个工作负载、临时扩副本、临时抬高资源上限。
  这些操作影响面小、可逆、不碰数据——即使误操作，最坏也就是重启一个无状态实例。
- **高风险（绝不自动执行，维持现状发飞书卡片交人工）**：操作 redis/db、删除资源、
  改集群配置、缩容、批量操作。这类操作**根本不在这份白名单里**，所以 hook 一定拦下。

## 两套后端（k8s 为主，docker 为本地默认）
生产运维基本盘是 Kubernetes，所以白名单**以 k8s 为主形态**——放行的是
`kubectl rollout restart` / `kubectl scale` / `kubectl set resources`。
为了让学员不起集群也能零门槛跑通，另备一套等价的 **docker** 后端（本地默认）：
`docker restart` / `docker compose up --force-recreate` / `docker update`。
由 `config.REMEDIATION_BACKEND`（环境变量 `AIOPS_BACKEND`，默认 `docker`）选择，
两套语义一一对应，代码其余部分（hook / 台账 / 路由）对后端无感知。

## 为什么用「锚定正则 + 目标白名单」而不是「关键字匹配」
每条低风险操作都写成一条**从头到尾锚定（^…$）**的正则，且把操作目标限定在
`ALLOWED_TARGETS` 里。锚定是关键的安全技巧：一旦命令里出现 `&&`、`;`、`|`、`$(...)`、
反引号等命令拼接/注入，整条命令就无法完整匹配 `^…$`，直接落到「不放行」——
从而杜绝「kubectl rollout restart deploy/ad && rm -rf /」这类夹带私货的绕过。
连命令里的 flag 取值（命名空间、资源上限）都限定在安全字符集内，堵死
「-n foo;curl …」这种把注入藏进 flag 参数的绕过。
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from agent import config


# 允许被自动处置的目标实例（有限集合）。只放 demo 栈里无状态、可安全重启/扩容的业务容器。
# 绝不包含有状态组件（kafka/valkey/milvus/etcd/minio/数据库）——它们的重启/扩容属于高风险。
ALLOWED_TARGETS: set[str] = set(
    t.strip()
    for t in config.REMEDIATION_ALLOWED_TARGETS.split(",")
    if t.strip()
)

# 目标名的通用片段（字母数字 + - _），拼进每条操作正则里做目标校验。
_TARGET = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
# 命名空间片段：k8s 命名空间的合法字符（小写字母数字 + -），锚在正则里防注入。
_NS = r"[a-z0-9][a-z0-9-]*"


class LowRiskAction:
    """一条可枚举的低风险线上操作。

    - action：稳定的操作 ID（写进结构化输出 / 执行台账，供路由与报告使用）。
    - pattern：**整条命令**必须完整匹配的锚定正则（^…$）。命中即视为「白名单内的低风险操作」。
    - description：给 Agent 看的人类可读说明（拼进提示词的「可用处置手段」）。
    """

    def __init__(self, action: str, pattern: str, description: str) -> None:
        self.action = action
        self.description = description
        self._re = re.compile(pattern)

    def match(self, command: str) -> Optional[str]:
        """命令若命中本操作，返回被操作的目标实例名；否则返回 None。"""
        m = self._re.match(command.strip())
        if not m:
            return None
        return m.group("target")


# === 低风险操作白名单（可自动执行）===
# 三类等价的低风险止血手段，各有 k8s / docker 两套实现。稳定的 action ID 相同
# （restart_instance / migrate_instance / scale_resources），后端不同只是命令形态不同——
# 台账、路由、报告都只认 action ID，对后端无感知。
#
# k8s 后端（生产主线）：kubectl 操作 Deployment / 无状态工作负载，可选 `-n <ns>` 命名空间。
_NS_OPT = rf"(?:-n\s+{_NS}\s+|--namespace\s+{_NS}\s+)?"
_K8S_ACTIONS: list[LowRiskAction] = [
    # 滚动重启一个工作负载：`kubectl rollout restart deploy/<t>`。最常见的止血手段（逐个换 Pod，不断服务）。
    LowRiskAction(
        "restart_instance",
        rf"^kubectl\s+{_NS_OPT}rollout\s+restart\s+(?:deployment|deploy)/(?P<target>{_TARGET})$",
        "滚动重启工作负载：kubectl rollout restart deploy/<svc>（逐个换 Pod 止血，如清掉泄漏进程的内存、重置卡死状态）。",
    ),
    # 迁移/重建工作负载的 Pod：`kubectl delete pod -l app=<t>`（控制器立刻重建，等价于重新调度到新节点）。
    # 用 label selector 而非 Pod 名——Pod 名含随机 hash 且工作负载名可能带 `-`，按名解析目标有歧义；
    # 按 `app=<target>` 标签选择则目标唯一、可干净地做授权校验。
    LowRiskAction(
        "migrate_instance",
        rf"^kubectl\s+{_NS_OPT}delete\s+pod\s+(?:-l|--selector)\s+app=(?P<target>{_TARGET})$",
        "迁移/重建工作负载 Pod：kubectl delete pod -l app=<svc>（控制器立即重建，等价于重新调度到新节点）。",
    ),
    # 临时抬高工作负载资源上限：`kubectl set resources deploy/<t> --limits=cpu=..,memory=..`。缓解资源型故障。
    LowRiskAction(
        "scale_resources",
        rf"^kubectl\s+{_NS_OPT}set\s+resources\s+(?:deployment|deploy)/(?P<target>{_TARGET})\s+--limits=(?:cpu=[0-9.]+m?|memory=\d+[EPTGMK]i?)(?:,(?:cpu=[0-9.]+m?|memory=\d+[EPTGMK]i?))*$",
        "抬高工作负载资源上限：kubectl set resources deploy/<svc> --limits=cpu=..,memory=..（缓解 CPU/内存打满）。",
    ),
]

# docker 后端（本地默认，零门槛可复现）：单容器操作，语义与上面一一对应。
_DOCKER_ACTIONS: list[LowRiskAction] = [
    # 重启单实例：`docker restart <target>`（可选 -t 优雅停机秒数）。
    LowRiskAction(
        "restart_instance",
        rf"^docker\s+restart\s+(?:-t\s+\d+\s+)?(?P<target>{_TARGET})$",
        "重启单实例：docker restart <实例>（临时止血，如清掉泄漏进程的内存、重置卡死状态）。",
    ),
    # 迁移/重建单实例：`docker compose up -d --force-recreate <target>`
    # 或独立二进制 `docker-compose up -d --force-recreate <target>`
    # （有些环境只装了其中一种，两种都放行；先用 `docker compose version`/`docker-compose version` 确认本机哪个可用）。
    LowRiskAction(
        "migrate_instance",
        rf"^docker(?:\s+compose|-compose)\s+up\s+-d\s+--force-recreate\s+(?P<target>{_TARGET})$",
        "迁移/重建单实例：docker compose up -d --force-recreate <实例>（或 docker-compose，视本机装的是插件还是独立二进制）（把实例重新拉起，等价于重新调度）。",
    ),
    # 临时扩容单实例资源上限：`docker update --cpus <n> --memory <m> <target>`。
    LowRiskAction(
        "scale_resources",
        rf"^docker\s+update\s+(?:--cpus\s+[0-9.]+\s+|--memory\s+\d+[bkmgBKMG]*\s+|--memory-swap\s+\d+[bkmgBKMG]*\s+)+(?P<target>{_TARGET})$",
        "扩容单实例资源上限：docker update --cpus <n> --memory <m> <实例>（缓解 CPU/内存打满，副本级弹性）。",
    ),
]

# 按后端选定当前生效的白名单。默认 docker（本地零门槛），AIOPS_BACKEND=k8s 切到生产主线。
LOW_RISK_ACTIONS: list[LowRiskAction] = (
    _K8S_ACTIONS if config.REMEDIATION_BACKEND == "k8s" else _DOCKER_ACTIONS
)


def classify_command(command: str) -> dict[str, Any]:
    """判定一条 Bash 命令属于哪一类。这是 hook 做「放行/拦截」决策的唯一依据。

    返回 {"decision": "allow"|"deny"|"passthrough", ...}：
    - allow：命中低风险白名单，且目标在 ALLOWED_TARGETS 内 → Agent 可自动执行。
    - deny：命中低风险白名单，但目标不在白名单内（如想重启 kafka/db）→ 拦截。
    - passthrough：不是我们管辖的处置命令（比如只读查询）→ 交给下一层规则判断。
    """
    if not config.REMEDIATION_ENABLED:
        return {"decision": "passthrough"}

    cmd = command.strip()
    for act in LOW_RISK_ACTIONS:
        target = act.match(cmd)
        if target is None:
            continue
        if target not in ALLOWED_TARGETS:
            return {
                "decision": "deny",
                "action": act.action,
                "target": target,
                "reason": (
                    f"低风险操作 {act.action} 命中，但目标实例 '{target}' 不在可自动处置白名单内"
                    f"（允许：{sorted(ALLOWED_TARGETS)}）。有状态组件/未授权目标一律交人工。"
                ),
            }
        return {"decision": "allow", "action": act.action, "target": target}
    return {"decision": "passthrough"}


# Per-task ledger: approval, process result and recovery evidence are distinct.
async def execute_remediation(command, *, ctx, health_check=None):
    async with ctx.action_lock:
        return await _execute_remediation(command, ctx=ctx, health_check=health_check)


async def _execute_remediation(command, *, ctx, health_check=None):
    import asyncio
    import hashlib
    import json
    import shlex
    from agent.core.execution import run_command

    verdict = classify_command(command)
    if ctx.evaluation or not config.REMEDIATION_ENABLED or verdict["decision"] != "allow":
        ctx.emit("action_rejected", reason="remediation_disabled_or_not_allowed", command=command)
        return {"status": "denied", "verified": False, "reason": "remediation_disabled_or_not_allowed"}
    args = shlex.split(command)
    if args[0] == "kubectl":
        namespace = None
        for index, token in enumerate(args[:-1]):
            if token in {"-n", "--namespace"}:
                namespace = args[index + 1]
        if namespace is not None and namespace != config.K8S_NAMESPACE:
            return {"status": "denied", "verified": False, "reason": "namespace_not_allowed"}
        if namespace is None:
            args[1:1] = ["-n", config.K8S_NAMESPACE]
    if verdict["action"] == "migrate_instance" and config.REMEDIATION_BACKEND == "docker":
        return {"status": "denied", "verified": False, "reason": "trusted_compose_policy_required"}
    if verdict["action"] == "scale_resources":
        approved = json.loads(config.RESOURCE_PROFILES_JSON).get(verdict["target"])
        if approved != args:
            return {"status": "denied", "verified": False, "reason": "trusted_resource_policy_required"}
    action_id = hashlib.sha256(json.dumps(args, separators=(",", ":")).encode()).hexdigest()[:16]
    for record in ctx.actions:
        if record["action_id"] == action_id:
            ctx.emit("action_duplicate", action_id=action_id)
            return dict(record)

    if health_check is None:
        urls = json.loads(config.HEALTH_URLS_JSON)
        url = urls.get(verdict["target"])
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return {"status": "denied", "verified": False, "reason": "health_policy_missing"}

        async def health_check(target, context):
            result = await run_command(
                ["curl", "--silent", "--show-error", "--fail", "--max-time", "5", url],
                cwd=context.workspace, ctx=context, timeout_s=5)
            if result.status not in {"success", "failed"} or result.exit_code is None:
                return None
            return result.exit_code == 0

    before = await health_check(verdict["target"], ctx)
    if before is not False:
        return {"status": "denied", "verified": False,
                "reason": "already_healthy" if before is True else "health_unknown"}
    record = {"action_id": action_id, "action": verdict["action"], "target": verdict["target"],
              "command": command.strip(), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "status": "approved", "exit_code": None, "verified": False, "reason": None}
    ctx.actions.append(record)
    ctx.emit("action_approved", **record)
    try:
        result = await run_command(args, cwd=ctx.workspace, ctx=ctx, timeout_s=30)
        record.update(status="executed", exit_code=result.exit_code)
        ctx.emit("action_executed", **record)
        if result.exit_code != 0 or result.status != "success":
            record.update(status="failed", reason=result.status)
        else:
            for attempt in range(config.HEALTH_CHECK_ATTEMPTS):
                healthy = await health_check(verdict["target"], ctx)
                ctx.emit("health_observed", action_id=action_id, attempt=attempt + 1, healthy=healthy)
                if healthy is True:
                    record.update(status="verified", verified=True)
                    break
                if attempt + 1 < config.HEALTH_CHECK_ATTEMPTS:
                    await asyncio.sleep(min(config.HEALTH_CHECK_INTERVAL_S, ctx.remaining_seconds()))
            if not record["verified"]:
                record.update(status="unverified", reason="health_not_recovered")
    except asyncio.CancelledError:
        record.update(status="unknown", reason="cancelled")
        ctx.emit("action_finished", **record)
        raise
    except Exception as exc:
        record.update(status="unknown", reason=type(exc).__name__)
    ctx.emit("action_finished", **record)
    return dict(record)


def actions_catalog_md():
    return "\n".join(f"- {a.action}: {a.description}" for a in LOW_RISK_ACTIONS)
