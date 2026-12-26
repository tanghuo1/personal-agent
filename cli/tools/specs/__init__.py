"""工具定义按领域拆分后的汇总入口。

每个领域模块暴露 ``build_specs() -> dict[str, ToolSpec]``，此处按原注册表顺序
合并为一份完整映射，交给 ``tools.registry`` 进行权限判定与分发。
"""
from __future__ import annotations

from . import browser, calendar, files, mail, notes, pipeline, schedule, system, triage, web
from .base import CAPABILITIES, ToolSpec

_SPEC_MODULES = (
    notes,
    files,
    system,
    web,
    calendar,
    mail,
    browser,
    schedule,
    triage,
    pipeline,
)

# 保持拆分前 TOOL_REGISTRY 的 key 集合与插入顺序完全一致。
_ORDER = (
    "summarize_items",
    "add_todo",
    "list_todos",
    "complete_todo",
    "read_text_file",
    "read_attachment",
    "read_office_document",
    "write_office_document",
    "write_file",
    "edit_file",
    "list_dir",
    "grep_files",
    "read_many",
    "run_shell",
    "web_search",
    "fetch_url",
    "calendar_add",
    "calendar_list",
    "calendar_today",
    "calendar_remove",
    "calendar_remind_due",
    "mail_list",
    "mail_read",
    "mail_save_attachment",
    "mail_send",
    "mail_draft",
    "mail_mark",
    "mail_move",
    "mail_archive",
    "mail_accounts",
    "mail_list_folders",
    "mail_search",
    "mail_triage",
    "calendar_import_ics",
    "calendar_export_ics",
    "calendar_accept_invite",
    "contact_lookup",
    "browser_open",
    "browser_read",
    "browser_click",
    "browser_fill",
    "browser_screenshot",
    "propose_patch",
    "apply_patch",
    "download_url",
    "load_skill",
    "spawn_subagent",
    "run_in_background",
    "echo_params",
    "file_index_build",
    "file_index_search",
    "file_index_status",
    "file_index_clear",
    "watch_add",
    "watch_check",
    "watch_list",
    "watch_remove",
    "daily_briefing",
    "schedule_create",
    "schedule_list",
    "schedule_delete",
    "gateway_health",
    "triage_windows",
    "triage_port",
    "triage_process",
    "triage_proxy",
    "triage_disk",
    "pipeline_add",
    "pipeline_dedup",
    "pipeline_status",
    "pipeline_group",
    "pipeline_ledger",
)


def build_tool_specs() -> dict[str, ToolSpec]:
    """汇总全部领域模块的工具定义，按既定顺序返回名称到 ToolSpec 的映射。"""
    merged: dict[str, ToolSpec] = {}
    for module in _SPEC_MODULES:
        merged.update(module.build_specs())
    missing = [name for name in _ORDER if name not in merged]
    extra = [name for name in merged if name not in set(_ORDER)]
    if missing or extra:
        raise RuntimeError(f"工具定义与汇总清单不一致：缺少 {missing}，多余 {extra}")
    return {name: merged[name] for name in _ORDER}


__all__ = ["CAPABILITIES", "ToolSpec", "build_tool_specs"]
