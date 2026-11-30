"""斜杠命令实现（规格 3.3）。

每个命令一个处理函数，统一返回 :class:`CommandOutcome`：
- ``output``：需要打印的文本（多行用换行分隔）；
- ``exit_requested``：是否请求退出 CLI；
- ``session_cleared``：是否已清空当前会话上下文。

约定：
- 命令名小写匹配，参数取命令后的剩余文本并去除首尾空白；
- 记忆读写一律通过 ``agent.memory``，模型状态一律通过 ``agent.provider``，
  本模块不直接读写任何 JSON 文件；
- 网关不可用、模型列表拉取失败等异常一律转成可读提示，不向上抛出。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

try:  # provider 由 pi 并行提供；缺失时降级为可读提示，不崩溃。
    from agent import provider
except Exception:  # noqa: BLE001 - 缺少网关模块属于预期内的降级场景
    provider = None  # type: ignore[assignment]


# 命令说明表：/help 直接展示，也用于校验命令名是否合法。
COMMAND_HELP: list[tuple[str, str]] = [
    ("help", "显示本帮助与全部命令列表"),
    ("models", "拉取并列出网关当前可用的模型 id"),
    ("model", "不带参数显示当前模型；带参数切换当前会话模型"),
    ("todos", "列出待办条目（id、内容、状态）"),
    ("memory", "显示当前偏好与记忆文件条目计数"),
    ("clear", "清空当前会话上下文（保留 data/history.json）"),
    ("exit", "退出 CLI"),
]

UNKNOWN_COMMAND_MESSAGE = "未识别的命令，输入 /help 查看列表。"
PROVIDER_UNAVAILABLE_MESSAGE = "模型网关模块暂不可用，无法执行该命令。"

# 统计历史条目数量时使用的上限（load_history 按 limit 截断）。
_HISTORY_COUNT_LIMIT = 1_000_000


@dataclass
class CommandOutcome:
    """命令执行结果。"""

    output: str = ""
    exit_requested: bool = False
    session_cleared: bool = False


@dataclass
class CommandContext:
    """命令执行上下文。

    ``session`` 为当前会话对象（需提供 ``clear()``），``style`` 为渲染样式对象。
    """

    session: Any = None
    style: Any = None


def parse_command(text: str) -> tuple[str, str] | None:
    """解析斜杠命令。

    参数：text 为用户输入的原始行。
    返回：``(命令名小写, 参数文本)``；不是斜杠命令时返回 ``None``。
    """
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return None
    body = stripped[1:].strip()
    if not body:
        return "", ""
    parts = body.split(None, 1)
    name = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return name, args


def _error_text(exc: Exception) -> str:
    """把异常转换为可读中文提示。"""
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


# ---------------------------------------------------------------------------
# 各命令处理函数
# ---------------------------------------------------------------------------
def cmd_help(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/help：列出全部斜杠命令及说明。"""
    lines = ["可用命令："]
    for name, description in COMMAND_HELP:
        lines.append(f"  /{name:<7} {description}")
    return CommandOutcome(output="\n".join(lines))


