"""CLI 会话状态：Session、模型/用量/费用估算、上下文与 Header 数据（从 app 拆出）。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from agent import config
from agent.logging_setup import get_logger

from . import commands as command_module
from . import render as render_module
from . import sessions as sessions_module
from ._module_ref import delegated
from .app_console import _call_render
from .app_meta import _workspace_root
from .render import ASSISTANT_NAME, SPLASH_TAGLINE, Style, render_hero

logger = get_logger("cli")
read_version = delegated("cli.app", "read_version")


class Session:
    """当前 CLI 进程内的会话上下文。

    只保存在内存里：``/clear`` 清空这里的对话消息，
    ``data/history.json`` 不会被删除或改写。

    W4 阶段 V（多会话）：``session_id`` / ``session_name`` 标识当前会话；
    数据目录、历史文件与会话模型由 :mod:`cli.sessions` 管理，本类只持标识。
    """

    def __init__(
        self,
        history_limit: int,
        *,
        session_id: str = sessions_module.DEFAULT_SESSION_ID,
        session_name: str = sessions_module.DEFAULT_SESSION_NAME,
    ) -> None:
        self.history_limit = max(1, int(history_limit))
        self.messages: list[dict[str, Any]] = []
        self.cleared = False
        # 已完成的对话轮数（F3 面板展示用；不持久化）。
        self.turns = 0
        # 阶段 III（P1 #11）：会话模式，``normal`` 或 ``plan``（/plan、/apply 切换）。
        # 只在进程内存在，下一轮对话通过 ``run_agent(mode=...)`` 写进 graph state。
        self.mode = "normal"
        # W4 阶段 V：当前会话标识（Footer/命令展示与切换用）。
        self.session_id = session_id
        self.session_name = session_name

    def clear(self) -> None:
        """清空当前会话上下文（内存中的对话消息）。"""
        self.messages = []
        self.cleared = True

    def apply_chat_session(self, chat: Any) -> None:
        """切换到另一个会话（``/session new|switch``）：重置本会话的内存上下文。

        非默认会话的历史由 ``cli.sessions`` 写到各自的 ``history.json``，
        内核下一轮会从那里读；因此这里只清掉内存覆盖标记与消息。
        """
        self.session_id = str(getattr(chat, "id", "") or sessions_module.DEFAULT_SESSION_ID)
        self.session_name = str(
            getattr(chat, "label", "") or sessions_module.DEFAULT_SESSION_NAME
        )
        self.messages = []
        self.cleared = False
        self.turns = 0

    def record(self, role: str, content: str) -> None:
        """记录一条会话消息。"""
        self.messages.append({"role": role, "content": content})

    def record_turn(self, user_input: str, reply: str) -> None:
        """记录一轮对话（用户输入 + 助理回复）。"""
        self.record("user", user_input)
        self.record("assistant", reply)
        self.turns += 1

    def history_override(self) -> list[dict[str, Any]] | None:
        """返回要传给内核的会话消息。

        未执行过 ``/clear`` 时返回 ``None``：内核继续按配置从历史文件读取上下文，
        行为与旧版一致。执行过 ``/clear`` 后返回内存中的会话消息，
        使下一轮不再带上被清掉的上下文。
        """
        if not self.cleared:
            return None
        return list(self.messages[-self.history_limit :])


# ---------------------------------------------------------------------------
# 状态数据（规格 3.2）
# ---------------------------------------------------------------------------
def _current_model() -> str:
    """当前模型名：会话模型 → 默认模型 → 配置兜底。"""
    try:
        from agent import provider

        active = provider.get_active_model()
        if active:
            return active
        return provider.resolve_model()
    except Exception as exc:  # noqa: BLE001 - 未配置模型时用配置兜底
        logger.warning("解析当前模型失败，使用配置兜底：%s", exc)
        return config.get_settings().model


def _thinking_level() -> str | None:
    """当前推理档位（``Settings.thinking_level``）。

    W2-B 的配置口径：``THINKING_LEVEL`` 取值 ``off``/``minimal``/``low``/
    ``medium``/``high``/``xhigh``/``max``，未设置/非法时是空串（未知）。
    空串（或读配置失败）一律归一成 ``None``：渲染端就不会去猜级别色，
    也不会把“未知”当成 ``off`` 而隐藏原文。

    参数：无。
    返回：合法档位字符串，或 ``None``（未知）。
    """
    try:
        level = str(getattr(config.get_settings(), "thinking_level", "") or "")
    except Exception as exc:  # noqa: BLE001 - 配置不可读时按未知处理
        logger.warning("读取 thinking_level 失败，按未知处理：%s", exc)
        return None
    cleaned = level.strip().lower()
    return cleaned or None


def _pending_todo_count() -> int:
    """待办中 pending 状态的条目数（经记忆层读取，不直接操作 JSON）。"""
    try:
        from agent import memory

        return sum(
            1
            for item in memory.load_todos()
            if isinstance(item, dict) and item.get("status") == "pending"
        )
    except Exception as exc:  # noqa: BLE001 - 计数失败不影响主流程
        logger.warning("统计待办数量失败：%s", exc)
        return 0


def _usage_snapshot() -> dict[str, int]:
    """读取 llm 的会话累计 usage 快照；不可用时返回空 dict。"""
    try:
        from agent import llm

        return dict(llm.get_session_usage() or {})
    except Exception:  # noqa: BLE001 - 用量不可用不影响对话
        return {}


def _usage_pair(
    before: dict[str, int], after: dict[str, int]
) -> tuple[int | None, int | None]:
    """本轮的 (输入, 输出) token 增量；非正增量返回 ``None``（不展示、不伪造）。"""
    deltas: list[int | None] = []
    for key in ("input", "output"):
        try:
            delta = int(after.get(key) or 0) - int(before.get(key) or 0)
        except (TypeError, ValueError):
            deltas.append(None)
            continue
        deltas.append(delta if delta > 0 else None)
    return deltas[0], deltas[1]


def _session_total(after: dict[str, int]) -> int | None:
    """会话累计 token（网关返回过 usage 才有值）。"""
    try:
        total = int(after.get("total") or 0)
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


# ---------------------------------------------------------------------------
# W5：模型元数据接线（上下文窗口 + 单价）
#
# 数据源是 ``agent.provider`` 的模型元数据（网关 ``GET /v1/models``）：
# ``get_model_info(模型)`` 返回上下文窗口与输入/输出单价，缺失字段为 None。
# 这里的口径：
# - 上下文上限：元数据 → ``CONTEXT_WINDOW`` 配置 → None（未知）；
# - 费用：按网关价目**估算**（不是 Magpie 账单），单价缺失就不显示费用；
# - 任何取数失败都降级为“未知”，不编造数字。
# ---------------------------------------------------------------------------
def _provider_module() -> Any:
    """``agent.provider`` 模块（懒加载）；不可用时返回 ``None``。"""
    try:
        from agent import provider

        return provider
    except Exception as exc:  # noqa: BLE001 - provider 缺失时降级为未知
        logger.debug("provider 模块不可用：%s", exc)
        return None


def _model_meta(model: str | None = None) -> dict[str, Any] | None:
    """当前（或指定）模型的元数据；取不到返回 ``None``。

    元数据来自 ``agent.provider.get_model_info()``（内部带 60s 缓存）；
    网关不可用 / 模型未知时返回 None，不抛异常、不编造默认值。

    参数：model 为模型 id；None 表示用当前会话模型。
    返回：归一化后的元数据 dict，或 ``None``（未知）。
    """
    name = str(model or "").strip() or _current_model()
    if not name:
        return None
    provider_module = _provider_module()
    if provider_module is None:
        return None
    try:
        info = provider_module.get_model_info(name)
    except Exception as exc:  # noqa: BLE001 - 取数失败按未知处理
        logger.debug("读取模型元数据失败（按未知处理）：%s", exc)
        return None
    return info if isinstance(info, dict) else None


def _price_of(info: dict[str, Any] | None, key: str) -> float | None:
    """元数据里的单价；缺失 / 非正数 / 不可解析返回 ``None``（不写 0）。"""
    if not isinstance(info, dict):
        return None
    value = info.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _estimate_round_cost(
    input_tokens: int | None, output_tokens: int | None
) -> float | None:
    """按模型单价估算本轮费用；单价缺失返回 ``None``（不写 $0.00）。

    这是按网关价目（``prompt_price`` / ``completion_price``）的**估算**，
    不是 Magpie 账单；网关未提供单价时不显示费用，也不累加。

    参数：input_tokens / output_tokens 为本轮输入 / 输出 token。
    返回：本轮估算费用（美元）；单价或元数据缺失时返回 ``None``。
    """
    info = _model_meta()
    if not info:
        return None
    prompt_price = _price_of(info, "prompt_price")
    completion_price = _price_of(info, "completion_price")
    if prompt_price is None and completion_price is None:
        return None
    if input_tokens is None and output_tokens is None:
        # 网关没给本轮 usage：费用未知（不写 $0.0000 顶替）。
        return None
    total = 0.0
    try:
        if input_tokens and prompt_price is not None:
            total += int(input_tokens) * prompt_price
        if output_tokens and completion_price is not None:
            total += int(output_tokens) * completion_price
    except (TypeError, ValueError):
        return None
    return total


def _add_cost(current: float | None, round_cost: float | None) -> float | None:
    """累计会话费用；本轮没有费用数据时保持原值（None 仍是 None）。"""
    if round_cost is None:
        return current
    try:
        return float(current or 0.0) + float(round_cost)
    except (TypeError, ValueError):
        return current


def _context_limit() -> int | None:
    """上下文窗口上限（token）（规格 UI-replica-v3 9.3）。

    优先级（W5）：模型元数据 ``get_model_info(当前模型).context_window``
    → 显式配置（环境变量 ``CONTEXT_WINDOW``）→ ``None``（未知）。

    元数据来自网关 ``GET /v1/models``（内部 60s 缓存）；取不到时回落到配置层：
    ``Settings.context_window``，并兼容 ``context_limit`` /
    ``context_window`` / ``max_context_tokens`` 三个旧字段名。

    上限未知时返回 ``None``：状态栏只显示已用 token，不显示百分比与
    ``used/limit``，也不反推假上限。
    """
    info = _model_meta()
    if info:
        value = info.get("context_window")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value

    settings = config.get_settings()
    for name in (
        "context_window",
        "context_limit",
        "max_context_tokens",
    ):
        value = getattr(settings, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _model_line() -> str:
    """模型行（7.3 #22）：``⌁ <provider> · <model>``；无 provider 省略。"""
    model = _current_model()
    if not model:
        return ""
    provider_name, _, model_name = str(model).partition("/")
    if model_name:
        return f"⌁ {provider_name} · {model_name}"
    return f"⌁ {model}"


