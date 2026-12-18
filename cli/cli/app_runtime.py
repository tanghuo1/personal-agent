"""CLI 运行时：指标、网关探测、配置判断、单轮执行（从 app 拆出）。"""

from __future__ import annotations

import socket
from typing import Any
from urllib.parse import urlparse

from agent import config
from agent.logging_setup import get_logger

from . import commands as command_module
from ._module_ref import delegated
from .app_approval import _terminal_approval_handler
from .app_console import CONFIG_HELP
from .app_state import Session, _session_mode
from .render import (
    Style,
    debug_enabled,
    error_line,
    reply_line,
    tool_call_line,
    tool_debug_json,
    tool_result_line,
)

logger = get_logger("cli")
run_agent = delegated("cli.app", "run_agent")


def _last_metrics() -> dict[str, Any]:
    """最近一次模型请求的指标（TTFT / TPS / 耗时）；不可用时返回空 dict。"""
    try:
        from agent import llm

        getter: Any = getattr(llm, "get_last_metrics", None)
        if callable(getter):
            raw: Any = getter() or {}
            return dict(raw)
    except Exception:  # noqa: BLE001 - 指标不可用不影响对话
        return {}
    return {}


def _reset_metrics() -> None:
    """清空 llm 指标快照（``/clear`` 后调用；没有该函数时忽略）。"""
    try:
        from agent import llm

        reset: Any = getattr(llm, "reset_metrics", None)
        if callable(reset):
            reset()
    except Exception:  # noqa: BLE001 - 指标清理失败不影响对话
        return


def _probe_gateway(settings: config.Settings) -> bool | None:
    """探测网关连通性：``True`` 可连、``False`` 明确未连、``None`` 未知。

    仅做一次瞬时 TCP 连接（0.4s 超时）。远端超时/无法判定时返回 ``None``，
    不臆断离线，交由具体命令在失败时给出可读提示。
    """
    base = settings.magpie_base_url
    try:
        parsed = urlparse(base)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except Exception:  # noqa: BLE001 - 地址不合法时交给具体命令处理
        return None
    if not host:
        return None
    # 本机网关应瞬时连通或被拒绕；Windows 下关闭端口可能抛 TimeoutError，
    # 因此本机地址的任何连接失败都判为未连接；远端仅在明确拒绝时判为离线。
    is_local = host.lower() in {"127.0.0.1", "localhost", "::1"}
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError as exc:  # 含 ConnectionRefusedError / TimeoutError
        if is_local or isinstance(exc, ConnectionRefusedError):
            return False
        return None


def _gateway_notice(settings: config.Settings) -> str | None:
    """网关未连接时返回可读提示；正常/不确定时返回 ``None``。"""
    if _probe_gateway(settings) is False:
        return f"网关 {settings.magpie_base_url} 未连接，请先启动 Magpie；其余命令仍可使用。"
    return None


def _online_state() -> bool | None:
    """标题行右上的在线状态（7.3 #1）：可连 / 明确未连 / 未知。"""
    try:
        return _probe_gateway(config.get_settings())
    except Exception:  # noqa: BLE001 - 探测失败按未知处理，不影响启动
        return None


def _startup_notice(online: bool | None = None) -> str | None:
    """F3：启动横幅的可读提示（网关未连接 / 模型未解析）。

    ``online`` 由调用方传入时复用已探测结果，避免重复建连；
    任何异常都转成提示文字，不向上抛堆栈。无问题时返回 ``None``。
    """
    settings = config.get_settings()
    state = _online_state() if online is None else online
    if state is False:
        return f"网关 {settings.magpie_base_url} 未连接，请先启动 Magpie；其余命令仍可使用。"
    if not settings.default_model:
        return (
            "尚未设置 DEFAULT_MODEL，当前用兼容默认模型；"
            "可先 /models 查看，再用 /model <id> 切换。"
        )
    try:
        from agent import provider

        provider.resolve_model()
    except Exception as exc:  # noqa: BLE001 - 解析失败以提示展示
        return f"模型未解析：{exc}"
    return None


def _is_configured() -> bool:
    """判断是否具备可用配置（规格 CLI v3 P2-4）。

    优先使用 ``Settings.is_configured``（合并后为“base_url + api_key 齐备即 true”）；
    该方法缺失或返回旧版结果时，回退现有判断逻辑（OPENAI_API_KEY / DEFAULT_MODEL /
    AGENT_MODEL 显式改动 / 会话内 /model），保证合并前行为不回归。
    """
    settings = config.get_settings()
    is_configured = getattr(settings, "is_configured", None)
    if is_configured:
        return True

    if settings.api_key:
        return True
    if settings.default_model:
        return True
    if settings.model and settings.model != config.DEFAULT_MODEL:
        return True
    try:
        from agent import provider

        if provider.get_active_model():
            return True
    except Exception:  # noqa: BLE001 - provider 不可用时按未配置处理
        return False
    return False


