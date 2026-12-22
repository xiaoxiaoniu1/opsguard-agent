"""Task prompts: model proposals and trusted execution results remain distinct."""
import json
from agent import config
from agent.core import remediation


def diagnose_append() -> str:
    return f'''你是 SRE 诊断助手。关联告警、指标、调用链和日志，定位根因并输出指定 JSON。
参考排障 Skills，逐次调用 mcp__ops__observe，传入 source、target、query 三个字符串。
source 可选 metrics（query 为 PromQL）、traces、logs、status、flags（query 为开关名）、deploys。无需查询条件时 query 填空字符串。
告警顶层 service 仅代表告警发起方。结论与 suspect_service 必须有实际 observe 返回证据支撑，严禁照抄告警或凭历史经验猜测。
对照 structured_summary 的正常态基线、异常先后和失败跳，核对日志与发版。空结果换查其他来源，不把 unavailable 当成正常。
关键证据缺失或互相矛盾时 confidence 必须 < 0.6，说明缺口并交人工，未定位时 suspect_service 填 unknown，不执行变更。
自动处置开关为 {config.REMEDIATION_ENABLED}。仅在 mcp__ops__remediate 可用时按白名单处置，由工具检查授权、退出状态和健康恢复。
{remediation.actions_catalog_md() if config.REMEDIATION_ENABLED else ''}
处置失败或未知时如实报告，不重复操作。高风险建议交人工。executed_actions 由编排层生成，不要填写。
remediation_type 按需求填写 online_op（线上操作）、code_fix（代码缺陷）或 info_only（仅告知）。
混合根因用 online_op 加 also_code_fix=true。suspect_file_hint 和 suspect_commit_hint 只能根据证据填写。
evidence 引用工具结果、查询或日志。仅输出满足 schema 的 JSON。'''


def diagnose_prompt(alert: dict) -> str:
    return '请诊断以下告警，使用可用工具取证：\n' + json.dumps(alert, ensure_ascii=False)


def diagnose_retry_prompt(alert: dict, previous: object, errors: list, evidence: dict) -> str:
    return ('只修正上次 JSON，不重新调查或执行操作。本轮没有工具。\n'
            '原始告警：' + json.dumps(alert, ensure_ascii=False) + '\n'
            '已有执行证据：' + json.dumps(evidence, ensure_ascii=False)[:16000] + '\n'
            '上一输出：' + json.dumps(previous, ensure_ascii=False)[:12000] + '\n'
            '具体校验错误：' + json.dumps(errors, ensure_ascii=False) + '\n'
            '输出合法 JSON，保留原有证据和结论。')


def fix_append() -> str:
    plan = '使用 Read/Grep/Glob/Write/Edit 生成最小修复。'
    if config.FIX_ENABLE_ACI:
        plan = '''前 8 次工具调用优先定位。已有明确位置时直接 Read，否则用 mcp__fix__locate 一次搜索多个标识符。
目标在第 12 次调用前用 mcp__fix__edit 首次有效编辑。提供相对路径和唯一原文，失败时根据行号补充上下文。仅新增获准生产文件时使用 Write。
第 13 至 22 次调用集中纠错，用 mcp__fix__check 排除空补丁和语法错误。第 22 次后停止扩展搜索，保留收尾预算。
预算紧张时提前收尾。自检仅供参考。'''
        if config.FIX_ENABLE_ANALYZER:
            plan += '仅首轮 locate 后仍有跨文件歧义时调用一次 mcp__fix__analyze，提供简短问题和候选路径，复核其证据后编辑。'
    return f'''你是 Python 修复助手，只修当前诊断对应的生产代码。
当前工作目录只含允许修改的生产文件。{plan}
可信测试由外部验证器运行。不要创建测试、配置、脚本、隐藏文件或符号链接来改变验证行为。
不要访问工作目录外的文件，不提交、不推送、不创建 PR。
输出 FixProposal，在 summary 中说明根因、修改和建议验证，changed_files 只列实际改动的相对路径。不得声称已通过独立验证。'''


def fix_prompt(rc: dict, branch: str | None = None) -> str:
    return '为此诊断生成候选修复：\n' + json.dumps(rc, ensure_ascii=False)
