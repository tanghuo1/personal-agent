"""斜杠命令包：公开 API 与 ``cli.commands`` 导入路径保持不变。

实现按命令组拆分到各子模块；本文件负责聚合处理表与顶层分发。
"""

from __future__ import annotations

from agent import config
from agent import secrets as secret_store
from agent.commands_core import COMMANDS

from .approvals import (
    APPROVALS_FILENAME,
    _JsonApprovalStore,
    _RegistryApprovalStore,
    _approval_store,
    _approvals_path,
    _daemon_approval_registry,
    _pending_approvals,
    cmd_approvals,
)
from .base import (
    COMMAND_HELP,
    DESKTOP_SECRET_DELETE_MESSAGE,
    DESKTOP_SECRET_SET_MESSAGE,
    MCP_COMMAND_PREFIX,
    MCP_UNAVAILABLE_MESSAGE,
    PLAN_APPLY_MESSAGE,
    PLAN_ENTERED_MESSAGE,
    PROVIDER_UNAVAILABLE_MESSAGE,
    SESSION_MODES,
    SESSION_MODE_NORMAL,
    SESSION_MODE_PLAN,
    SKILLS_UNAVAILABLE_MESSAGE,
    SKILL_COMMAND_PREFIX,
    UNKNOWN_COMMAND_MESSAGE,
    CommandContext,
    CommandOutcome,
    _FALLBACK_MODE,
    _error_text,
    _run_kernel_turn,
    first_run_hint,
    logger,
    mask_key,
    parse_command,
    skills,
    sync_completion_entries,
    sync_mcp_completion_entries,
)
from .basic import (
    cmd_apply,
    cmd_config,
    cmd_doctor,
    cmd_help,
    cmd_model,
    cmd_models,
    cmd_plan,
    cmd_secret,
    cmd_usage,
    current_session_mode,
)
from .chat_cmds import (
    cmd_chat,
    cmd_clear,
    cmd_exit,
    cmd_resume,
    cmd_undo,
)
from .mcp_cmds import (
    _dispatch_mcp_command,
    cmd_mcp,
)
from .memory_cmds import (
    cmd_briefing,
    cmd_memory,
    cmd_rule,
    cmd_todos,
    rule_proposal_hint_lines,
)
from .skills_cmds import (
    _builtin_command_names,
    _dispatch_prompt,
    _dispatch_skill,
    cmd_prompts,
    cmd_skill,
    cmd_skills,
)
from .tasks_session import (
    cmd_session,
    cmd_tasks,
)

# 命令名 → 处理函数（从 commands_core 单一来源生成）
_HANDLERS = {
    command.name: globals()[command.handler_name] for command in COMMANDS
}
_COMMANDS_BY_NAME = {command.name: command for command in COMMANDS}


def dispatch(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """分发斜杠命令。

    参数：name 为命令名（已小写），args 为参数文本，ctx 为执行上下文。
    返回：:class:`CommandOutcome`；未知命令返回可读提示。

    优先级：内置命令（``_HANDLERS``）→ ``/skill:<名称>`` → ``/mcp__<server>__<prompt>``
    → ``prompts/*.md`` 模板。同名时内置命令优先，避免模板文件盖掉内置命令。
    """
    command_def = _COMMANDS_BY_NAME.get(name)
    surface = getattr(ctx, "surface", "cli") or "cli"
    if command_def is not None and surface not in command_def.surfaces:
        return CommandOutcome(
            output=f"命令 /{command_def.name} 仅在 CLI 可用。"
        )
    handler = _HANDLERS.get(name)
    try:
        if handler is not None:
            return handler(ctx, args)
        if skills is not None and name.startswith(SKILL_COMMAND_PREFIX):
            return _dispatch_skill(name, args, ctx)
        if name.startswith(MCP_COMMAND_PREFIX):
            return _dispatch_mcp_command(name, args, ctx)
        if skills is not None:
            template = skills.find_prompt(name)
            if template is not None:
                return _dispatch_prompt(template, args, ctx)
    except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
        return CommandOutcome(output=f"命令执行失败：{exc}")
    return CommandOutcome(output=UNKNOWN_COMMAND_MESSAGE)


def dispatch_command(text: str, ctx: CommandContext | None = None) -> str:
    """按整行输入执行斜杠命令，返回可直接展示的文本。

    参数：text 为用户输入的原始行；ctx 为执行上下文（可为 None）。
    返回：命令输出文本；不是斜杠命令时返回空串。
    """
    parsed = parse_command(text)
    if parsed is None:
        return ""
    name, args = parsed
    return dispatch(name, args, ctx or CommandContext()).output


__all__ = [
    "COMMAND_HELP",
    "DESKTOP_SECRET_SET_MESSAGE",
    "DESKTOP_SECRET_DELETE_MESSAGE",
    "UNKNOWN_COMMAND_MESSAGE",
    "SESSION_MODE_NORMAL",
    "SESSION_MODE_PLAN",
    "PLAN_ENTERED_MESSAGE",
    "PLAN_APPLY_MESSAGE",
    "CommandContext",
    "CommandOutcome",
    "current_session_mode",
    "cmd_apply",
    "cmd_plan",
    "cmd_tasks",
    "cmd_session",
    "cmd_skills",
    "cmd_skill",
    "cmd_prompts",
    "cmd_mcp",
    "cmd_clear",
    "cmd_undo",
    "cmd_exit",
    "cmd_help",
    "cmd_memory",
    "cmd_rule",
    "rule_proposal_hint_lines",
    "cmd_secret",
    "cmd_chat",
    "cmd_resume",
    "cmd_model",
    "cmd_config",
    "cmd_doctor",
    "cmd_usage",
    "cmd_models",
    "cmd_todos",
    "cmd_briefing",
    "cmd_approvals",
    "dispatch",
    "dispatch_command",
    "first_run_hint",
    "mask_key",
    "parse_command",
    "sync_completion_entries",
    "sync_mcp_completion_entries",
]
