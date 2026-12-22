"""早报与定时任务类工具定义。"""
from __future__ import annotations

from ..briefing_tools import daily_briefing
from ..schedule_tools import schedule_create, schedule_delete, schedule_list
from .base import ToolSpec, _object_schema


def build_specs() -> dict[str, ToolSpec]:
    return {
    "daily_briefing": ToolSpec(
    name="daily_briefing",
    capabilities=frozenset({"read_local", "read_external"}),
    description=(
        "生成一份纯汇总的早报（只读，不调用模型）：日期、未完成待办（最多 10 条）、"
        "指定日期的日程、未来 30 分钟到期提醒、未读邮件，最后给出一句话总结。"
        "可指定日期与邮件条数；邮箱未配置或读取失败只影响邮件段。"
        "当用户要求生成早报、今日简报、汇总今天要做什么时使用。"
    ),
    parameters=_object_schema(
        {
            "date": {
                "type": "string",
                "description": "可选：要汇总的日期，格式 YYYY-MM-DD，默认今天",
            },
            "include_mail": {
                "type": "boolean",
                "description": "可选：是否包含未读邮件，默认 true",
            },
            "mail_limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "可选：最多列几封未读邮件，默认 5，最大 200",
            },
        },
        [],
    ),
    handler=daily_briefing,
    mutating=False,
    confirm_required=False,
    returns_untrusted=True,
    ),
    "schedule_create": ToolSpec(
    name="schedule_create",
    capabilities=frozenset({"persist"}),
    description=(
        "创建一个 cron 定时任务，到点后由 daemon 自动让指定会话执行 prompt。"
        "cron 使用 5 段格式（分 时 日 月 周，本地时区），例如："
        "「0 8 * * * 每天 8 点」「*/30 * * * * 每 30 分钟」「0 9 * * 1 每周一 9 点」。"
        "name 可选，用一句话标注任务用途。"
        "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI 审批后执行，"
        "工具结果带 needs_confirmation 时等待用户决定，不要自行补 confirm；auto 无需确认。"
        "当用户要求定时提醒、每天/每周/每隔一段时间自动执行某个任务时使用。"
    ),
    parameters=_object_schema(
        {
            "cron": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "5 段 cron 表达式（分 时 日 月 周，本地时区），例如 "
                    "\"0 8 * * *\"（每天 8 点）、\"*/30 * * * *\"（每 30 分钟）、"
                    "\"0 9 * * 1\"（每周一 9 点）"
                ),
            },
            "prompt": {
                "type": "string",
                "minLength": 1,
                "description": "到点后交给会话执行的提示词（要做什么、输出什么）",
            },
            "name": {
                "type": "string",
                "description": "可选：任务名称，便于在列表中识别",
            },
        },
        ["cron", "prompt"],
    ),
    handler=schedule_create,
    mutating=True,
    confirm_required=True,
    ),
    "schedule_list": ToolSpec(
    name="schedule_list",
    capabilities=frozenset({"read_local"}),
    description=(
        "列出所有定时任务（只读）：返回每个任务的 id、name、cron、enabled、"
        "next_run_at 与 last_run_at。当用户询问有哪些定时任务、下次什么时候触发时使用。"
    ),
    parameters=_object_schema({}, []),
    handler=schedule_list,
    mutating=False,
    confirm_required=False,
    ),
    "schedule_delete": ToolSpec(
    name="schedule_delete",
    capabilities=frozenset({"delete"}),
    description=(
        "按 id 删除一条定时任务；id 不存在时返回可读错误。"
        "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI "
        "审批后执行，工具结果带 needs_confirmation 时等待用户决定，"
        "不要自行补 confirm；auto 无需确认。"
        "当用户明确要求取消、删除某个定时任务时使用。"
    ),
    parameters=_object_schema(
        {"id": {"type": "string", "minLength": 1, "description": "要删除的定时任务 id"}},
        ["id"],
    ),
    handler=schedule_delete,
    mutating=True,
    confirm_required=True,
    ),
    }
