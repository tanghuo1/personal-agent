"""本地日历与 ICS 导入导出类工具定义。"""
from __future__ import annotations

from ..calendar_tools import (
    calendar_accept_invite,
    calendar_add,
    calendar_export_ics,
    calendar_import_ics,
    calendar_list,
    calendar_remove,
    calendar_remind_due,
    calendar_today,
)
from .base import ToolSpec, _object_schema, write_capabilities_for_param


def build_specs() -> dict[str, ToolSpec]:
    return {
    "calendar_add": ToolSpec(
        name="calendar_add",
        capabilities=frozenset({"persist"}),
        description=(
            "新增一条本地日程并持久化。start 支持 YYYY-MM-DD 或 "
            "YYYY-MM-DDTHH:MM；只给日期时自动按全天事件处理。"
            "end 省略时：全天事件到当天结束，其它事件默认 start + 1 小时。"
            "属于低风险写：readonly 拒绝；ask（默认）与 auto 直接执行，不打断对话。"
            "当用户要求添加日程、约会、会议或提醒事项时使用。"
        ),
        parameters=_object_schema(
            {
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "description": "日程标题，不能为空",
                },
                "start": {
                    "type": "string",
                    "minLength": 1,
                    "description": "开始时间，YYYY-MM-DD 或 YYYY-MM-DDTHH:MM",
                },
                "end": {
                    "type": "string",
                    "description": "可选：结束时间，格式同 start；仅日期时含当天",
                },
                "all_day": {
                    "type": "boolean",
                    "description": "可选：是否全天事件，默认 false；start 只给日期时强制为 true",
                },
                "location": {
                    "type": "string",
                    "description": "可选：地点",
                },
                "note": {
                    "type": "string",
                    "description": "可选：备注",
                },
                "rrule": {
                    "type": "string",
                    "description": "可选：RFC 5545 重复规则（如 FREQ=WEEKLY;COUNT=3），可空",
                },
            },
            ["title", "start"],
        ),
        handler=calendar_add,
        # 低风险写：与 add_todo 一致，ask 模式不要求确认。
        mutating=True,
        confirm_required=False,
    ),
    "calendar_list": ToolSpec(
        name="calendar_list",
        capabilities=frozenset({"read_local"}),
        description=(
            "按时间范围列出本地日程，按开始时间升序返回 id、标题、起止时间、"
            "是否全天与地点。默认范围为今天 00:00 到 7 天后；"
            "可用 from/to 指定（仅日期时含当天），limit 默认 50。只读。"
            "当用户要求查看日程、未来安排、某段时间有什么会议时使用。"
        ),
        parameters=_object_schema(
            {
                "from": {
                    "type": "string",
                    "description": "可选：起始时间，YYYY-MM-DD 或 YYYY-MM-DDTHH:MM",
                },
                "to": {
                    "type": "string",
                    "description": "可选：结束时间；仅日期时包含当天",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": "可选：最多返回多少条，默认 50，最大 500",
                },
            },
            [],
        ),
        handler=calendar_list,
        mutating=False,
        confirm_required=False,
    ),
    "calendar_today": ToolSpec(
        name="calendar_today",
        capabilities=frozenset({"read_local"}),
        description=(
            "返回今天的本地日程（今天 00:00 到明天 00:00），附带"
            "「现在是 HH:MM，今天还有 N 件」的摘要。只读。"
            "当用户问今天有什么安排、今天还剩哪些日程时使用。"
        ),
        parameters=_object_schema({}, []),
        handler=calendar_today,
        mutating=False,
        confirm_required=False,
    ),
    "calendar_remove": ToolSpec(
        name="calendar_remove",
        capabilities=frozenset({"delete"}),
        description=(
            "按 id 删除一条本地日程；id 不存在时返回可读错误。"
            "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI "
            "审批后执行，工具结果带 needs_confirmation 时等待用户决定，"
            "不要自行补 confirm；auto 无需确认。"
            "当用户明确要求取消、删除某条日程时使用。"
        ),
        parameters=_object_schema(
            {"id": {"type": "string", "minLength": 1, "description": "要删除的日程 id，例如 evt_001"}},
            ["id"],
        ),
        handler=calendar_remove,
        mutating=True,
        confirm_required=True,
    ),
    "calendar_remind_due": ToolSpec(
        name="calendar_remind_due",
        capabilities=frozenset({"read_local"}),
        description=(
            "返回从 now 起 window_minutes 分钟内、尚未提醒的本地日程（默认 30 分钟），"
            "供早报或定时任务使用。只读：不会修改 reminded 字段。"
            "当用户要求查看即将开始的日程、生成今日提醒时使用。"
        ),
        parameters=_object_schema(
            {
                "now": {
                    "type": "string",
                    "description": "可选：基准时间（ISO 格式），默认当前时间",
                },
                "window_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10080,
                    "description": "可选：向后看多少分钟，默认 30，最大 10080（7 天）",
                },
            },
            [],
        ),
        handler=calendar_remind_due,
        mutating=False,
        confirm_required=False,
    ),
    "calendar_import_ics": ToolSpec(
        name="calendar_import_ics",
        capabilities=frozenset({"persist"}),
        description=(
            "从本地 ICS 文件导入日程（VEVENT：DTSTART/DTEND/SUMMARY/LOCATION/RRULE/UID），"
            "支持 TZID= 与 UTC Z 时间；按 UID 去重，已存在则跳过。"
            "当用户要求导入 .ics 日历文件时使用。"
        ),
        parameters=_object_schema(
            {"path": {"type": "string", "minLength": 1, "description": "ICS 文件路径"}},
            ["path"],
        ),
        handler=calendar_import_ics,
        mutating=True,
        confirm_required=False,
    ),
    "calendar_export_ics": ToolSpec(
        name="calendar_export_ics",
        capabilities=frozenset({"write_workspace", "write_outside"}),
        capabilities_for=write_capabilities_for_param,
        description=(
            "把本地日程导出为 ICS 文件；带 rrule 的重复事件按 from-to 范围展开成多条 VEVENT。"
            "from/to 可选，支持 YYYY-MM-DD 或 ISO 时间。当用户要求导出日历、生成 .ics 文件时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {"type": "string", "minLength": 1, "description": "输出的 ICS 文件路径"},
                "from": {"type": "string", "description": "可选：起始时间"},
                "to": {"type": "string", "description": "可选：结束时间"},
            },
            ["path"],
        ),
        handler=calendar_export_ics,
        mutating=True,
        confirm_required=True,
    ),
    "calendar_accept_invite": ToolSpec(
        name="calendar_accept_invite",
        capabilities=frozenset({"persist", "read_external"}),
        description=(
            "接受邮件中的日历邀请（mutating，需用户确认）：读取指定 uid 邮件里的 "
            "text/calendar 附件（ICS），解析 VEVENT 并写入本地 calendar.json（按 UID 去重）。"
            "当用户要求接受会议邀请、把邮件里的日程加入日历的时候使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "包含日历邀请的邮件 uid",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：邮件所在文件夹，默认 INBOX",
                },
            },
            ["uid"],
        ),
        handler=calendar_accept_invite,
        mutating=True,
        confirm_required=True,
    ),
    }
