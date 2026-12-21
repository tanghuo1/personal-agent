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
DESKTOP_SECRET_SET_MESSAGE = (
    "请在 设置 → 添加邮箱 中填写授权码，其他密钥请在 CLI 用 /secret set"
)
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
    # B1：/session new|switch 的目标会话 id（桌面端据此切换界面）。
    session_id: str | None = None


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
    # C3：桌面端命令可传入 daemon 的数据目录（/doctor 等只读命令使用）。
    data_dir: str | None = None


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
        from ..completion import register_commands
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
        from ..completion import register_commands
    except Exception as exc:  # noqa: BLE001 - 补全模块/依赖缺失：降级
        logger.debug("补全模块不可用，跳过 MCP 命令注入：%s", exc)
        return []
    try:
        added = register_commands(entries)
    except Exception as exc:  # noqa: BLE001 - 注册异常不影响命令执行
        logger.warning("注入 MCP 命令到补全表失败：%s", exc)
        return []
    return [entry.name for entry in added]


def _mcp_bridge_module() -> Any:
    """返回 MCP 桥接模块；不可用时返回 ``None``（命令降级为可读提示）。"""
    try:
        from agent import mcp_bridge
    except Exception as exc:  # noqa: BLE001 - MCP 模块异常不影响其它命令
        logger.debug("MCP 桥接模块不可用：%s", exc)
        return None
    return mcp_bridge


def _run_kernel_turn(ctx: CommandContext, text: str) -> tuple[str, bool]:
    """把文本作为本轮用户输入送内核，返回 ``(可展示文本, 是否成功)``。

    优先复用 CLI 的轮次处理（带工具过程展示与轮次记录）；不可用时直接调内核。
    """
    from .. import app as app_module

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
