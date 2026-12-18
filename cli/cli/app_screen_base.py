"""全屏 REPL 驱动（基础部分：状态、Footer、提交/刷新与后台监听；从 app 拆出）。"""

from __future__ import annotations

import threading
import time
from typing import Any

from agent.logging_setup import get_logger

from . import commands as command_module
from . import sessions as sessions_module
from ._module_ref import delegated
from .app_console import EXIT_COMMANDS
from .app_footer import (
    _footer_bar,
    _footer_env_signature,
    _notify_task_done,
    _task_completion_text,
    _tasks_manager,
)
from .app_meta import _session_chat
from .app_state import Session, _header_block, _session_mode
from .render import Style

logger = get_logger("cli")

_current_model = delegated("cli.app", "_current_model")
_git_branch = delegated("cli.app", "_git_branch")
_mcp_extensions = delegated("cli.app", "_mcp_extensions")
_online_state = delegated("cli.app", "_online_state")
_pending_todo_count = delegated("cli.app", "_pending_todo_count")
_scan_prompts = delegated("cli.app", "_scan_prompts")
_scan_skills = delegated("cli.app", "_scan_skills")
read_version = delegated("cli.app", "read_version")


# ---------------------------------------------------------------------------
# L2.2：全屏 REPL 驱动（四段布局 + 消息模型，暂不流式）
# ---------------------------------------------------------------------------
#: Footer 环境数据的刷新间隔（秒）：扫描 skills/prompts、MCP 列表、网关探测
#: 都是 IO，一律在工作线程上节流重算，渲染线程只读快照。
_FOOTER_ENV_TTL = 2.0


def _current_event_loop() -> Any:
    """当前 prompt_toolkit Application 的 asyncio 事件循环；不在应用内时返回 ``None``。

    工作线程靠它把 ``invalidate`` 排回主线程（``call_soon_threadsafe``）。
    """
    try:
        from prompt_toolkit.application import (  # pyright: ignore[reportMissingImports]
            get_app,
        )

        app = get_app()
        return getattr(app, "loop", None)
    except Exception:  # noqa: BLE001 - 不在 Application 内 / PT 未安装
        return None


