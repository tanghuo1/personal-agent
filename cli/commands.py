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

import math
import os
from dataclasses import dataclass
from typing import Any

from agent import config

try:  # provider 由 pi 并行提供；缺失时降级为可读提示，不崩溃。
    from agent import provider
except Exception:  # noqa: BLE001 - 缺少网关模块属于预期内的降级场景
    provider = None  # type: ignore[assignment]


# 命令说明表：/help 直接展示，也用于校验命令名是否合法。
COMMAND_HELP: list[tuple[str, str]] = [
    ("help", "显示本帮助与全部命令列表"),
    ("models", "拉取并列出网关当前可用的模型 id"),
    ("model", "不带参数显示当前模型；带参数切换当前会话模型"),
    ("usage", "查看 token 用量汇总；/usage requests [n] 查看最近请求"),
    ("todos", "列出待办条目（id、内容、状态）"),
    ("memory", "显示当前偏好与记忆文件条目计数"),
    ("config", "展示网关、模型、日志级别、数据目录等运行配置"),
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


def mask_key(value: str | None) -> str:
    """掩码展示密钥，敏感值不全文出现（/config 用）。

    规则：首 4 位 + ``****`` + 末 6 位；过短时只显示 ``***``。
    """
    if not value:
        return "<未配置>"
    if len(value) <= 10:
        return "***"
    return f"{value[:4]}****{value[-6:]}"


def first_run_hint() -> str | None:
    """首启检测：缺配置时返回一行引导，配置齐备返回 ``None``。

    判定：``.env`` 不存在，或环境中缺少 ``MAGPIE_BASE_URL`` /
    ``DEFAULT_MODEL`` 时视为首次启动。命令行参数与环境变量优先——
    只要二者已通过环境变量提供（含 .env 加载后的值），就不再提示。
    """
    env_file = config.PROJECT_ROOT / ".env"
    base_url = os.environ.get("MAGPIE_BASE_URL", "").strip()
    default_model = os.environ.get("DEFAULT_MODEL", "").strip()
    if base_url and default_model:
        return None
    if not env_file.exists():
        return (
            "提示：未检测到 .env，请复制 .env.example 并填写 "
            "MAGPIE_BASE_URL 与 DEFAULT_MODEL，或通过环境变量启动。"
        )
    return "提示：.env 缺少 MAGPIE_BASE_URL 或 DEFAULT_MODEL，请补全后重启。"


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


def cmd_config(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/config：展示运行配置（敏感值掩码）。"""
    settings = config.get_settings()

    active = None
    if provider is not None:
        try:
            active = provider.get_active_model()
        except Exception:  # noqa: BLE001 - 读取失败按未切换处理
            active = None

    default_model = settings.default_model or settings.model or "未配置"
    if active:
        session_model = f"{active}（会话切换）"
    else:
        session_model = f"{default_model}（默认）"

    lines = [
        "运行配置：",
        f"  网关地址：{settings.magpie_base_url}",
        f"  API Key：{mask_key(settings.magpie_api_key)}",
        f"  当前会话模型：{session_model}",
        f"  默认模型：{default_model}",
        f"  日志级别：{settings.log_level}",
        f"  数据目录：{settings.data_dir}",
        f"  历史上限：{settings.history_limit}",
    ]
    hint = first_run_hint()
    if hint:
        lines.append(hint)
    return CommandOutcome(output="\n".join(lines))


def _flatten(text: object) -> str:
    """把异常/多行文本压成单行，保证错误提示一行可读。"""
    return " ".join(str(text).split())


def _fmt_count(value: object) -> str:
    """整数千分位；None 或非数值返回 ``-``（不编造数字）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    return f"{int(value):,}"


def _fmt_cost(value: object) -> str:
    """费用格式化：去除多余零；无法解析返回空串（调用方据此省略）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return ""
    text = f"{number:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _fmt_time(value: object) -> str:
    """ISO 时间 → ``YYYY-MM-DD HH:MM:SS``；缺失返回 ``-``。"""
    text = str(value or "").strip()
    if not text:
        return "-"
    if "T" in text:
        date, _, rest = text.partition("T")
        return f"{date} {rest[:8]}".strip()
    return text


def _fmt_duration(value: object) -> str:
    """耗时毫秒 → ``x.xs`` / ``Nms``；缺失返回 ``-``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    ms = int(value)
    return f"{ms / 1000:.1f}s" if ms >= 1000 else f"{ms}ms"


def _usage_summary(period: str) -> CommandOutcome:
    """拉取并格式化用量汇总（费用有值才显示，None 省略）。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    try:
        summary = provider.get_usage_summary(period)
    except Exception as exc:  # noqa: BLE001 - 网关异常转单行提示
        return CommandOutcome(output=f"/usage 失败：{_flatten(_error_text(exc))}")

    agent = summary.get("agent") or "(未配置)"
    used_period = summary.get("period") or period
    header = f"用量汇总（period={used_period} · agent={agent}）："

    fields = ("calls", "input", "output", "cache_read", "cache_write", "cost", "errors")
    if not any(summary.get(name) is not None for name in fields):
        return CommandOutcome(output=f"{header}\n  暂无用量数据（网关未返回数值）。")

    lines = [header]
    field_lines = (
        ("请求次数", "calls"),
        ("输入 token", "input"),
        ("输出 token", "output"),
        ("缓存读 token", "cache_read"),
        ("缓存写 token", "cache_write"),
        ("错误", "errors"),
    )
    for label, key in field_lines:
        value = summary.get(key)
        if value is not None:
            lines.append(f"  {label}：{_fmt_count(value)}")
    cost = _fmt_cost(summary.get("cost"))
    if cost:
        lines.append(f"  费用：{cost}")
    if summary.get("since"):
        lines.append(f"  统计起点：{_fmt_time(summary['since'])}")
    if summary.get("scope") == "gateway":
        lines.append("  注意：网关未提供按 Agent 分项，以上为全网关汇总。")
    return CommandOutcome(output="\n".join(lines))


def _usage_requests(tokens_list: list[str]) -> CommandOutcome:
    """拉取并格式化最近 n 条请求记录（默认 5，上限 200）。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    limit = 5
    if tokens_list:
        raw = tokens_list[0]
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            return CommandOutcome(output=f"/usage requests 的参数必须是数字：{raw}")
        limit = max(1, min(200, limit))

    try:
        data = provider.get_usage_requests(limit=limit)
    except Exception as exc:  # noqa: BLE001 - 网关异常转单行提示
        return CommandOutcome(output=f"/usage requests 失败：{_flatten(_error_text(exc))}")

    records = data.get("records") or []
    agent = data.get("agent") or "(未配置)"
    used_period = data.get("period") or "30d"
    total = data.get("total")
    if not records:
        return CommandOutcome(
            output=f"最近请求（period={used_period} · agent={agent}）：暂无记录。"
        )

    total_text = _fmt_count(total) if total is not None else "?"
    lines = [
        f"最近请求（period={used_period} · agent={agent} · 共 {total_text} 条）：",
        "  时间                模型                            状态  输入/输出      耗时",
    ]
    for row in records:
        ts = _fmt_time(row.get("time"))
        model = str(row.get("model") or "-")[:30]
        status = row.get("status")
        status_text = str(status) if status is not None else "-"
        io_text = f"{_fmt_count(row.get('input'))}/{_fmt_count(row.get('output'))}"
        duration = _fmt_duration(row.get("duration_ms"))
        lines.append(f"  {ts:<19} {model:<30} {status_text:<5} {io_text:<13} {duration}")
    return CommandOutcome(output="\n".join(lines))


def cmd_usage(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """`/usage [period]` 或 `/usage requests [n]`：读取本 Agent 的用量。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    parts = (args or "").split()
    if parts and parts[0].lower() == "requests":
        return _usage_requests(parts[1:])
    default_period = getattr(provider, "DEFAULT_USAGE_PERIOD", "30d")
    period = parts[0] if parts else default_period
    return _usage_summary(period)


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
    # F4：/clear 同时重置会话累计用量（不影响持久化文件）。
    try:
        from agent import llm

        llm.reset_usage()
    except Exception:  # noqa: BLE001 - 用量模块不可用不影响清空会话
        pass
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
    "usage": cmd_usage,
    "config": cmd_config,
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
    "cmd_config",
    "cmd_usage",
    "cmd_models",
    "cmd_todos",
    "dispatch",
    "dispatch_command",
    "first_run_hint",
    "mask_key",
    "parse_command",
]
