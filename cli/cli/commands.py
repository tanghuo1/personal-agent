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

import getpass
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent import config
from agent import secrets as secret_store
from agent.logging_setup import get_logger

# v4 P1 #9/#10：技能目录与提示词模板。缺失时命令降级为可读提示，不崩启动。
try:
    from agent import skills
except Exception:  # noqa: BLE001 - 技能模块异常不应影响其它命令
    skills = None  # type: ignore[assignment]

try:  # provider 由 pi 并行提供；缺失时降级为可读提示，不崩溃。
    from agent import provider
except Exception:  # noqa: BLE001 - 缺少网关模块属于预期内的降级场景
    provider = None  # type: ignore[assignment]

from agent.commands_core import COMMANDS

logger = get_logger("cli.commands")


# 命令说明表：/help 直接展示，也用于校验命令名是否合法（来源：commands_core）。
COMMAND_HELP: list[tuple[str, str]] = [
    (command.name, command.description) for command in COMMANDS
]

UNKNOWN_COMMAND_MESSAGE = "未识别的命令，输入 /help 查看列表。"
PROVIDER_UNAVAILABLE_MESSAGE = "模型网关模块暂不可用，无法执行该命令。"
SKILLS_UNAVAILABLE_MESSAGE = "技能模块暂不可用，无法执行该命令。"
MCP_UNAVAILABLE_MESSAGE = "MCP 模块暂不可用，无法执行该命令。"

# 技能命令前缀：``/skill:<name>``；模板命令直接用文件名。
SKILL_COMMAND_PREFIX = "skill:"
# MCP prompt 命令前缀：``/mcp__<server>__<prompt>``。
MCP_COMMAND_PREFIX = "mcp__"

# 统计历史条目数量时使用的上限（load_history 按 limit 截断）。
_HISTORY_COUNT_LIMIT = 1_000_000

# 子命令用法提示（非法/缺失参数时展示）。
_MEMORY_USAGE = (
    "用法：/memory | /memory add <内容> | /memory list | /memory forget <id>"
    " | /memory export [文件路径]"
)
_CHAT_USAGE = "用法：/chat save <标签> | /chat list（标签限字母、数字、下划线、短横线，1-32 位）"
_RESUME_USAGE = "用法：/resume <标签>（标签见 /chat list）"
_MCP_USAGE = "用法：/mcp | /mcp tools | /mcp prompts | /mcp reload [server]"
_TASKS_USAGE = "用法：/tasks | /tasks show <id>"
_SESSION_USAGE = (
    "用法：/session | /session new [名称] | /session list | /session switch <id|名称>"
)
_SECRET_USAGE = (
    "用法：/secret set <名称> | /secret list | /secret delete <名称>"
    "（名称形如 mail/qq，也可写完整 secret://mail/qq）"
)
DESKTOP_SECRET_SET_MESSAGE = "请在 设置 → 凭据 中输入凭据值（桌面端不在对话中读取凭据）。"
DESKTOP_SECRET_DELETE_MESSAGE = "桌面端请在 设置 → 凭据 中管理凭据。"

# ---------------------------------------------------------------------------
# 阶段 III（P1 #11）：会话模式（normal / plan）
# ---------------------------------------------------------------------------
SESSION_MODE_NORMAL = "normal"
SESSION_MODE_PLAN = "plan"
SESSION_MODES: tuple[str, ...] = (SESSION_MODE_NORMAL, SESSION_MODE_PLAN)
PLAN_ENTERED_MESSAGE = "已进入计划模式：只读工具可用，写文件/执行命令被禁用；/apply 退出"
PLAN_APPLY_MESSAGE = (
    "已退出计划模式：写文件与执行命令恢复可用（仍受 PERMISSION_MODE 约束）。"
)
# 没有 Session 对象时（一次性命令、自检脚本直接调 dispatch）退回进程级记录；
# REPL 下以 ``session.mode`` 为准，两者不会互相覆盖出错。
_FALLBACK_MODE = SESSION_MODE_NORMAL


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
    ``session_manager`` 为多会话管理器（缺省用 ``cli.sessions.get_manager()``）；
    ``on_session_switch`` 在 ``/session new|switch`` 成功后回调（界面用它换 Transcript）。
    """

    session: Any = None
    style: Any = None
    session_manager: Any = None
    on_session_switch: Any = None
    # R11：命令来源界面（cli / desktop）。桌面端命令作用于请求携带的会话。
    surface: str = "cli"


def parse_command(text: str) -> tuple[str, str] | None:
    """解析斜杠命令。

    参数：text 为用户输入的原始行。
    返回：``(命令名小写, 参数文本)``；不是斜杠命令时返回 ``None``。

    副作用：每行输入先结算上一轮的一次性技能（``/skill:<名称>`` 注入后清空）。
    REPL 每读一行都会调用本函数，因此这里就是“上一轮结束”的可靠落点。
    """
    # 每读一行先结算上一轮的一次性技能（“注入后清空”的落点）。
    if skills is not None:
        try:
            skills.begin_input_line()
        except Exception as exc:  # noqa: BLE001 - 结算失败不影响命令解析
            logger.warning("结算一次性技能失败：%s", exc)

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
    """首启检测：配置不全时返回一行提示，配置齐备返回 ``None``。

    ``DEFAULT_MODEL`` 留空是设计允许的（由 ``data/config.json`` 或 Magpie Agents
    页决定实际模型），所以只有真的缺 ``MAGPIE_BASE_URL`` 时才是“需要配置”；
    仅模型为空时只给一句语气中性的提示，不说“缺少/请补全”。

    判定依据是环境变量（.env 加载后也在其中）：
    - 缺 ``MAGPIE_BASE_URL`` → 提示配置网关地址（默认值取自 ``agent.config``）；
    - 仅 ``DEFAULT_MODEL`` 为空 → 提示可由 config.json / Magpie 决定；
    - 两者都有 → ``None``（不提示）。
    """
    base_url = os.environ.get("MAGPIE_BASE_URL", "").strip()
    default_model = os.environ.get("DEFAULT_MODEL", "").strip()
    if not base_url:
        return (
            "提示：请配置 MAGPIE_BASE_URL"
            f"（默认 {config.DEFAULT_MAGPIE_BASE_URL}）。"
        )
    if not default_model:
        return (
            "提示：DEFAULT_MODEL 未设置（留空时由 data/config.json 或 Magpie 选择"
            "决定；也可在此填写固定模型）。"
        )
    return None


# ---------------------------------------------------------------------------
# 各命令处理函数
# ---------------------------------------------------------------------------
def sync_completion_entries() -> list[str]:
    """把技能、模板与 MCP prompt 命令注入补全表（``cli.completion.register_commands``）。

    命令表与补全同源：新增命令都经 ``register_commands`` 写入“默认候选表”，
    REPL 的下拉因而与 ``/skills``、``/prompts``、``/mcp prompts`` 一致。
    ``cli.completion`` 或 prompt_toolkit 不可用（非 TTY 环境、依赖缺失）时静默
    降级，返回空列表，不影响命令本身执行。
    返回：本次注入的命令名列表（带 ``skill:`` 前缀与 ``mcp__`` 前缀的也在其中）。
    """
    names: list[str] = []
    names.extend(_sync_skill_completion_entries())
    names.extend(sync_mcp_completion_entries())
    return names


def _sync_skill_completion_entries() -> list[str]:
    """把技能与模板命令注入补全表（缺依赖时静默降级）。"""
    if skills is None:
        return []
    try:
        from .completion import register_commands
    except Exception as exc:  # noqa: BLE001 - 补全模块/依赖缺失：降级
        logger.debug("补全模块不可用，跳过命令注入：%s", exc)
        return []

    entries: list[tuple[str, str, str]] = []
    try:
        entries.extend(skills.skill_command_entries())
        entries.extend(skills.prompt_command_entries())
    except Exception as exc:  # noqa: BLE001 - 扫描异常不影响已知候选
        logger.warning("生成技能/模板命令候选项失败：%s", exc)
    if not entries:
        return []
    try:
        added = register_commands(entries)
    except Exception as exc:  # noqa: BLE001 - 注册异常不影响命令执行
        logger.warning("注入技能/模板命令到补全表失败：%s", exc)
        return []
    return [entry.name for entry in added]


def sync_mcp_completion_entries() -> list[str]:
    """把 MCP prompt 命令（``/mcp__<server>__<prompt>``）注入补全表。

    与技能/模板走同一个注册接口（``cli.completion.register_commands``），
    保证 REPL 下拉里能直接选到 MCP prompt 命令。

    返回：本次注入的命令名列表；MCP 不可用或没有 prompt 时返回空列表。
    """
    bridge = _mcp_bridge_module()
    if bridge is None:
        return []
    try:
        entries = bridge.prompt_command_entries()
    except Exception as exc:  # noqa: BLE001 - 枚举异常不影响其它候选
        logger.debug("生成 MCP prompt 命令候选项失败：%s", exc)
        return []
    if not entries:
        return []
    try:
        from .completion import register_commands
    except Exception as exc:  # noqa: BLE001 - 补全模块/依赖缺失：降级
        logger.debug("补全模块不可用，跳过 MCP 命令注入：%s", exc)
        return []
    try:
        added = register_commands(entries)
    except Exception as exc:  # noqa: BLE001 - 注册异常不影响命令执行
        logger.warning("注入 MCP 命令到补全表失败：%s", exc)
        return []
    return [entry.name for entry in added]


def cmd_help(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/help：列出全部斜杠命令及说明。"""
    lines = ["可用命令："]
    for name, description in COMMAND_HELP:
        lines.append(f"  /{name:<7} {description}")
    return CommandOutcome(output="\n".join(lines))


def current_session_mode(ctx: CommandContext | None = None) -> str:
    """返回当前会话模式：``normal`` 或 ``plan``。

    优先读 ``ctx.session.mode``（REPL 会话级状态）；没有可用 Session 时
    退回进程级记录（一次性命令 / 自检脚本）。非法值按 ``normal`` 处理。

    参数：ctx 为命令上下文（可为 None）。
    返回：``normal`` 或 ``plan``。
    """
    session = getattr(ctx, "session", None)
    mode = getattr(session, "mode", None)
    if isinstance(mode, str) and mode.strip().lower() in SESSION_MODES:
        return mode.strip().lower()
    return _FALLBACK_MODE


