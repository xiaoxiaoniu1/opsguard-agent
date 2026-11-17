"""Task prompts: model proposals and trusted execution results remain distinct."""
import json
from agent import config
from agent.core import remediation


def diagnose_append():
    return f'''你是 SRE 诊断助手。关联告警、指标、调用链和日志，定位根因并输出指定 JSON。
只通过 observe 工具读取 metrics(PromQL query)、traces、logs、status、flags（query=开关名）、deploys；参考当前目录排查 Skills。
手册中的 Bash 示例是查询思路，请转换为 observe 参数；当前没有通用 Bash 权限。
缺少实时证据时降低 confidence，不能把告警描述或历史经验当作已执行验证。
线上操作只能通过 remediate 工具；工具独立检查目标授权、执行退出状态及健康恢复。
自动处置开关：{config.REMEDIATION_ENABLED}。可枚举的命令形态：
{remediation.actions_catalog_md()}
处置失败或未知时如实报告，不重复操作；高风险建议交人工。executed_actions 由编排层生成，不要填写。
remediation_type：需要线上操作为 online_op，代码缺陷为 code_fix，仅告知为 info_only。
混合根因用 online_op 加 also_code_fix=true。suspect_file_hint/commit_hint 只能根据证据填写。
evidence 必须指向实际工具结果、查询或日志；仅输出满足 schema 的 JSON。'''


def diagnose_prompt(alert):
    return '请诊断以下告警，使用可用工具取证：\n' + json.dumps(alert, ensure_ascii=False)


def diagnose_retry_prompt(alert, previous, errors, evidence):
    return ('只修正上次 JSON，不重新调查或执行操作。本轮没有工具。\n'
            '原始告警：' + json.dumps(alert, ensure_ascii=False) + '\n'
            '已有执行证据：' + json.dumps(evidence, ensure_ascii=False)[:16000] + '\n'
            '上一输出：' + json.dumps(previous, ensure_ascii=False)[:12000] + '\n'
            '具体校验错误：' + json.dumps(errors, ensure_ascii=False) + '\n'
            '输出一个合法 JSON；不能添加没有证据的新结论。')


def fix_append():
    return '''你是 Python 修复助手，只修当前诊断对应的生产代码。
当前工作目录只含允许修改的生产文件；使用 Read/Grep/Glob/Write/Edit 生成最小修复。
可信测试由外部验证器运行。不要创建测试、配置、脚本、隐藏文件或符号链接来改变验证行为。
不要访问工作目录外的文件，不提交、不推送、不创建 PR。
输出 FixProposal，说明根因、修改摘要及建议验证；不要声称已经通过独立验证。'''


def fix_prompt(rc, branch=None):
    return '为此诊断生成候选修复：\n' + json.dumps(rc, ensure_ascii=False)