# ---------------------------------------------------------------------------
# 内核调用
# ---------------------------------------------------------------------------
def _tool_observer(style: Style) -> Any:
    """工具事件回调：调用前显示工具名，完成后显示业务摘要。"""

    def observer(event: str, payload: dict[str, Any]) -> None:
        name = str(payload.get("name") or "")
        if event == "tool_start":
            print(tool_call_line(name, style))
            return
        if event == "tool_end":
            result = payload.get("result")
            if isinstance(result, dict):
                print(tool_result_line(name, result, style))
                if debug_enabled():
                    print(tool_debug_json(result))
            return

    return observer


def _run_round(
    text: str,
    session: Session,
    style: Style,
    *,
    observer: Any = None,
    callbacks: Any = None,
    approval_handler: Any = None,
) -> str:
    """调用内核处理一轮输入，返回回复文本。

    工具调用过程通过内核的观察者回调实时展示；``observer`` 缺省用打印版
    （L1 滚动区），全屏界面传自己的观察者把工具事件写进消息模型。
    ``callbacks`` 非空时内核自动走流式（契约见 ``docs/l2-stream-backend-report.md``）。
    ``approval_handler`` 非空时传入内核，用于 ask 模式的真实用户审批；
    为 None 时保持旧调用形态（测试/离线脚本按原参数断言）。
    ``session.mode`` 为 ``plan`` 时把计划模式写进内核（普通模式保持旧调用形态）。
    """
    from agent.graph import set_tool_observer

    previous = set_tool_observer(observer if observer is not None else _tool_observer(style))
    # 计划模式才需要多传一个参数：普通模式严格保持旧的 run_agent(text) 调用形态，
    # 一次性模式与既有用例（断言调用参数）因此不受影响。
    extra: dict[str, Any] = {}
    if _session_mode(session) == "plan":
        extra["mode"] = "plan"
    if approval_handler is not None:
        extra["approval_handler"] = approval_handler
    try:
        override = session.history_override()
        # F13：把本轮的写文件历史归属到当前 CLI 会话（内核生成每轮唯一 turn_id）。
        try:
            from agent import file_history

            history_scope = file_history.turn_scope(
                session_id=getattr(session, "session_id", None)
            )
        except Exception:  # noqa: BLE001 - 文件历史模块不可用时保持旧调用形态
            import contextlib

            history_scope = contextlib.nullcontext()
        with history_scope:
            # 非流式（callbacks=None）时保持旧调用形式逐字不变：旧用例/探针会断言
            # 调用参数，也保证一次性模式与打印路径不受 L2.4 影响。
            if callbacks is None:
                if override is None:
                    reply = run_agent(text, **extra)
                else:
                    reply = run_agent(text, history=override, **extra)
            else:
                # 只有 /clear 过才需要覆盖会话上下文；有回调就由内核自动走流式。
                if override is None:
                    reply = run_agent(text, callbacks=callbacks, **extra)
                else:
                    reply = run_agent(
                        text, history=override, callbacks=callbacks, **extra
                    )
    finally:
        set_tool_observer(previous)

    session.record_turn(text, reply)
    return reply


def _is_failure_reply(reply: str) -> bool:
    """判断回复是否为内核兜底出来的失败提示（用于一次性模式的退出码）。"""
    body = (reply or "").strip()
    if not body:
        return True
    try:
        from agent import llm

        markers = {
            llm.AUTH_ERROR_MESSAGE,
            llm.TIMEOUT_ERROR_MESSAGE,
            llm.GATEWAY_ERROR_MESSAGE,
            llm.GENERIC_ERROR_MESSAGE,
        }
    except Exception:  # noqa: BLE001 - 兜底模块不可用时只按空回复判断
        return False
    return body in markers


# ---------------------------------------------------------------------------
# 两种运行模式（规格 3.1）
# ---------------------------------------------------------------------------
def _run_once(text: str, style: Style) -> int:
    """一次性命令模式：处理单条输入，打印回复后退出。"""
    if not _is_configured():
        print(command_module.first_run_hint() or CONFIG_HELP)
        return 0

    # L7：用量达到上限时在对话入口返回可读提示，不发起模型请求。
    try:
        from agent import usage_limits

        blocked = usage_limits.check_before_chat()
    except Exception:  # noqa: BLE001 - 用量检查失败不阻断入口
        blocked = None
    if blocked:
        print(blocked)
        return 1

    # 一次性模式不打印 splash，也不打印 footer：只处理输入并输出回复。
    session = Session(config.get_settings().history_limit)

    try:
        reply = _run_round(
            text, session, style, approval_handler=_terminal_approval_handler
        )
    except ImportError as exc:
        logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
        print(error_line("内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。"))
        return 1
    except KeyboardInterrupt:
        print("\n已取消。")
        return 1
    except Exception as exc:  # noqa: BLE001 - 单轮失败退出码为 1
        logger.error("单轮处理异常：%s", exc, exc_info=True)
        print(error_line(f"处理失败：{exc}"))
        return 1

    print(reply_line(reply, style))
    for hint_line in command_module.rule_proposal_hint_lines():
        print(hint_line)
    return 1 if _is_failure_reply(reply) else 0

_run_round_impl = _run_round
_online_state_impl = _online_state
_is_configured_impl = _is_configured
_run_round = delegated("cli.app", "_run_round")
_online_state = delegated("cli.app", "_online_state")
_is_configured = delegated("cli.app", "_is_configured")