_MODE_LABELS = {"readonly": "只读", "ask": "确认", "auto": "自动"}


def _session_mode(session: Any) -> str:
    """会话模式（``normal`` / ``plan``）：缺字段或非法值时按 ``normal``。"""
    mode = str(getattr(session, "mode", "") or "").strip().lower()
    return mode if mode in {"normal", "plan"} else "normal"


def _mode_label() -> str:
    """权限/运行模式标签；配置层未提供时返回空串（标题行省略）。"""
    mode = str(getattr(config.get_settings(), "permission_mode", "") or "").strip()
    if not mode:
        return ""
    return _MODE_LABELS.get(mode.lower(), mode)


def _packaging_label() -> str:
    """打包态：源码运行 / 已安装（最底环境行用）。"""
    root = Path(__file__).resolve().parents[1]
    return "源码" if (root / "pyproject.toml").is_file() else "已安装"


def _env_line(mode: str | None = None) -> str:
    """最底环境行（7.3 #23）：运行模式、会话模式、权限、打包态；无内容整行隐藏。

    ``mode`` 为会话模式：计划模式下显示「计划模式」（/plan 进入、/apply 退出），
    普通模式不额外出词，保持旧环境行不变。
    """
    parts = ["运行模式 交互"]
    if str(mode or "").strip().lower() == "plan":
        parts.append("计划模式")
    mode_label = _mode_label()
    if mode_label:
        parts.append(f"权限 {mode_label}")
    parts.append(_packaging_label())
    return " · ".join(part for part in parts if part)