def cmd_models(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/models：拉取网关模型列表并展示。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    try:
        models = provider.list_models()
    except Exception as exc:  # noqa: BLE001 - 网关异常转可读提示
        return CommandOutcome(output=f"模型网关暂不可用：{_error_text(exc)}")
    if not models:
        return CommandOutcome(output="网关当前没有返回可用模型。")
    lines = [f"可用模型（{len(models)} 个）："]
    lines.extend(f"  {name}" for name in models)
    return CommandOutcome(output="\n".join(lines))


def cmd_model(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/model [模型名]：显示当前模型，或切换当前会话模型。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)

    if not args:
        try:
            active = provider.get_active_model()
        except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
            active = None
        try:
            current = provider.resolve_model()
        except Exception as exc:  # noqa: BLE001 - 未配置模型时给可读提示
            return CommandOutcome(output=f"尚未配置模型：{_error_text(exc)}")
        source = "会话切换" if active else "默认配置"
        return CommandOutcome(output=f"当前模型：{current}（来源：{source}）")

    try:
        provider.set_active_model(args)
    except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
        return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")

    # 规格 4.4：允许切换到列表外的模型，但给出提示。
    hint = ""
    try:
        models = provider.list_models()
    except Exception:  # noqa: BLE001 - 列表拉取失败不影响切换结果
        models = None
    if models is not None and args not in models:
        hint = "\n提示：该模型名未出现在当前列表中，仍已切换；网关若不支持会返回错误。"

    return CommandOutcome(output=f"已切换当前会话模型为：{args}{hint}")


def cmd_todos(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/todos：列出待办条目（id、内容、状态）。"""
    from agent import memory

    try:
        todos = memory.load_todos()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取待办失败：{exc}")

    if not todos:
        return CommandOutcome(output="当前没有待办条目。")

    pending = sum(1 for item in todos if item.get("status") == "pending")
    done = len(todos) - pending
    lines = [f"待办（{len(todos)} 条：待完成 {pending}，已完成 {done}）："]
    for item in todos:
        todo_id = str(item.get("id") or "?")
        text = str(item.get("text") or "").strip()
        status = str(item.get("status") or "unknown")
        lines.append(f"  {todo_id}  [{status}]  {text}")
    return CommandOutcome(output="\n".join(lines))


def cmd_memory(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/memory：显示当前偏好与记忆文件条目计数。"""
    from agent import memory

    try:
        preferences = memory.load_preferences()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取偏好失败：{exc}")

    try:
        todos_count = len(memory.load_todos())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        todos_count = -1
    try:
        history_count = len(memory.load_history(_HISTORY_COUNT_LIMIT))
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        history_count = -1

    def _count(value: int) -> str:
        return str(value) if value >= 0 else "读取失败"

    lines = [
        "当前偏好：",
        f"  称呼：{preferences.get('name') or '未设置'}",
        f"  人设：{preferences.get('persona') or '未设置'}",
        f"  语气：{preferences.get('tone') or '未设置'}",
        f"  回复长度：{preferences.get('reply_length') or '未设置'}",
        f"  回复结构：{preferences.get('structure') or '未设置'}",
        "记忆条目计数：",
        f"  偏好：{len(preferences)} 项",
        f"  待办：{_count(todos_count)} 条",
        f"  历史：{_count(history_count)} 条",
    ]
    return CommandOutcome(output="\n".join(lines))


def cmd_clear(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/clear：清空当前会话上下文，不删除已持久化的历史 JSON。"""
    if ctx.session is None or not hasattr(ctx.session, "clear"):
        return CommandOutcome(output="当前没有可清空的会话上下文。")
    ctx.session.clear()
    return CommandOutcome(
        output="已清空当前会话上下文（data/history.json 保留，未删除）。",
        session_cleared=True,
    )


def cmd_exit(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/exit：退出 CLI。"""
    return CommandOutcome(output="再见。", exit_requested=True)


# 命令名 → 处理函数
_HANDLERS = {
    "help": cmd_help,
    "models": cmd_models,
    "model": cmd_model,
    "todos": cmd_todos,
    "memory": cmd_memory,
    "clear": cmd_clear,
    "exit": cmd_exit,
}


def dispatch(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """分发斜杠命令。

    参数：name 为命令名（已小写），args 为参数文本，ctx 为执行上下文。
    返回：:class:`CommandOutcome`；未知命令返回可读提示。
    """
    handler = _HANDLERS.get(name)
    if handler is None:
        return CommandOutcome(output=UNKNOWN_COMMAND_MESSAGE)
    try:
        return handler(ctx, args)
    except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
        return CommandOutcome(output=f"命令执行失败：{exc}")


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
    "UNKNOWN_COMMAND_MESSAGE",
    "CommandContext",
    "CommandOutcome",
    "cmd_clear",
    "cmd_exit",
    "cmd_help",
    "cmd_memory",
    "cmd_model",
    "cmd_models",
    "cmd_todos",
    "dispatch",
    "dispatch_command",
    "parse_command",
]