class _ScreenReplBase:
    """全屏 REPL 的驱动与状态（L2.2 同步执行；L2.3 再挪到工作线程）。

    职责：
    - 持有消息模型（:class:`cli.messages.Transcript`）与 Footer 状态快照；
    - 作为 Chat/Header/Footer 三类内容的唯一数据源（渲染只读快照）；
    - 处理一次提交（``on_submit``）：追加用户消息 → 跑一轮 → 追加工具/助手消息。

    线程模型（L2.2）：整个提交在主线程（Application 的 accept 回调）里同步跑完；
    L2.3 把这一轮挪到工作线程，让工作线程只改本对象的锁保护状态。
    """

    def __init__(
        self,
        style: Style,
        session: Session,
        ctx: Any,
        transcript: Any = None,
        *,
        threaded: bool = False,
    ) -> None:
        from .messages import Transcript, welcome_messages

        self.style = style
        self.session = session
        self.ctx = ctx
        # W4 阶段 V：多会话——每个会话一个 Transcript，切换时整块换掉。
        # 启动时总是新建当前界面的 Transcript 并登记到会话缓存：重复进入 REPL
        # （以及同进程内的多个界面/测试）不会复用上一次的消息。
        self.manager = sessions_module.get_manager()
        chat = _session_chat(self.manager, session)
        if transcript is not None:
            self.transcript = transcript
        else:
            self.transcript = Transcript(welcome_messages())
        self.manager.register_transcript(chat, self.transcript)
        # 命令层靠这个回调换 Transcript / Footer（CommandContext 是共享对象）。
        if ctx is not None:
            try:
                ctx.on_session_switch = self._on_session_switch
                ctx.session_manager = self.manager
            except Exception as exc:  # noqa: BLE001 - 上下文不可写时只记日志
                logger.debug("绑定会话切换回调失败：%s", exc)
        # Footer 快照（每轮更新；渲染每帧读，不在这里做 IO）。
        # 工作线程写这几个字段，主线程渲染读，所以统一过 _state_lock。
        self._state_lock = threading.RLock()
        self._state: dict[str, Any] = {
            "pending": 0,
            "state": None,
            "elapsed_s": None,
            "input_tokens": None,
            "output_tokens": None,
            "session_total": None,
            # W5：会话累计费用（按网关价目估算；None = 未知/无单价）。
            "session_cost": None,
            "busy": False,
        }
        self._state["pending"] = _pending_todo_count()
        # 工作线程模型（L2.3）：threaded=True 时一轮对话在后台线程跑；
        # 主线程只负责读快照与重绘（刷新走 call_soon_threadsafe）。
        self.threaded = bool(threaded)
        self._turn_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._handle: Any = None
        self._main_thread: threading.Thread | None = None
        self._loop: Any = None
        # W4 阶段 V：全屏界面对象（切换会话时要换它读的 Transcript）。
        self.screen: Any = None
        # 流式状态（L2.4）：chunk 累积、TTFT、工具行 id 映射。
        self._stream_lock = threading.Lock()
        self._stream_text = ""
        # W2-A：推理增量累积（on_reasoning → Message.thinking）。
        self._reasoning_text = ""
        self._ttft_s: float | None = None
        self._request_started = 0.0
        self._tool_rows: dict[str, str] = {}
        # Footer 环境数据快照（L2.5）：工作线程刷新，渲染线程只读。
        self._footer_lock = threading.RLock()
        self._footer_env: dict[str, Any] = {}
        self._footer_env_at = 0.0
        self._footer_cache: dict[tuple[Any, ...], list[str]] = {}
        self._refresh_footer_env(force=True)

    # -- 状态快照（锁保护，工作线程写、主线程读）----------------------------
    @property
    def pending(self) -> int:
        """Footer 待办数（快照）。"""
        with self._state_lock:
            return int(self._state["pending"] or 0)

    @pending.setter
    def pending(self, value: int) -> None:
        with self._state_lock:
            self._state["pending"] = int(value or 0)

    @property
    def state(self) -> str | None:
        """Footer 状态行（idle 为 ``None``）。"""
        with self._state_lock:
            return self._state["state"]

    @state.setter
    def state(self, value: str | None) -> None:
        with self._state_lock:
            self._state["state"] = value

    @property
    def elapsed_s(self) -> float | None:
        """上轮耗时（秒）。"""
        with self._state_lock:
            return self._state["elapsed_s"]

    @elapsed_s.setter
    def elapsed_s(self, value: float | None) -> None:
        with self._state_lock:
            self._state["elapsed_s"] = value

    @property
    def input_tokens(self) -> int | None:
        """上轮输入 token。"""
        with self._state_lock:
            return self._state["input_tokens"]

    @input_tokens.setter
    def input_tokens(self, value: int | None) -> None:
        with self._state_lock:
            self._state["input_tokens"] = value

    @property
    def output_tokens(self) -> int | None:
        """上轮输出 token。"""
        with self._state_lock:
            return self._state["output_tokens"]

    @output_tokens.setter
    def output_tokens(self, value: int | None) -> None:
        with self._state_lock:
            self._state["output_tokens"] = value

    @property
    def session_total(self) -> int | None:
        """进程内累计 token。"""
        with self._state_lock:
            return self._state["session_total"]

    @session_total.setter
    def session_total(self, value: int | None) -> None:
        with self._state_lock:
            self._state["session_total"] = value

    @property
    def session_cost(self) -> float | None:
        """会话累计费用（美元，按网关价目估算）；未知时为 ``None``。"""
        with self._state_lock:
            return self._state.get("session_cost")

    @session_cost.setter
    def session_cost(self, value: float | None) -> None:
        with self._state_lock:
            self._state["session_cost"] = value

    @property
    def busy(self) -> bool:
        """本轮是否在跑（流式期间为 True：Editor 上边框 spinner / Footer working）。"""
        with self._state_lock:
            return bool(self._state["busy"])

    @busy.setter
    def busy(self, value: bool) -> None:
        with self._state_lock:
            self._state["busy"] = bool(value)

    def footer_state(self) -> dict[str, Any]:
        """Footer 渲染用的一致性快照（一次锁内取完，不与写入交错）。"""
        with self._state_lock:
            return dict(self._state)

    # -- 内容来源（每帧调用，只读快照）-------------------------------------
    def header(self, width: int) -> str:
        """Header 文本（宽度由布局层统一给出）。"""
        return _header_block(self.style, self.session, self.pending, width=width)

    def footer(self, width: int) -> str:
        """Footer 三段（L2.5）：状态行每帧重算，环境行按签名缓存。

        - 第 1 行：面包屑/版本/分支/待办/状态耗时 + 上下文占用 + 本轮 token；
        - 第 2 行：provider · model；
        - 第 3 行：权限 / MCP 在线数 / 网关 / skills·prompts 计数 / 打包态。

        ``_footer_env_signature`` 不变时只重算状态行（环境行直接复用缓存），
        即 L1 的 footer 去重语义迁入固定 Footer；环境变化（模型/cwd/分支/上限/
        宽度）或 TTL 到期才重算第 2–3 行。
        """
        snapshot = self.footer_state()
        branch = _git_branch()
        with self._footer_lock:
            env = dict(self._footer_env)
        status = _footer_bar(
            self.style,
            pending=snapshot["pending"],
            state=snapshot["state"],
            elapsed_s=snapshot["elapsed_s"],
            used_tokens=snapshot["session_total"],
            input_tokens=snapshot["input_tokens"],
            output_tokens=snapshot["output_tokens"],
            branch=branch,
            with_context=False,
            width=width,
            # 状态行左侧需要版本号；环境类字段（skills/MCP/网关）不用。
            env={"version": env.get("version")},
            # W5：会话累计费用（未知时 None，渲染层整段省略）。
            cost_usd=snapshot.get("session_cost"),
        )
        tail = self._footer_tail(width, branch)
        return "\n".join([status, *tail])

    def _footer_env_data(self) -> dict[str, Any]:
        """采集真实环境字段（只在工作线程/构造时调，不在渲染帧里跑）。

        权限模式/打包态/运行模式已由 ``_env_line()`` 提供，这里不再重复传，
        避免 Footer 第 3 行出现 ``权限 确认 · … · 权限 确认``。
        """
        model = _current_model()
        provider, _, model_name = str(model or "").partition("/")
        skills, _warnings = _scan_skills()
        prompts, _prompt_warnings = _scan_prompts()
        mcp_online = sum(
            1 for item in _mcp_extensions() if "(online)" in str(item).lower()
        )
        return {
            "version": read_version(),
            "provider": provider if model_name else None,
            "skills": len(skills),
            "prompts": len(prompts),
            "mcp_online": mcp_online,
            "gateway_online": _online_state(),
        }

    def _refresh_footer_env(self, *, force: bool = False) -> None:
        """重算 Footer 环境快照（带 TTL 节流）并清空环境行缓存。"""
        now = time.monotonic()
        with self._footer_lock:
            if not force and (now - self._footer_env_at) < _FOOTER_ENV_TTL:
                return
        data = self._footer_env_data()
        with self._footer_lock:
            self._footer_env = data
            self._footer_env_at = now
            self._footer_cache.clear()

    def _footer_tail(self, width: int, branch: str) -> list[str]:
        """Footer 第 2–3 行（模型行 + 环境行），按环境签名缓存。"""
        mode = _session_mode(self.session)
        signature = _footer_env_signature(branch, width, mode)
        with self._footer_lock:
            cached = self._footer_cache.get(signature)
            if cached is not None:
                return list(cached)
            env = dict(self._footer_env)
        block = _footer_bar(
            self.style,
            pending=0,
            state=None,
            elapsed_s=None,
            used_tokens=None,
            input_tokens=None,
            output_tokens=None,
            branch=branch,
            with_context=True,
            width=width,
            env=env,
            mode=mode,
            # 固定 Footer 只有 3 行（状态 / 模型 / 环境）：cwd 已在 Header，
            # 这里不重复占一行，否则环境行会被裁掉。
            cwd="",
        )
        lines = block.splitlines()
        tail = lines[1:] if lines else []
        with self._footer_lock:
            self._footer_cache = {signature: tail}
        return list(tail)

    # -- 重绘 -------------------------------------------------------------
    @property
    def handle(self) -> Any:
        """绑定的 Application 句柄（主线程用）。"""
        return self._handle

    def attach(self, handle: Any, loop: Any = None) -> None:
        """绑定 Application 句柄与事件循环（在 Application 内调时抓 loop）。"""
        self._handle = handle
        self._main_thread = threading.current_thread()
        if loop is not None:
            self._loop = loop

    def refresh(self) -> None:
        """请求重绘。

        主线程直接 ``invalidate``；工作线程必须走
        ``loop.call_soon_threadsafe(invalidate)``（SPEC 3.5 / REVIEW 7.5：
        工作线程不得直接改 PT 控件或直接调 ``app.invalidate()``）。
        """
        handle = self._handle
        if handle is None:
            return
        main = self._main_thread
        loop = self._loop
        if (
            loop is not None
            and main is not None
            and threading.current_thread() is not main
        ):
            try:
                loop.call_soon_threadsafe(handle.invalidate)
                return
            except RuntimeError:  # 事件循环已关闭：退化为直接重绘（收尾阶段）
                logger.debug("事件循环已关闭，直接重绘一次")
        handle.invalidate()

    # -- 提交处理 ---------------------------------------------------------
    def on_submit(self, text: str, handle: Any = None) -> None:
        """Application 的 Enter 回调：一条输入 → 命令或一轮对话。"""
        if handle is not None:
            self.attach(handle, _current_event_loop())
        body = (text or "").strip()
        if not body:
            self.refresh()
            return
        if body.lower() in EXIT_COMMANDS:
            self.exit()
            return
        parsed = command_module.parse_command(body)
        if parsed is not None:
            name, args = parsed
            self.run_command(name, args)
            return
        if self.threaded:
            self.start_turn(body)
        else:
            self.run_turn(body)

    def exit(self) -> None:
        """退出 Application（``/exit``、Ctrl+D 语义）。"""
        self.close_background_listener()
        handle = self._handle
        if handle is not None:
            handle.exit()

    # -- W4 阶段 V：多会话切换 / 后台任务完成回调 --------------------------
    def _on_session_switch(self, chat: Any) -> None:
        """``/session new|switch`` 后换成该会话的 Transcript 并重算 Footer。"""
        try:
            self.transcript = self.manager.transcript_for(chat)
        except Exception as exc:  # noqa: BLE001 - 换 Transcript 失败时保留原消息
            logger.warning("切换会话 Transcript 失败：%s", exc)
        screen = self.screen
        if screen is not None:
            # 全屏渲染层持有 Transcript 引用，换会话必须同步，否则 Chat 不刷新。
            try:
                screen.transcript = self.transcript
                if hasattr(screen, "_rows_key"):
                    screen._rows_key = None  # noqa: SLF001 - 作废行缓存
            except Exception as exc:  # noqa: BLE001 - 渲染层不可写时只记日志
                logger.debug("同步渲染层 Transcript 失败：%s", exc)
        self.pending = _pending_todo_count()
        self._refresh_footer_env(force=True)
        self.refresh()

    def _on_background_task(self, task: Any) -> None:
        """后台任务完成：会话里插一条 system 消息 + 弹桌面通知（工作线程上调用）。"""
        from .messages import Message

        text = _task_completion_text(task)
        try:
            self.transcript.append(Message(role="system", text=text))
        except Exception as exc:  # noqa: BLE001 - 消息插入失败不影响任务
            logger.warning("插入后台任务完成消息失败：%s", exc)
        _notify_task_done(task)
        self.refresh()

    def attach_background_listener(self) -> Any:
        """把本界面的完成回调挂到后台任务管理器（幂等）。"""
        manager = _tasks_manager()
        if manager is None:
            return None
        manager.add_listener(self._on_background_task)
        return manager

    def close_background_listener(self) -> None:
        """摘掉本界面的完成回调（退出前调用，避免回调打到已销毁的控件）。"""
        manager = _tasks_manager()
        if manager is None:
            return
        manager.remove_listener(self._on_background_task)