def _write_session_mode(ctx: CommandContext | None, mode: str) -> str:
    """写入会话模式（同时更新进程级回退值），返回归一化后的模式。"""
    global _FALLBACK_MODE
    value = mode if mode in SESSION_MODES else SESSION_MODE_NORMAL
    _FALLBACK_MODE = value
    session = getattr(ctx, "session", None)
    if session is not None:
        try:
            session.mode = value
        except Exception as exc:  # noqa: BLE001 - 只读/自定义 Session 降级到回退值
            logger.debug("会话不支持设置 mode，已使用进程级回退值：%s", exc)
    return value


def cmd_plan(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/plan：进入计划模式（只读规划，写文件与执行命令被禁用）。"""
    _write_session_mode(ctx, SESSION_MODE_PLAN)
    return CommandOutcome(output=PLAN_ENTERED_MESSAGE)


def cmd_apply(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/apply：退出计划模式，恢复写文件与执行命令（仍受权限模式约束）。"""
    if current_session_mode(ctx) == SESSION_MODE_NORMAL:
        # 本来就在普通模式：不报错，只回显当前状态。
        return CommandOutcome(output="当前不在计划模式，无需 /apply。")
    _write_session_mode(ctx, SESSION_MODE_NORMAL)
    return CommandOutcome(output=PLAN_APPLY_MESSAGE)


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
    session = getattr(ctx, "session", None)
    get_session_model = getattr(session, "current_model", None)
    set_session_model = getattr(session, "set_model", None)
    get_session_model = get_session_model if callable(get_session_model) else None
    set_session_model = set_session_model if callable(set_session_model) else None
    if provider is None and set_session_model is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)

    if not args:
        if get_session_model is not None:
            try:
                active = get_session_model()
            except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
                active = None
            active = str(active or "").strip() or None
        elif provider is not None:
            try:
                active = provider.get_active_model()
            except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
                active = None
        else:
            active = None
        if active:
            return CommandOutcome(output=f"当前模型：{active}（来源：会话切换）")
        if provider is None:
            return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
        try:
            current = provider.resolve_model()
        except Exception as exc:  # noqa: BLE001 - 未配置模型时给可读提示
            return CommandOutcome(output=f"尚未配置模型：{_error_text(exc)}")
        return CommandOutcome(output=f"当前模型：{current}（来源：默认配置）")

    if set_session_model is not None:
        # R11：桌面端会话模型写回 daemon 的会话记录，不动进程级 active_model。
        try:
            set_session_model(args)
        except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
            return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")
    else:
        if provider is None:
            return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
        try:
            provider.set_active_model(args)
        except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
            return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")

        # W4 阶段 V：会话模型属于当前会话，切走再切回来要还在（非默认会话落盘）。
        try:
            from . import sessions as sessions_module

            sessions_module.get_manager().save_active_model(args)
        except Exception as exc:  # noqa: BLE001 - 同步失败不影响切换结果
            logger.debug("同步会话模型失败：%s", exc)

    # 规格 4.4：允许切换到列表外的模型，但给出提示。
    hint = ""
    if provider is not None:
        try:
            models = provider.list_models()
        except Exception:  # noqa: BLE001 - 列表拉取失败不影响切换结果
            models = None
        if models is not None and args not in models:
            hint = "\n提示：该模型名未出现在当前列表中，仍已切换；网关若不支持会返回错误。"

    return CommandOutcome(output=f"已切换当前会话模型为：{args}{hint}")


def _meta_price(value: object) -> float | None:
    """模型单价：非数值 / 非正数返回 ``None``（不写 0，不编造默认值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _price_text(price: float) -> str:
    """单价文本：``$0.66 / 1M tokens（$0.00000066 / token）``。"""
    per_token = f"{price:.10f}".rstrip("0")
    if not per_token or per_token == "0":
        per_token = "0"
    return f"${price * 1_000_000:.2f} / 1M tokens（${per_token} / token）"


def _model_meta_lines(model: str) -> list[str]:
    """``/config`` 的模型元数据行：上下文窗口 + 单价（取不到显示「未知」）。

    元数据来自 ``agent.provider.get_model_info()``（网关 ``GET /v1/models``）：
    上下文窗口与单价都可能缺失，缺失一律显示「未知」，不编造数字。
    惰性导入 + 函数内 try/except：网关不可用时只降级这两行，不影响命令本身。

    参数：model 为当前会话模型 / 默认模型名。
    返回：两行展示文本（``模型上下文窗口`` 与 ``模型单价``）。
    """
    name = str(model or "").strip()
    info: Any = None
    if name:
        try:
            from agent.provider import get_model_info

            info = get_model_info(name)
        except Exception as exc:  # noqa: BLE001 - 元数据取不到按未知处理
            logger.debug("读取模型元数据失败（按未知处理）：%s", exc)
            info = None

    if not isinstance(info, dict):
        return ["  模型上下文窗口：未知", "  模型单价：未知"]

    window = info.get("context_window")
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        window_text = f"{window:,} tokens"
    else:
        window_text = "未知"

    prompt_price = _meta_price(info.get("prompt_price"))
    completion_price = _meta_price(info.get("completion_price"))
    if prompt_price is None and completion_price is None:
        price_text = "未知"
    else:
        parts: list[str] = []
        if prompt_price is not None:
            parts.append(f"输入 {_price_text(prompt_price)}")
        if completion_price is not None:
            parts.append(f"输出 {_price_text(completion_price)}")
        price_text = " · ".join(parts)

    return [
        f"  模型上下文窗口：{window_text}",
        f"  模型单价：{price_text}",
    ]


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

    # W5：当前模型的上下文窗口与单价（网关元数据；取不到显示「未知」）。
    meta_lines = _model_meta_lines(
        active or (settings.default_model or settings.model or "")
    )

    lines = [
        "运行配置：",
        f"  网关地址：{settings.magpie_base_url}",
        f"  API Key：{mask_key(settings.magpie_api_key)}",
        f"  当前会话模型：{session_model}",
        f"  默认模型：{default_model}",
        *meta_lines,
        f"  日志级别：{settings.log_level}",
        f"  数据目录：{settings.data_dir}",
        f"  历史上限：{settings.history_limit}",
    ]
    hint = first_run_hint()
    if hint:
        lines.append(hint)
    return CommandOutcome(output="\n".join(lines))


def _safe_int(value: object) -> int:
    """安全取整数：非数值/异常一律按 0 处理（面板计数不因脏数据报错）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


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