def _session_line(session: Session, pending: int) -> str:
    """Hero 会话状态行（规格 4.4：待办数、轮次、会话状态不进 Hero）。

    待办数已移入 footer（``render_footer_bar`` 的 ``pending_todos``）；
    这里只保留轮次作为会话上下文提示，渲染层若不再支持该参数会自行忽略。
    """
    return f"轮次 {max(0, int(session.turns))}"


def _hero(style: Style, session: Session, pending: int) -> str:
    """Hero 面板：Logo / 标语 / 模型行 / 目录行 + Welcome 命令卡片（旧版首屏）。

    仅在渲染层还没有 ``render_header`` 时作为兼容回退使用。
    """
    return render_hero(
        tagline=SPLASH_TAGLINE,
        model_line=_model_line(),
        cwd=_workspace_root(),
        welcome_commands=command_module.COMMAND_HELP,
        session_line=_session_line(session, pending),
        style=style,
    )


def _header_block(
    style: Style,
    session: Session,
    pending: int,
    *,
    width: int | None = None,
) -> str:
    """首屏 Header（规格 UI-replica-v3 4 / 12）。

    优先调用渲染层的 ``render_header(version, name=..., tagline=..., model_line=...,
    cwd=..., welcome_commands=[(命令名, 描述), ...])``：

    - 12 行框体（顶边框 + 内容 10 行 + 底边框），>=100 列左右双列、70–99 堆叠、
      <70 纯文本（渲染层按 10.2 分级）；
    - Welcome 卡片只列命令名（最多 4 条），描述不进入卡片；
    - 标题位自带品牌名 + 版本号，因此**不再**单独调用 ``render_title_row``，
      避免重复画标题。

    渲染层还没有 ``render_header``（旧环境）时回退 :func:`_hero`。
    """
    renderer: Any = getattr(render_module, "render_header", None)
    if callable(renderer):
        return _call_render(
            renderer,
            read_version(),
            name=ASSISTANT_NAME,
            tagline=SPLASH_TAGLINE,
            model_line=_model_line(),
            cwd=_workspace_root(),
            welcome_commands=list(command_module.COMMAND_HELP),
            width=width,
            style=style,
        )
    return _hero(style, session, pending)

_current_model_impl = _current_model
_current_model = delegated("cli.app", "_current_model")