def cmd_secret(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/secret：系统凭据库管理（set / list / delete）。

    - ``/secret set <名称>``：用 getpass 不回显读取凭据值并存入 keyring；
    - ``/secret list``：只列出已保存的名称，不输出任何凭据值；
    - ``/secret delete <名称>``：二次确认后删除。
    """
    parts = (args or "").strip().split(maxsplit=1)
    if not parts:
        return CommandOutcome(output=_SECRET_USAGE)
    sub = parts[0].lower()
    name = parts[1].strip() if len(parts) > 1 else ""

    if sub == "list":
        names = secret_store.list_secret_names()
        if not names:
            return CommandOutcome(output="凭据库中暂无已保存的凭据名称。")
        lines = ["已保存的凭据（仅名称）："] + [f"  {item}" for item in names]
        return CommandOutcome(output="\n".join(lines))

    if sub == "set":
        if not name:
            return CommandOutcome(output=_SECRET_USAGE)
        if getattr(ctx, "surface", "cli") != "cli":
            # R11：桌面端绝不在 daemon 进程里调用 getpass（无控制台会挂起）。
            return CommandOutcome(output=DESKTOP_SECRET_SET_MESSAGE)
        try:
            value = getpass.getpass(f"请输入 {name} 的凭据值（不回显）：")
        except (EOFError, KeyboardInterrupt):
            return CommandOutcome(output="已取消。")
        if not value:
            return CommandOutcome(output="凭据值不能为空，未保存。")
        if not secret_store.set_secret(name, value):
            return CommandOutcome(output="保存失败：系统凭据库不可用。")
        return CommandOutcome(
            output=f"已保存凭据：{name}（值不会显示；在 .env 中用 secret://{name} 引用）"
        )

    if sub == "delete":
        if not name:
            return CommandOutcome(output=_SECRET_USAGE)
        if getattr(ctx, "surface", "cli") != "cli":
            return CommandOutcome(output=DESKTOP_SECRET_DELETE_MESSAGE)
        try:
            answer = input(f"确认删除凭据 {name}？[y/N] ")
        except (EOFError, KeyboardInterrupt):
            return CommandOutcome(output="已取消。")
        if answer.strip().lower() not in {"y", "yes", "是", "确认"}:
            return CommandOutcome(output="已取消，未删除。")
        if not secret_store.delete_secret(name):
            return CommandOutcome(output="删除失败：凭据不存在或系统凭据库不可用。")
        return CommandOutcome(output=f"已删除凭据：{name}")

    return CommandOutcome(output=_SECRET_USAGE)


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


def cmd_skills(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/skills：列出可用技能（项目 skills/ 优先，其次用户目录）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_skills()
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描技能失败：{_error_text(exc)}")

    sync_completion_entries()

    if not scan.skills:
        lines = [
            "当前没有可用技能。",
            f"放置方式：{skills.project_skills_dir()}\\<名称>\\SKILL.md"
            f"（用户目录：{skills.user_skills_dir()}）",
            "安装：/skill install <本地文件夹 | https://github.com/owner/repo[/tree/ref/path]>",
        ]
    else:
        lines = [f"可用技能（{len(scan.skills)} 个）："]
        width = max(len(skill.name) for skill in scan.skills)
        for skill in scan.skills:
            lines.append(
                f"  {skill.name:<{width}}  [{skill.source_label}]"
                f"{f'  来源：{skill.origin_label}' if skill.origin_label else ''}  "
                f"{skill.description or '（无描述）'}"
            )
        lines.append("用 /skill:<名称> 载入该技能完整指令（一次性，本轮生效）。")
        lines.append("安装/移除：/skill install <本地文件夹|GitHub链接> | /skill remove <名称>")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


_SKILL_USAGE = (
    "用法：/skill install <本地文件夹 | https://github.com/owner/repo[/tree/ref/path]>"
    " | /skill install --confirm <token> | /skill remove <名称>"
)


def cmd_skill(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """F4 ``/skill``：安装（本地/GitHub）与移除技能；安装必须先预览并确认。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    text = str(args or "").strip()
    if not text:
        return CommandOutcome(output=_SKILL_USAGE)
    parts = text.split(None, 1)
    sub = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub in {"list", "ls"}:
        return cmd_skills(ctx, "")
    if sub in {"install", "add"}:
        return _skill_install(ctx, rest)
    if sub in {"remove", "uninstall", "rm", "delete"}:
        if not rest:
            return CommandOutcome(output="用法：/skill remove <名称>")
        name = rest.split()[0]
        try:
            result = skills.remove_installed_skill(name)
        except getattr(skills, "SkillInstallError", ValueError) as exc:
            return CommandOutcome(output=f"移除失败：{getattr(exc, 'message', str(exc))}")
        except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
            return CommandOutcome(output=f"移除失败：{_error_text(exc)}")
        sync_completion_entries()
        return CommandOutcome(output=f"已移除技能 {result['removed']}（{result['path']}）。")
    return CommandOutcome(output=_SKILL_USAGE)


def _skill_install(ctx: CommandContext, rest: str) -> CommandOutcome:
    """``/skill install``：预览 → 用户确认（任何权限模式都要确认）→ 原子落盘。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    tokens = rest.split()
    if len(tokens) >= 2 and tokens[0].lower() in {"--confirm", "-c", "confirm"}:
        return _skill_install_confirm(tokens[1])
    source = rest.strip().strip("\"'")
    if not source:
        return CommandOutcome(output=_SKILL_USAGE)
    try:
        plan = skills.prepare_skill_install(source)
    except getattr(skills, "SkillInstallError", ValueError) as exc:
        return CommandOutcome(output=f"安装被拒绝：{getattr(exc, 'message', str(exc))}")
    except Exception as exc:  # noqa: BLE001 - 读取/下载异常转可读提示
        return CommandOutcome(output=f"安装预览失败：{_error_text(exc)}")
    preview = skills.format_skill_install_preview(plan)
    confirm_hint = f"/skill install --confirm {plan.token}"
    if getattr(ctx, "surface", "cli") != "cli":
        return CommandOutcome(
            output=f"{preview}\n确认安装请执行：{confirm_hint}（桌面端可用技能页确认按钮）。"
        )
    try:
        # 交互终端下先展示完整预览再询问；非 TTY 由返回的输出统一展示。
        import sys

        if getattr(sys.stdin, "isatty", lambda: False)():
            print(preview)
        answer = input("确认安装该技能？[y/N] ")
    except (EOFError, OSError, RuntimeError):
        return CommandOutcome(
            output=f"{preview}\n未确认，未写入任何文件。确认安装请执行：{confirm_hint}"
        )
    if answer.strip().lower() in {"y", "yes", "是", "确认", "确定"}:
        outcome = _skill_install_confirm(plan.token)
        return CommandOutcome(output=f"{preview}\n{outcome.output}")
    try:
        skills.cancel_skill_install(plan.token)
    except Exception:  # noqa: BLE001 - 取消失败不影响提示
        pass
    return CommandOutcome(output=f"{preview}\n已取消，未安装。")


def _skill_install_confirm(token: str) -> CommandOutcome:
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        result = skills.confirm_skill_install(token)
    except getattr(skills, "SkillInstallError", ValueError) as exc:
        return CommandOutcome(output=f"安装失败：{getattr(exc, 'message', str(exc))}")
    except Exception as exc:  # noqa: BLE001 - 写入异常转可读提示
        return CommandOutcome(output=f"安装失败：{_error_text(exc)}")
    sync_completion_entries()
    lines = [
        f"已安装技能 {result['name']} 到 {result['path']}。",
        f"来源与校验信息已写入 {result['path']}\\.source.json。",
    ]
    if result.get("overwritten"):
        lines.insert(0, f"已覆盖同名技能 {result['name']}。")
    return CommandOutcome(output="\n".join(lines))


def _builtin_command_names() -> set[str]:
    """返回内置命令名集合。

    必须运行时求值：``_HANDLERS`` 定义在本文件下方，模块导入时还不存在。
    """
    return set(_HANDLERS)


def cmd_prompts(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/prompts：列出提示词模板（``prompts/*.md`` → ``/文件名``）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_prompts(reserved_names=_builtin_command_names())
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描提示词模板失败：{_error_text(exc)}")

    sync_completion_entries()

    if not scan.templates:
        lines = [
            "当前没有提示词模板。",
            f"放置方式：{skills.project_prompts_dir()}\\<名称>.md"
            f"（用户目录：{skills.user_prompts_dir()}）",
        ]
    else:
        lines = [f"提示词模板（{len(scan.templates)} 个）："]
        width = max(len(template.name) for template in scan.templates)
        for template in scan.templates:
            description = template.description or "（无描述）"
            if template.conflicts_with_builtin:
                lines.append(
                    f"  /{template.name:<{width}}  [{template.source_label}]  "
                    f"✗ 与内置命令同名，不会生效  {description}"
                )
            else:
                lines.append(
                    f"  /{template.name:<{width}}  [{template.source_label}]  "
                    f"{description}"
                )
        lines.append("用法：/<模板名> <参数>（模板中的 $ARGUMENTS 替换为参数；无占位符时追加到末尾）。")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


# ---------------------------------------------------------------------------
# MCP 面板与 MCP prompt 命令（MASTER-PLAN 4.3 / 6.3）
# ---------------------------------------------------------------------------
def _mcp_bridge_module() -> Any:
    """返回 MCP 桥接模块；不可用时返回 ``None``（命令降级为可读提示）。"""
    try:
        from agent import mcp_bridge
    except Exception as exc:  # noqa: BLE001 - MCP 模块异常不影响其它命令
        logger.debug("MCP 桥接模块不可用：%s", exc)
        return None
    return mcp_bridge


def _mcp_sdk_available() -> bool:
    """MCP SDK 是否已安装（缺失时面板给出安装提示）。"""
    try:
        import importlib

        importlib.import_module("mcp")
    except Exception:  # noqa: BLE001 - 缺依赖属于预期内的降级场景
        return False
    return True


def _mcp_config_hint(path: Any) -> list[str]:
    """没有 ``mcp.json`` 时的配置指引（可直接照着写）。"""
    return [
        f"未找到 MCP 配置文件：{path}",
        "配置方法：新建该文件，写入 JSON（servers 数组）：",
        '  {"servers": [{"name": "filesystem", "command": "npx",',
        '    "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/tmp"]}]}',
        "说明：文件存在即启用 MCP；也可用环境变量 MCP_ENABLED=1 强制开启、=0 关闭。",
    ]


def _ensure_mcp_started(bridge: Any) -> None:
    """需要时触发一次幂等的 MCP 初始化（让 ``/mcp`` 能看到真实状态）。

    失败只记日志：MCP 不可用时命令继续走降级路径，不抛栈。
    """
    try:
        bridge.ensure_mcp_registered()
    except Exception as exc:  # noqa: BLE001 - 初始化失败不影响命令展示
        logger.warning("MCP 初始化失败（已忽略）：%s", exc)


def _mcp_status_snapshot(bridge: Any, *, allow_init: bool = True) -> dict[str, Any]:
    """读取 MCP 状态摘要；配置存在但尚未连接时先做一次幂等初始化。"""
    try:
        status = bridge.get_mcp_status()
    except Exception as exc:  # noqa: BLE001 - 状态读取失败转可读提示
        raise RuntimeError(str(exc)) from exc
    servers = list(status.get("servers") or [])
    if not servers and allow_init:
        try:
            if config.mcp_config_file().is_file():
                _ensure_mcp_started(bridge)
                status = bridge.get_mcp_status()
                servers = list(status.get("servers") or [])
        except Exception as exc:  # noqa: BLE001 - 初始化失败保留原状态
            logger.warning("读取 MCP 状态后初始化失败（已忽略）：%s", exc)
    return dict(status)


def _mcp_overview(bridge: Any, status: dict[str, Any]) -> CommandOutcome:
    """``/mcp``：server 状态 + 工具数 + prompts 数。"""
    servers = list(status.get("servers") or [])
    lines = ["MCP 面板："]
    if not servers:
        lines.append("  （没有已连接的 MCP server）")
    else:
        lines.append(f"  {'server':<16} {'状态':<8} {'工具':>4} {'prompts':>8}")
        for server in servers:
            name = str(server.get("name") or "?")
            state = str(server.get("status") or "offline")
            tool_count = len(server.get("tools") or [])
            prompt_count = _safe_int(server.get("prompt_count"))
            lines.append(
                f"  {name:<16} {state:<8} {tool_count:>4} {prompt_count:>8}"
            )
            retries = _safe_int(server.get("retries"))
            if retries:
                last_error_at = str(server.get("last_error_at") or "")
                detail = f"      retries={retries}"
                if last_error_at:
                    detail += f"，last_error_at={last_error_at}"
                lines.append(detail)
            error = str(server.get("error") or "")
            if error:
                lines.append(f"      ! {error}")
    online = sum(1 for item in servers if item.get("status") == "online")
    lines.append(
        f"共 {len(servers)} 个 server：在线 {online}，离线 {len(servers) - online}；"
        f"工具 {_safe_int(status.get('tool_count'))} 个，"
        f"prompts {_safe_int(status.get('prompt_count'))} 个。"
    )
    lines.append("细分：/mcp tools（工具清单）、/mcp prompts（prompt 清单与命令名）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_tools_panel(status: dict[str, Any]) -> CommandOutcome:
    """``/mcp tools``：按 server 分组列出工具。"""
    servers = list(status.get("servers") or [])
    lines = ["MCP 工具："]
    total = 0
    for server in servers:
        name = str(server.get("name") or "?")
        state = str(server.get("status") or "offline")
        tools = list(server.get("tools") or [])
        total += len(tools)
        lines.append(f"  {name}（{state}）")
        if not tools:
            lines.append("    （无工具）" if state == "online" else "    （离线，未加载工具）")
            continue
        for tool in tools:
            lines.append(f"    - {tool}")
    lines.append(f"共 {total} 个工具（MCP 工具由模型自动调用，不需要斜杠命令）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_prompts_panel(bridge: Any, status: dict[str, Any]) -> CommandOutcome:
    """``/mcp prompts``：列出各 server 的 prompt 及其斜杠命令名。"""
    try:
        prompts = bridge.list_prompts()
    except Exception as exc:  # noqa: BLE001 - 枚举失败转可读提示
        return CommandOutcome(output=f"读取 MCP prompts 失败：{_error_text(exc)}")
    lines = [f"MCP prompts（{len(prompts)} 个）："]
    if not prompts:
        offline = [
            str(item.get("name") or "?")
            for item in status.get("servers") or []
            if item.get("status") != "online"
        ]
        if offline:
            lines.append("  （没有可用 prompt；离线 server：" + "、".join(offline) + "）")
        else:
            lines.append("  （当前 server 没有提供 prompt）")
    for item in prompts:
        command = bridge.prompt_command_name(item.get("server"), item.get("name"))
        description = (
            item.get("description") or item.get("title") or "（无描述）"
        )
        arguments = list(item.get("arguments") or [])
        argument_text = "、".join(
            f"{arg.get('name')}{'*' if arg.get('required') else ''}"
            for arg in arguments
        )
        suffix = f"（参数：{argument_text}）" if argument_text else ""
        lines.append(
            f"  /{command}  [{item.get('server')}]  {description}{suffix}"
        )
    if prompts:
        lines.append(
            "用法：/<命令名> [参数=值 ...]（取回的 prompt 会作为本轮用户输入发送给模型）。"
        )
    return CommandOutcome(output="\n".join(lines))


def _mcp_reload_panel(bridge: Any, name: str | None) -> CommandOutcome:
    """``/mcp reload [server]``：重连并展示前后状态。"""
    try:
        results = bridge.reload_mcp(name)
    except Exception as exc:  # noqa: BLE001 - 重连失败转可读提示
        return CommandOutcome(output=f"重连 MCP server 失败：{_error_text(exc)}")
    if not results:
        return CommandOutcome(output="MCP：没有需要重连的 server（全部在线）。")

    lines = ["MCP 重连："]
    for item in results:
        server = str(item.get("name") or "?")
        before = str(item.get("before") or "?")
        after = str(item.get("after") or "?")
        if after == "unknown":
            lines.append(f"  {server}：{item.get('error') or '未找到该 server'}")
            continue
        if after == "online":
            tool_count = _safe_int(item.get("tool_count"))
            lines.append(f"  {server}: {before} → {after}（{tool_count} 工具）")
        else:
            error = str(item.get("error") or "").strip()
            suffix = f"（{error}）" if error else ""
            lines.append(f"  {server}: {before} → {after}{suffix}")
    return CommandOutcome(output="\n".join(lines))


def _mcp_empty_panel(config_path: Any) -> CommandOutcome:
    """没有可用 server 时的面板（区分“未配置”与“配置里没有可用 server”）。"""
    if not config_path.is_file():
        lines = _mcp_config_hint(config_path)
        if not _mcp_sdk_available():
            lines.append("另外：未安装 MCP SDK（pip install mcp），安装后 MCP 功能才可用。")
        return CommandOutcome(output="\n".join(lines))

    lines = [f"MCP 配置文件存在但没有可用的 server：{config_path}"]
    if not _mcp_sdk_available():
        lines.append("未安装 MCP SDK（pip install mcp），MCP 功能当前不可用。")
    lines.append("请检查 servers 数组：每个条目需要 name，且至少有 command 或 url。")
    lines.extend(_mcp_config_hint(config_path)[2:])
    return CommandOutcome(output="\n".join(lines))


def cmd_mcp(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """``/mcp``：MCP 面板（server 状态 / 工具数 / prompts 数）。

    子命令：``/mcp``（概览）、``/mcp tools``（工具清单）、``/mcp prompts``
    （prompt 清单与对应的斜杠命令名）、``/mcp reload [server]``（重连）。
    """
    bridge = _mcp_bridge_module()
    if bridge is None:
        return CommandOutcome(output=MCP_UNAVAILABLE_MESSAGE)

    parts = (args or "").split()
    sub = parts[0].lower() if parts else ""
    if sub and sub not in {"tools", "prompts", "servers", "status", "reload"}:
        return CommandOutcome(output=_MCP_USAGE)

    if sub == "reload":
        if len(parts) > 2:
            return CommandOutcome(output=_MCP_USAGE)
        name = parts[1] if len(parts) > 1 else None
        # 确保配置存在时已完成一次初始化（失败的 server 才会存在于状态表里）。
        try:
            _mcp_status_snapshot(bridge)
        except RuntimeError:
            pass
        outcome = _mcp_reload_panel(bridge, name)
        # 重连后 prompt 命令可能变化，刷新补全表。
        sync_mcp_completion_entries()
        return outcome

    try:
        status = _mcp_status_snapshot(bridge)
    except RuntimeError as exc:
        return CommandOutcome(output=f"读取 MCP 状态失败：{_flatten(_error_text(exc))}")

    if not list(status.get("servers") or []):
        return _mcp_empty_panel(config.mcp_config_file())

    if sub == "tools":
        return _mcp_tools_panel(status)
    if sub == "prompts":
        outcome = _mcp_prompts_panel(bridge, status)
        sync_mcp_completion_entries()
        return outcome
    outcome = _mcp_overview(bridge, status)
    # 面板打开后把 MCP prompt 命令补进补全表（与 /skills、/prompts 同一入口）。
    sync_mcp_completion_entries()
    return outcome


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


def cmd_briefing(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/briefing：生成早报（纯汇总，不调用模型）。

    参数：args 可选，第一个词为日期 ``YYYY-MM-DD``（默认今天），
          例如 ``/briefing 2026-12-14``。
    输出为纯文本，不含任何 ANSI 控制码，非 TTY 也能直接展示。
    """
    from tools.briefing_tools import daily_briefing

    date_text = (args or "").strip().split(None, 1)[0] if (args or "").strip() else ""
    params: dict[str, Any] = {"date": date_text} if date_text else {}
    try:
        result = daily_briefing(params)
    except Exception as exc:  # noqa: BLE001 - 汇总异常转可读提示
        return CommandOutcome(output=f"生成早报失败：{_error_text(exc)}")

    if not result.get("ok"):
        return CommandOutcome(
            output=f"生成早报失败：{result.get('message') or '未知错误'}"
        )
    data = result.get("data") or {}
    text = data.get("text") or result.get("message") or ""
    return CommandOutcome(output=str(text))


# ---------------------------------------------------------------------------
# D6 审批中心：查看 / 批准 / 拒绝 / 清理
#
# 数据来源优先级：本进程内的 daemon ApprovalRegistry → DATA_DIR/approvals.json
# → 空列表。daemon 模块只在函数内延迟导入，避免 registry/commands 循环导入。
# ---------------------------------------------------------------------------
APPROVALS_FILENAME = "approvals.json"
_APPROVALS_USAGE = (
    "用法：/approvals | /approvals allow <id|序号> | "
    "/approvals deny <id|序号> | /approvals clear"
)
_RESOLVED_STATUSES = frozenset(
    {"resolved", "allowed", "denied", "done", "cancelled", "canceled"}
)


def _approvals_path() -> Path:
    """审批记录 JSON 文件路径：``DATA_DIR/approvals.json``。"""
    from agent.memory.paths import data_dir

    return data_dir() / APPROVALS_FILENAME


def _record_id(item: dict[str, Any]) -> str:
    """兼容 daemon registry 与 JSON 文件里的 id 字段。"""
    for key in ("id", "approvalId", "approval_id"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _record_session(item: dict[str, Any]) -> str:
    """审批所属会话；缺失显示 ``-``。"""
    for key in ("sessionId", "session_id", "session"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "-"


def _record_params(item: dict[str, Any]) -> dict[str, Any]:
    """审批参数；兼容 params / arguments 两种字段名。"""
    for key in ("params", "arguments"):
        value = item.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _record_risk(item: dict[str, Any]) -> str:
    """风险等级；优先顶层 risk，其次参数 / denial 里的声明，缺失为 unknown。"""
    denial = item.get("denial")
    denial_risk = denial.get("risk") if isinstance(denial, dict) else None
    for value in (
        item.get("risk"),
        _record_params(item).get("risk"),
        denial_risk,
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "unknown"


def _is_pending_record(item: dict[str, Any]) -> bool:
    """判断一条审批记录是否仍未处理。"""
    status = item.get("status")
    normalized = status.strip().lower() if isinstance(status, str) else ""
    if normalized in _RESOLVED_STATUSES:
        return False
    if normalized == "pending":
        return True
    decision = item.get("decision")
    return not (isinstance(decision, str) and decision.strip())


def _approval_detail(item: dict[str, Any]) -> str:
    """列表里的第二行：命令 / 路径 / 链接 / 其它参数。"""
    params = _record_params(item)
    command = params.get("command") or item.get("command")
    if isinstance(command, str) and command.strip():
        return f"命令：{command.strip()}"
    path = params.get("path") or item.get("path")
    if isinstance(path, str) and path.strip():
        return f"路径：{path.strip()}"
    url = params.get("url") or item.get("url")
    if isinstance(url, str) and url.strip():
        return f"链接：{url.strip()}"
    if params:
        return "参数：" + json.dumps(params, ensure_ascii=False, sort_keys=True)
    return ""


def _format_approvals(items: list[dict[str, Any]]) -> str:
    """把待审批列表格式化成 /approvals 的文本。"""
    if not items:
        return "没有待审批的操作"
    lines = [f"待审批 {len(items)} 项："]
    for index, item in enumerate(items, start=1):
        approval_id = _record_id(item) or "?"
        tool = str(item.get("tool") or item.get("name") or "unknown")
        lines.append(
            f"  [{index}] {approval_id}  {tool}  "
            f"会话 {_record_session(item)}  风险 {_record_risk(item)}"
        )
        detail = _approval_detail(item)
        if detail:
            lines.append(f"      {detail}")
    return "\n".join(lines)


class _JsonApprovalStore:
    """基于 ``DATA_DIR/approvals.json`` 的简易审批存储（daemon 不在线时使用）。

    文件结构：``{"approvals": [{"id", "tool", "session_id", "risk",
    "params", "status", "decision", "created_at"}, ...]}``；也接受顶层直接是
    数组的旧格式。读失败按空列表处理，写失败抛给调用方转可读提示。
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _approvals_path()

    def _load(self) -> list[dict[str, Any]]:
        from agent.memory.paths import read_json

        raw = read_json(self._path, [])
        if isinstance(raw, dict):
            for key in ("approvals", "items", "pending"):
                candidate = raw.get(key)
                if isinstance(candidate, list):
                    return [item for item in candidate if isinstance(item, dict)]
            return []
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    def _save(self, records: list[dict[str, Any]]) -> None:
        from agent.memory.paths import write_json_atomic

        write_json_atomic(self._path, {"approvals": records})

    def list(self) -> list[dict[str, Any]]:
        """返回全部记录（含已解决项），由调用方筛选 pending。"""
        return self._load()

    def resolve(self, approval_id: str, decision: str) -> bool:
        """把指定待审批项标记为 allowed / denied；找不到或已解决返回 False。"""
        records = self._load()
        target: dict[str, Any] | None = None
        for item in records:
            if _record_id(item) == approval_id and _is_pending_record(item):
                target = item
                break
        if target is None:
            return False

        from agent.memory.paths import now_iso

        status = "allowed" if decision == "allow" else "denied"
        target["status"] = status
        target["decision"] = status
        target["resolved_at"] = now_iso()
        self._save(records)
        return True

    def clear_resolved(self) -> int:
        """删除全部已解决记录，返回删除条数。"""
        records = self._load()
        pending = [item for item in records if _is_pending_record(item)]
        removed = len(records) - len(pending)
        if removed:
            self._save(pending)
        return removed


class _RegistryApprovalStore:
    """把 daemon 的 ``ApprovalRegistry`` 包装成与 JSON 存储一致的接口。"""

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._registry.pending()]

    def resolve(self, approval_id: str, decision: str) -> bool:
        item = self._registry.get(approval_id)
        if item is None or getattr(item, "decision", None):
            return False
        from daemon import protocol

        mapped = (
            protocol.APPROVAL_ALLOW_ONCE
            if decision == "allow"
            else protocol.APPROVAL_DENY
        )
        return bool(self._registry.resolve(approval_id, mapped))

    def clear_resolved(self) -> int:
        """已解决项通过 ``wait(0)`` 从注册表移除；仍待审批的保留。"""
        removed = 0
        for item in list(self._registry.pending()):
            if not item.get("decision"):
                continue
            try:
                self._registry.wait(item["id"], 0.1)
            except Exception:  # noqa: BLE001 - 单项清理失败不影响其它项
                continue
            removed += 1
        return removed


def _daemon_approval_registry() -> Any | None:
    """尝试取本进程内 daemon 的 ApprovalRegistry；没有则返回 None。

    延迟导入 daemon，避免 CLI 启动路径上的循环导入与额外开销。
    正式部署里 CLI 与 daemon 是不同进程，此时由 JSON 文件存储兜底。
    """
    try:
        from daemon import server as daemon_server
    except Exception:  # noqa: BLE001 - daemon 不可用时走文件存储
        return None

    candidates: list[Any] = []
    app = getattr(daemon_server, "app", None)
    if app is not None:
        candidates.append(getattr(getattr(app, "state", None), "approvals", None))
    for attr in ("APPROVAL_REGISTRY", "approval_registry", "approvals"):
        candidates.append(getattr(daemon_server, attr, None))
    for candidate in candidates:
        if candidate is not None and callable(getattr(candidate, "pending", None)):
            return candidate
    return None


def _approval_store() -> Any:
    """返回审批存储：优先 daemon registry，其次 JSON 文件实现。

    单独抽成函数便于测试替换（测试直接 patch 本函数即可）。
    """
    registry = _daemon_approval_registry()
    if registry is not None:
        return _RegistryApprovalStore(registry)
    return _JsonApprovalStore()


def _pending_approvals(store: Any) -> list[dict[str, Any]]:
    """从存储里筛出仍待审批的记录。"""
    return [
        item
        for item in store.list()
        if isinstance(item, dict) and _is_pending_record(item)
    ]


def cmd_approvals(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/approvals：查看、批准、拒绝或清理待审批操作（D6 审批中心）。

    子命令：
    - ``/approvals``：列出全部待审批项；
    - ``/approvals allow <id|序号>``：批准指定项；
    - ``/approvals deny <id|序号>``：拒绝指定项；
    - ``/approvals clear``：清空已解决的审批记录。
    """
    parts = (args or "").strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    try:
        store = _approval_store()
    except Exception as exc:  # noqa: BLE001 - 存储不可用转可读提示
        return CommandOutcome(output=f"读取审批失败：{_error_text(exc)}")

    try:
        if not sub:
            return CommandOutcome(output=_format_approvals(_pending_approvals(store)))
        if sub in {"allow", "deny"}:
            if not rest:
                return CommandOutcome(output=_APPROVALS_USAGE)
            return _approvals_resolve(store, rest, allow=sub == "allow")
        if sub == "clear":
            removed = store.clear_resolved()
            return CommandOutcome(output=f"已清理 {removed} 条")
    except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
        return CommandOutcome(output=f"审批操作失败：{_error_text(exc)}")

    return CommandOutcome(output=_APPROVALS_USAGE)


def _approvals_resolve(
    store: Any, target: str, *, allow: bool
) -> CommandOutcome:
    """按 id 或列表序号处理一条审批，返回可读结果。"""
    approval_id = target
    if target.isdigit():
        items = _pending_approvals(store)
        index = int(target) - 1
        approval_id = (
            _record_id(items[index]) if 0 <= index < len(items) else ""
        )
    if not approval_id:
        return CommandOutcome(output="没有这个审批项")

    if not store.resolve(approval_id, "allow" if allow else "deny"):
        return CommandOutcome(output="没有这个审批项")
    verb = "已批准" if allow else "已拒绝"
    return CommandOutcome(output=f"{verb} {approval_id}")


def cmd_memory(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/memory：记忆概览，或 add/list/forget 管理事实记忆（P0 #6）。

    子命令：
    - ``/memory``：偏好 + 各类记忆条目计数（旧行为）；
    - ``/memory add <内容>``：新增一条事实；
    - ``/memory list``：列出全部事实（id + 时间 + 正文）；
    - ``/memory forget <id>``：按 id 删除一条事实；
    - ``/memory export [文件路径]``：把全部事实导出为 Markdown 文件。
    """
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "add":
        return _memory_add(rest)
    if sub == "list":
        return _memory_list()
    if sub == "forget":
        return _memory_forget(rest)
    if sub == "export":
        return _memory_export(rest)
    if sub:
        return CommandOutcome(output=_MEMORY_USAGE)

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
    try:
        facts_count = len(memory.list_facts())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        facts_count = -1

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
        f"  事实：{_count(facts_count)} 条",
        "用 /memory list 查看事实，/memory add <内容> 新增，/memory forget <id> 删除，"
        "/memory export [文件] 导出 Markdown。",
    ]
    return CommandOutcome(output="\n".join(lines))


def rule_proposal_hint_lines() -> list[str]:
    """会话末尾的待确认规则提示行（无待确认项时返回空列表）。"""
    try:
        from agent import project_rules

        proposals = project_rules.list_rule_proposals()
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        return []
    if not proposals:
        return []
    lines = ["要不要把这条记成规则？"]
    for item in proposals:
        rule_id = str(item.get("id") or "")
        scope = "用户规则" if item.get("scope") == "user" else "项目规则"
        lines.append(
            f"- {rule_id} [{scope}] {item.get('rule') or ''}"
            f"（保存：/rule save {rule_id}）"
        )
    return lines


def cmd_rule(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/rule：查看、保存或忽略待确认规则（阶段 E · F5）。"""
    from agent import project_rules

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not sub:
        try:
            proposals = project_rules.list_rule_proposals()
        except Exception as exc:  # noqa: BLE001 - 读取异常转可读提示
            return CommandOutcome(output=f"读取待确认规则失败：{_error_text(exc)}")
        if not proposals:
            return CommandOutcome(output="当前没有待确认的规则。")
        lines = ["待确认规则（保存后才会生效）："]
        for item in proposals:
            rule_id = str(item.get("id") or "")
            scope = "用户规则" if item.get("scope") == "user" else "项目规则"
            lines.append(
                f"- {rule_id} [{scope}] {item.get('rule') or ''}"
                f"（保存：/rule save {rule_id}）"
            )
        return CommandOutcome(output="\n".join(lines))
    if sub == "save":
        if not rest:
            return CommandOutcome(output="用法：/rule save <id>（id 见 /rule）。")
        saved = project_rules.save_rule_proposal(rest)
        if not saved:
            return CommandOutcome(
                output=f"未找到待确认规则 {rest}（用 /rule 查看现有 id）。"
            )
        scope = "用户规则" if saved.get("scope") == "user" else "项目规则"
        return CommandOutcome(
            output=(
                f"已保存到{scope}：{saved.get('rule') or ''}\n"
                f"文件：{saved.get('path') or ''}"
            )
        )
    if sub in ("dismiss", "ignore", "drop"):
        if not rest:
            return CommandOutcome(output="用法：/rule dismiss <id>（id 见 /rule）。")
        if not project_rules.dismiss_rule_proposal(rest):
            return CommandOutcome(
                output=f"未找到待确认规则 {rest}（用 /rule 查看现有 id）。"
            )
        return CommandOutcome(output=f"已忽略规则 {rest}。")
    return CommandOutcome(
        output="用法：/rule | /rule save <id> | /rule dismiss <id>"
    )


def _memory_add(text: str) -> CommandOutcome:
    """/memory add <内容>：新增一条事实记忆。"""
    from agent import memory

    if not text.strip():
        return CommandOutcome(output="用法：/memory add <内容>（内容不能为空）。")
    try:
        entry = memory.add_fact(text)
    except ValueError as exc:
        return CommandOutcome(output=f"新增事实失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"新增事实失败：{_error_text(exc)}")
    return CommandOutcome(
        output=(
            f"已记住（{entry.get('id')}）：{entry.get('text')}\n"
            f"时间：{_fmt_time(entry.get('created_at'))}"
        )
    )


def _memory_list() -> CommandOutcome:
    """/memory list：列出全部事实条目。"""
    from agent import memory

    try:
        facts = memory.list_facts()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取事实失败：{_error_text(exc)}")
    if not facts:
        return CommandOutcome(
            output="当前没有事实记忆条目。用 /memory add <内容> 新增。"
        )
    lines = [f"事实记忆（{len(facts)} 条）："]
    for item in facts:
        lines.append(
            f"  {item.get('id')}  [{_fmt_time(item.get('created_at'))}]  {item.get('text')}"
        )
    return CommandOutcome(output="\n".join(lines))


def _memory_forget(fact_id: str) -> CommandOutcome:
    """/memory forget <id>：按 id 删除一条事实。"""
    from agent import memory

    target = (fact_id or "").strip()
    if not target:
        return CommandOutcome(output="用法：/memory forget <id>（id 见 /memory list）。")
    try:
        removed = memory.forget_fact(target)
    except Exception as exc:  # noqa: BLE001 - 删除失败转可读提示
        return CommandOutcome(output=f"删除事实失败：{_error_text(exc)}")
    if not removed:
        return CommandOutcome(
            output=f"未找到事实 {target}（用 /memory list 查看现有 id）。"
        )
    return CommandOutcome(output=f"已忘记：{target}")


def _facts_markdown(facts: list[dict[str, Any]], *, exported_at: str) -> str:
    """把事实列表渲染为 Markdown 文本（/memory export 用）。"""
    lines = [
        "# 记忆事实导出",
        "",
        f"- 导出时间：{exported_at}",
        f"- 事实条数：{len(facts)}",
        "",
        "## 事实列表",
        "",
    ]
    if not facts:
        lines.append("（暂无事实记忆）")
        return "\n".join(lines) + "\n"
    for item in facts:
        fact_id = str(item.get("id") or "")
        text = " ".join(str(item.get("text") or "").splitlines()).strip()
        created = _fmt_time(item.get("created_at"))
        source = str(item.get("source") or "user")
        inferred = "是" if item.get("inferred") else "否"
        lines.append(
            f"- **{fact_id}**（{created}，来源：{source}，推断：{inferred}）：{text}"
        )
    return "\n".join(lines) + "\n"


def _memory_export(target: str) -> CommandOutcome:
    """/memory export [文件路径]：把全部事实导出为 Markdown 文件。"""
    from datetime import datetime

    from agent import memory

    try:
        facts = memory.list_facts()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取事实失败：{_error_text(exc)}")

    raw = (target or "").strip().strip('"').strip("'")
    if raw:
        path = Path(raw).expanduser()
    else:
        path = Path(memory.data_dir()) / "memory-export.md"
    if path.exists() and path.is_dir():
        path = path / "memory-export.md"

    exported_at = datetime.now().isoformat(timespec="seconds")
    content = _facts_markdown(facts, exported_at=exported_at)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return CommandOutcome(output=f"导出事实失败：{_error_text(exc)}")
    return CommandOutcome(
        output=f"已导出 {len(facts)} 条事实到：{path}"
    )


def cmd_chat(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/chat save <标签> | /chat list：会话快照（P0 #7）。"""
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "save":
        return _chat_save(rest, ctx)
    if sub == "list":
        return _chat_list()
    return CommandOutcome(output=_CHAT_USAGE)


def _chat_save(tag: str, ctx: CommandContext | None = None) -> CommandOutcome:
    """/chat save <标签>：保存当前历史 + 待办 + 模型到快照。"""
    from agent import memory

    if not tag:
        return CommandOutcome(output="用法：/chat save <标签>（标签见下）\n" "/chat save work-20261201")
    save_kwargs: dict[str, Any] = {}
    session = getattr(ctx, "session", None) if ctx is not None else None
    history_getter = getattr(session, "history_entries", None)
    if callable(history_getter):
        try:
            save_kwargs["history"] = [
                dict(item)
                for item in history_getter()
                if isinstance(item, dict)
            ]
        except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
            return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")
    model_getter = getattr(session, "current_model", None)
    if callable(model_getter):
        try:
            save_kwargs["model"] = str(model_getter() or "").strip()
        except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
            return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")
    try:
        summary = memory.save_session(tag, **save_kwargs)
    except ValueError as exc:  # 非法标签：直接拒绝，不写文件
        return CommandOutcome(output=f"拒绝保存：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")

    model = summary.get("model") or "(未设置)"
    return CommandOutcome(
        output=(
            f"已保存会话快照「{summary.get('tag')}」（{_fmt_time(summary.get('saved_at'))}）：\n"
            f"  历史：{summary.get('history_count')} 条 · "
            f"待办：{summary.get('todos_count')} 条 · 模型：{model}\n"
            f"  文件：{summary.get('path')}"
        )
    )


def _chat_list() -> CommandOutcome:
    """/chat list：列出全部会话快照。"""
    from agent import memory

    try:
        items = memory.list_sessions()
        directory = memory.sessions_dir()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取会话快照失败：{_error_text(exc)}")
    if not items:
        return CommandOutcome(
            output=f"还没有会话快照（目录：{directory}）。用 /chat save <标签> 保存当前会话。"
        )

    lines = [f"会话快照（{len(items)} 个，目录：{directory}）："]
    for item in items:
        broken = "  [文件损坏]" if not item.get("valid", True) else ""
        model = item.get("model") or "(未设置)"
        lines.append(
            f"  {item.get('tag'):<20} {_fmt_time(item.get('saved_at'))}  "
            f"历史 {item.get('history_count')} 条 · 待办 {item.get('todos_count')} 条 · "
            f"模型 {model}{broken}"
        )
    return CommandOutcome(output="\n".join(lines))


def cmd_resume(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/resume <标签>：把快照的历史/待办写回数据目录，并把模型写回当前会话。"""
    from agent import memory

    tag = (args or "").strip()
    if not tag:
        return CommandOutcome(output=f"{_RESUME_USAGE}\n{_available_tags()}")

    restore_kwargs: dict[str, Any] = {}
    session = getattr(ctx, "session", None)
    history_target = getattr(session, "history_path", None)
    model_setter = getattr(session, "set_model", None)
    if history_target is not None and callable(model_setter):
        restore_kwargs["history_target"] = Path(history_target)
        restore_kwargs["apply_model"] = model_setter
    try:
        summary = memory.restore_session(tag, **restore_kwargs)
    except ValueError as exc:  # 非法标签或快照损坏
        return CommandOutcome(output=f"拒绝恢复：{exc}")
    except FileNotFoundError as exc:
        return CommandOutcome(output=f"恢复失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 恢复失败转可读提示
        return CommandOutcome(output=f"恢复会话快照失败：{_error_text(exc)}")

    _sync_session_after_resume(ctx)

    model = summary.get("model") or ""
    if not model:
        model_text = "快照未记录模型，当前会话模型保持不变"
    elif summary.get("model_applied"):
        model_text = f"{model}（已写入当前会话，未改动配置文件）"
    else:
        model_text = f"{model}（写回当前会话失败，沿用原模型）"

    lines = [
        f"已恢复会话快照「{summary.get('tag')}」（保存于 {_fmt_time(summary.get('saved_at'))}）：",
        f"  历史：{summary.get('history_count')} 条 · 待办：{summary.get('todos_count')} 条",
        f"  模型：{model_text}",
    ]
    backups = summary.get("backups") or []
    if backups:
        lines.append("  覆盖前备份：" + "、".join(str(item) for item in backups))
    else:
        lines.append("  覆盖前备份：无（原数据文件不存在）")
    lines.append("  后续对话将按恢复后的历史与待办进行。")
    return CommandOutcome(output="\n".join(lines))


def _available_tags() -> str:
    """列出可用快照标签（/resume 无参时提示用）。"""
    from agent import memory

    try:
        items = memory.list_sessions()
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        return ""
    if not items:
        return "当前没有可用快照（先用 /chat save <标签> 保存）。"
    tags = ", ".join(str(item.get("tag")) for item in items[:20])
    return f"可用快照：{tags}"


def _sync_session_after_resume(ctx: CommandContext) -> None:
    """恢复后清空会话内存消息，让后续轮次直接读恢复后的 history.json。

    ``cli.app`` 的 ``Session`` 在 ``/clear`` 后会用内存消息覆盖文件历史；
    恢复快照时要反过来，把覆盖标记和内存消息一并清掉。
    """
    session = getattr(ctx, "session", None)
    if session is None:
        return
    restored_hook = getattr(session, "on_history_restored", None)
    if callable(restored_hook):
        try:
            restored_hook()
        except Exception as exc:  # noqa: BLE001 - 会话同步失败不影响已恢复的数据
            logger.warning("恢复后同步会话上下文失败：%s", exc)
        return
    try:
        if hasattr(session, "clear"):
            session.clear()
        if hasattr(session, "cleared"):
            session.cleared = False
        if hasattr(session, "messages"):
            session.messages = []
    except Exception as exc:  # noqa: BLE001 - 会话同步失败不影响已恢复的数据
        from agent.logging_setup import get_logger

        get_logger("cli").warning("恢复后同步会话上下文失败：%s", exc)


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
    if getattr(ctx, "surface", "cli") == "desktop":
        output = "已清空当前会话上下文。"
    else:
        output = "已清空当前会话上下文（data/history.json 保留，未删除）。"
    return CommandOutcome(output=output, session_cleared=True)


def _undo_session_id(ctx: CommandContext) -> str | None:
    """从命令上下文取当前会话 id（CLI 与桌面端适配器属性名不同）。"""
    session = getattr(ctx, "session", None)
    for attr in ("session_id", "id"):
        value = getattr(session, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def cmd_undo(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """F13 ``/undo``：列出最近一轮文件改动清单，``/undo confirm`` 确认恢复。"""
    try:
        from agent import file_history
    except Exception as exc:  # noqa: BLE001 - 模块异常降级为可读提示
        return CommandOutcome(output=f"文件历史模块不可用：{_error_text(exc)}")
    tokens = str(args or "").strip().lower().split()
    confirmed = any(
        token
        in {"confirm", "--confirm", "yes", "--yes", "-y", "y", "确认", "确定", "true"}
        for token in tokens
    )
    session_id = _undo_session_id(ctx)
    if not confirmed:
        manifest = file_history.latest_turn(session_id=session_id)
        if manifest is None:
            return CommandOutcome(output="没有可撤销的文件改动。")
        plan = file_history.plan_undo(manifest)
        file_history.remember_pending(session_id, str(manifest.get("turn_id")))
        text = file_history.format_plan(manifest, plan)
        text += "\n确认后输入 /undo confirm 执行恢复（确认前不会修改任何文件）。"
        return CommandOutcome(output=text)

    pending_turn = file_history.pop_pending(session_id)
    manifest = (
        file_history.load_manifest(pending_turn) if pending_turn else None
    )
    if manifest is not None and session_id:
        manifest_session = str(manifest.get("session_id") or "")
        if manifest_session and manifest_session != session_id:
            manifest = None
    if manifest is None:
        manifest = file_history.latest_turn(session_id=session_id)
    if manifest is None:
        return CommandOutcome(output="没有可撤销的文件改动。")

    plan = file_history.plan_undo(manifest)
    listing = file_history.format_plan(manifest, plan)
    result = file_history.apply_undo(manifest, plan)
    output = f"{listing}\n{file_history.format_result(result)}"

    # F11：恢复本身也写操作记录（失败不影响命令输出）。
    session_for_record = session_id or manifest.get("session_id")
    try:
        from daemon import actions as actions_store

        status = "ok" if result.get("ok") else "error"
        paths = [str(item.get("relativePath") or "") for item in plan]
        target_text = ", ".join(path for path in paths if path)
        actions_store.record_action(
            "undo",
            {
                "turn_id": manifest.get("turn_id"),
                "session_id": session_for_record,
            },
            {"ok": status == "ok", "data": result},
            ["write_workspace", "delete"],
            summary=(
                f"撤销回合 {manifest.get('turn_id')} 的文件改动："
                f"还原 {len(result.get('restored') or [])} 个，"
                f"删除 {len(result.get('deleted') or [])} 个，"
                f"跳过 {len(result.get('skipped') or [])} 个"
            ),
            target=(
                target_text or str(manifest.get("turn_id") or "")
            )[:200],
            session_id=session_for_record,
            turn_id=str(manifest.get("turn_id") or ""),
            approved_by="user",
            result_status=status,
        )
    except Exception as exc:  # noqa: BLE001 - 记录失败不影响恢复结果
        logger.warning("写入 /undo 操作记录失败：%s", exc)
    return CommandOutcome(output=output)


def cmd_exit(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/exit：退出 CLI。"""
    return CommandOutcome(output="再见。", exit_requested=True)


# ---------------------------------------------------------------------------
# W4 阶段 V：后台任务 /tasks 与多会话 /session
# ---------------------------------------------------------------------------
def _tasks_module() -> Any:
    """延迟导入后台任务模块（模块缺失时返回 ``None``，由调用方降级）。"""
    try:
        from agent import tasks as tasks_module

        return tasks_module
    except Exception as exc:  # noqa: BLE001 - 任务模块不可用时降级为可读提示
        logger.warning("后台任务模块不可用：%s", exc)
        return None


def _fmt_seconds(value: object) -> str:
    """耗时（秒）→ ``x.xs``；缺失返回 ``-``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    return f"{float(value):.1f}s"


def cmd_tasks(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/tasks [show <id>]：列出后台任务或输出某个任务的尾部。"""
    tasks_module = _tasks_module()
    if tasks_module is None:
        return CommandOutcome(output="后台任务模块暂不可用。")
    manager = tasks_module.get_manager()
    parts = str(args or "").split()
    if not parts:
        items = manager.tasks()
        if not items:
            return CommandOutcome(
                output=(
                    "当前没有后台任务。\n"
                    "让模型调用 run_in_background 工具（需 PERMISSION_MODE=auto）即可提交。"
                )
            )
        lines = [
            f"后台任务（{len(items)} 个；并发上限 {manager.max_tasks}，"
            f"单任务超时 {manager.timeout_s:.0f} 秒）："
        ]
        for task in items:
            lines.append(
                f"  {task.id:<8} {task.status_label:<4} {_fmt_seconds(task.duration_s):>7}  "
                f"{tasks_module.summarize_command(task.command)}"
            )
        lines.append("用 /tasks show <id> 查看输出尾部。")
        return CommandOutcome(output="\n".join(lines))

    sub = parts[0].lower()
    if sub not in {"show", "log", "logs"}:
        return CommandOutcome(output=_TASKS_USAGE)
    if len(parts) < 2:
        ids = ", ".join(task.id for task in manager.tasks()) or "（无）"
        return CommandOutcome(output=f"{_TASKS_USAGE}\n可用任务：{ids}")
    task = manager.get(parts[1])
    if task is None:
        ids = ", ".join(item.id for item in manager.tasks()) or "（无）"
        return CommandOutcome(
            output=f"没有找到后台任务 {parts[1]}。当前任务：{ids}"
        )

    lines = [
        f"后台任务 {task.id} · {task.status_label} · 耗时 {_fmt_seconds(task.duration_s)}",
        f"  命令：{task.command}",
    ]
    if task.exit_code is not None:
        lines.append(f"  退出码：{task.exit_code}")
    if task.error:
        lines.append(f"  失败原因：{task.error}")
    output = task.output.strip()
    if output:
        lines.append("  输出尾部：")
        lines.extend(f"    {row}" for row in output.splitlines())
    elif task.status in {tasks_module.STATUS_QUEUED, tasks_module.STATUS_RUNNING}:
        lines.append("  输出尾部：（任务还在运行，尚无输出）")
    else:
        lines.append("  输出尾部：（无输出）")
    return CommandOutcome(output="\n".join(lines))


def _session_manager(ctx: CommandContext) -> Any:
    """取会话管理器（上下文优先，其次进程内单例）。"""
    manager = getattr(ctx, "session_manager", None)
    if manager is not None:
        return manager
    from . import sessions as sessions_module

    return sessions_module.get_manager()


def _session_switch_notice(manager: Any, chat: Any) -> str:
    """切换后的一行提示（会话名、历史条数、历史文件）。"""
    count = manager.history_count(chat)
    model = chat.active_model or "默认模型"
    return (
        f"已切换到会话 {chat.id}（{chat.label}）：历史 {count} 条，模型 {model}。\n"
        f"  历史文件：{chat.history_file}\n"
        "  待办、事实记忆与偏好仍为全局共享（不按会话隔离）。"
    )


def cmd_session(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/session [new|list|switch]：多会话查看、新建与切换。"""
    manager = _session_manager(ctx)
    parts = str(args or "").strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if not sub:
        chat = manager.current()
        return CommandOutcome(
            output=(
                f"当前会话：{chat.id}（{chat.label}）· 历史 {manager.history_count(chat)} 条\n"
                f"{_SESSION_USAGE}"
            )
        )

    if sub in {"list", "ls"}:
        from . import sessions as sessions_module

        current = manager.current()
        items = manager.sessions()
        lines = [f"会话（{len(items)} 个，* 为当前）："]
        for chat in items:
            lines.append(
                sessions_module.format_session_line(
                    chat,
                    current=chat.id == current.id,
                    history_count=manager.history_count(chat),
                )
            )
        lines.append("切换：/session switch <id|名称>；新建：/session new [名称]")
        return CommandOutcome(output="\n".join(lines))

    if sub == "new":
        chat = manager.create(rest or None)
        chat = manager.activate(chat)
        _apply_session_to_context(ctx, manager, chat)
        return CommandOutcome(
            output=f"已新建并切换到会话 {chat.id}（{chat.label}）。\n"
            "  新会话有独立的对话历史与会话模型；待办、事实记忆与偏好共享。"
        )

    if sub in {"switch", "use", "select"}:
        if not rest:
            return CommandOutcome(output=_SESSION_USAGE)
        try:
            chat = manager.switch(rest)
        except ValueError as exc:
            return CommandOutcome(output=str(exc))
        except Exception as exc:  # noqa: BLE001 - 切换失败转可读提示
            return CommandOutcome(output=f"切换会话失败：{_error_text(exc)}")
        _apply_session_to_context(ctx, manager, chat)
        return CommandOutcome(output=_session_switch_notice(manager, chat))

    return CommandOutcome(output=_SESSION_USAGE)


def _apply_session_to_context(ctx: CommandContext, manager: Any, chat: Any) -> None:
    """把切换结果应用到会话对象与界面（Transcript 交换由回调完成）。"""
    session = getattr(ctx, "session", None)
    apply = getattr(session, "apply_chat_session", None)
    if callable(apply):
        try:
            apply(chat)
        except Exception as exc:  # noqa: BLE001 - 会话对象不同步不影响切换
            logger.warning("应用会话到会话对象失败：%s", exc)
    hook = getattr(ctx, "on_session_switch", None)
    if callable(hook):
        try:
            hook(chat)
        except Exception as exc:  # noqa: BLE001 - 界面回调失败不影响切换
            logger.warning("会话切换回调失败：%s", exc)


# 命令名 → 处理函数（从 commands_core 单一来源生成）
_HANDLERS = {
    command.name: globals()[command.handler_name] for command in COMMANDS
}
_COMMANDS_BY_NAME = {command.name: command for command in COMMANDS}


# ---------------------------------------------------------------------------
# 技能 / 提示词模板命令
# ---------------------------------------------------------------------------
def _dispatch_skill(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """``/skill:<名称>``：把该技能正文安排到下一轮系统提示（一次性）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    skill_name = name[len(SKILL_COMMAND_PREFIX) :].strip()
    if not skill_name:
        return CommandOutcome(output="用法：/skill:<名称>（名称见 /skills）")
    try:
        skill = skills.find_skill(skill_name)
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"读取技能失败：{_error_text(exc)}")
    if skill is None:
        return CommandOutcome(
            output=f"未找到技能 {skill_name}。用 /skills 查看已有技能。"
        )
    try:
        skills.stage_skill(skill)
    except Exception as exc:  # noqa: BLE001 - 注入异常转可读提示
        return CommandOutcome(output=f"加载技能失败：{_error_text(exc)}")
    sync_completion_entries()
    logger.info("已安排技能注入：%s（%s）", skill.name, skill.path)
    lines = [
        f"已加载技能 {skill.name}（{skill.source_label}：{skill.path}）。",
        "该技能正文会附在本轮系统提示末尾，本轮结束后自动清空。",
    ]
    if skill.description:
        lines.insert(1, f"描述：{skill.description}")
    if getattr(skill, "origin_label", ""):
        lines.insert(1, f"来源：{skill.origin_label}")
    return CommandOutcome(output="\n".join(lines))


def _dispatch_prompt(template: Any, args: str, ctx: CommandContext) -> CommandOutcome:
    """模板命令（``/<文件名>``）：渲染模板并作为本轮用户输入送内核。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        text = skills.render_prompt(template, args)
    except Exception as exc:  # noqa: BLE001 - 渲染异常转可读提示
        return CommandOutcome(output=f"渲染模板 {template.name} 失败：{_error_text(exc)}")
    if not text.strip():
        return CommandOutcome(
            output=f"模板 {template.name} 渲染后为空，未发送。用法：/{template.name} <参数>"
        )

    sync_completion_entries()
    reply, ok = _run_kernel_turn(ctx, text)
    if not ok:
        return CommandOutcome(output=reply)
    return CommandOutcome(output=reply)


def _mcp_server_prompt_missing(
    bridge: Any, prompts: list[dict], server: dict, prompt_guess: str
) -> CommandOutcome:
    """server 已知，但对应 prompt 命令不可用时的可读提示。"""
    server_label = str(server.get("name") or "")
    state = str(server.get("status") or "offline")
    if state != "online":
        error = str(server.get("error") or "未连接")
        return CommandOutcome(
            output=(
                f"MCP server「{server_label}」当前离线（{error}），其 prompt 暂不可用。"
            )
        )
    available = [
        bridge.prompt_command_name(item.get("server"), item.get("name"))
        for item in prompts
        if str(item.get("server") or "").lower() == server_label.lower()
    ]
    lines = [f"MCP server「{server_label}」上没有名为「{prompt_guess}」的 prompt。"]
    if available:
        lines.append(
            "该 server 可用的 prompt 命令：" + "、".join(f"/{item}" for item in available)
        )
    else:
        lines.append("该 server 当前没有可用 prompt（用 /mcp prompts 查看）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_prompt_not_found(bridge: Any, prompts: list[dict], name: str) -> CommandOutcome:
    """MCP prompt 命令不存在时的可读提示（区分 server 不存在 / prompt 不存在）。"""
    servers: list[dict] = []
    try:
        servers = list((bridge.get_mcp_status() or {}).get("servers") or [])
    except Exception:  # noqa: BLE001 - 读不到状态时不阻塞提示
        servers = []

    parts = str(name or "").split("__")
    server_guess = parts[1] if len(parts) >= 3 else ""
    prompt_guess = parts[2] if len(parts) >= 3 else ""
    matched_server = next(
        (
            item
            for item in servers
            if server_guess
            and str(item.get("name") or "").lower() == server_guess.lower()
        ),
        None,
    )
    if matched_server is not None:
        return _mcp_server_prompt_missing(
            bridge, prompts, matched_server, prompt_guess
        )

    lines = [f"未找到 MCP prompt 命令 /{name}。"]
    names = [str(item.get("name") or "") for item in servers if item.get("name")]
    if names:
        lines.append("已连接的 server：" + "、".join(names))
    lines.append(
        "用 /mcp prompts 查看可用的 prompt 命令"
        "（MCP 工具由模型自动调用，不需要斜杠命令）。"
    )
    return CommandOutcome(output="\n".join(lines))


def _parse_mcp_prompt_arguments(
    spec: dict, args: str
) -> tuple[dict[str, str], list[str]]:
    """把命令参数解析成 MCP prompt 参数表。

    规则：支持 ``key=value`` 形式（多个用空格分隔）；若 prompt 只声明了一个
    参数（尤其是唯一的必填参数）且参数里没有 ``=``，则整段参数文本作为
    该参数的值。

    参数：spec 为 prompt 条目字典；args 为命令参数文本。
    返回：``(参数表, 错误提示列表)``；错误提示非空时参数表无效。
    """
    text = str(args or "").strip()
    if not text:
        return {}, []

    if "=" in text:
        values: dict[str, str] = {}
        for chunk in text.split():
            if "=" not in chunk:
                return {}, [f"参数格式应为 key=value，收到「{chunk}」。"]
            key, _, value = chunk.partition("=")
            key = key.strip()
            if not key:
                return {}, [f"参数名不能为空：「{chunk}」。"]
            values[key] = value
        return values, []

    arguments = list(spec.get("arguments") or [])
    required = [item for item in arguments if item.get("required")]
    if len(arguments) == 1 and arguments:
        return {str(arguments[0].get("name") or ""): text}, []
    if len(required) == 1:
        return {str(required[0].get("name") or ""): text}, []
    return {}, ["参数格式应为 key=value（多个参数用空格分隔）。"]


def _mcp_prompt_arguments(
    spec: dict, args: str, canonical: str
) -> tuple[dict[str, str] | None, str]:
    """校验并解析 MCP prompt 的参数。

    参数：spec 为 prompt 条目字典；args 为命令参数文本；canonical 为规范命令名。
    返回：``(参数表, 错误提示)``；参数表为 ``None`` 时错误提示非空。
    """
    values, errors = _parse_mcp_prompt_arguments(spec, args)
    if errors:
        return None, f"{errors[0]}\n用法：/{canonical} 参数=值"
    missing = [
        str(item.get("name") or "")
        for item in spec.get("arguments") or []
        if item.get("required") and str(item.get("name") or "") not in values
    ]
    if missing:
        usage = " ".join(f"{key}=值" for key in missing)
        return None, f"缺少必填参数：{'、'.join(missing)}。\n用法：/{canonical} {usage}"
    return values, ""


def _dispatch_mcp_command(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """``/mcp__<server>__<prompt>``：取回 MCP prompt 并作为本轮用户输入送内核。

    复用模板命令的执行路径（渲染 → 送内核 → 返回回复），只是正文来自 MCP
    server 的 ``get_prompt``。
    """
    bridge = _mcp_bridge_module()
    if bridge is None:
        return CommandOutcome(output=MCP_UNAVAILABLE_MESSAGE)
    try:
        prompts = bridge.list_prompts()
    except Exception as exc:  # noqa: BLE001 - 枚举失败转可读提示
        return CommandOutcome(output=f"读取 MCP prompts 失败：{_error_text(exc)}")

    wanted = str(name or "").strip().lower()
    matched: dict | None = None
    canonical = ""
    for item in prompts:
        command = str(bridge.prompt_command_name(item.get("server"), item.get("name")))
        if command.lower() == wanted:
            matched = item
            canonical = command
            break
    if matched is None:
        return _mcp_prompt_not_found(bridge, prompts, name)

    values, error = _mcp_prompt_arguments(matched, args, canonical)
    if values is None:
        return CommandOutcome(output=error)

    try:
        text = bridge.get_prompt(
            matched.get("server"), matched.get("name"), values
        )
    except Exception as exc:  # noqa: BLE001 - 调用失败转可读提示
        return CommandOutcome(output=f"MCP prompt 调用失败：{_error_text(exc)}")

    error_prefix = str(getattr(bridge, "PROMPT_ERROR_PREFIX", "MCP prompt 调用失败"))
    if str(text or "").startswith(error_prefix):
        return CommandOutcome(output=str(text))
    if not str(text or "").strip():
        return CommandOutcome(
            output=f"MCP prompt /{canonical} 返回空内容，未发送给模型。"
        )

    sync_completion_entries()
    reply, _ok = _run_kernel_turn(ctx, str(text))
    if canonical != name:
        reply = (
            f"提示：命令名大小写与规范写法不同，规范写法为 /{canonical}。\n{reply}"
        )
    return CommandOutcome(output=reply)


def _run_kernel_turn(ctx: CommandContext, text: str) -> tuple[str, bool]:
    """把文本作为本轮用户输入送内核，返回 ``(可展示文本, 是否成功)``。

    优先复用 CLI 的轮次处理（带工具过程展示与轮次记录）；不可用时直接调内核。
    """
    from . import app as app_module

    session = getattr(ctx, "session", None)
    style = getattr(ctx, "style", None)
    run_round = getattr(app_module, "_run_round", None)
    if callable(run_round) and session is not None:
        try:
            return str(run_round(text, session, style)), True
        except Exception as exc:  # noqa: BLE001 - 单轮失败转可读提示
            logger.error("执行提示词模板失败：%s", exc, exc_info=True)
            return f"模板执行失败：{_error_text(exc)}", False

    try:
        from agent.graph import run_agent as kernel_run_agent
    except Exception as exc:  # noqa: BLE001 - 内核不可用转可读提示
        return f"内核加载失败：{_error_text(exc)}", False
    try:
        return str(kernel_run_agent(text) or ""), True
    except Exception as exc:  # noqa: BLE001 - 内核异常转可读提示
        logger.error("执行提示词模板失败：%s", exc, exc_info=True)
        return f"模板执行失败：{_error_text(exc)}", False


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
