"""全屏 REPL 驱动（轮次执行与流式/工具状态；从 app 拆出）。"""

from __future__ import annotations

import threading
import time
from typing import Any

from agent.logging_setup import get_logger

from . import commands as command_module
from ._module_ref import delegated
from .app_approval import _terminal_approval_handler
from .app_runtime import (
    _is_failure_reply,
    _last_metrics,
    _reset_metrics,
)
from .app_screen_base import _ScreenReplBase
from .app_state import (
    Session,
    _add_cost,
    _estimate_round_cost,
    _session_total,
    _thinking_level,
    _usage_pair,
)
from .render import Style

logger = get_logger("cli")
_current_model = delegated("cli.app", "_current_model")
_pending_todo_count = delegated("cli.app", "_pending_todo_count")
_run_round = delegated("cli.app", "_run_round")
_usage_snapshot = delegated("cli.app", "_usage_snapshot")


class _ScreenRepl(_ScreenReplBase):
    """全屏 REPL 驱动：轮次执行、流式回调与工具状态。"""

    # -- 线程入口（L2.3）--------------------------------------------------
    def start_turn(self, text: str) -> threading.Thread:
        """把一轮对话交给工作线程（不阻塞输入；并发请求串行化在 _turn_lock）。"""
        thread = threading.Thread(
            target=self.run_turn,
            args=(text,),
            name="l2-turn",
            daemon=True,
        )
        self._threads.append(thread)
        thread.start()
        return thread

    def wait_for_turns(self, timeout: float | None = 30.0) -> None:
        """等所有工作线程结束（测试与退出前收尾）。"""
        for thread in list(self._threads):
            thread.join(timeout)
        self._threads = [thread for thread in self._threads if thread.is_alive()]

    def run_command(self, name: str, args: Any) -> Any:
        """执行斜杠命令：输出进 Chat，``/clear`` 重置消息与指标。"""
        from .messages import Message, welcome_messages

        outcome = command_module.dispatch(name, args, self.ctx)
        if outcome.session_cleared:
            self.transcript.clear()
            self.transcript.extend(welcome_messages())
            self.input_tokens = None
            self.output_tokens = None
            self.session_total = None
            # W5：/clear 重置会话，费用累计也清零。
            self.session_cost = None
            self.state = None
            self.elapsed_s = None
            _reset_metrics()
        output = getattr(outcome, "output", "") or ""
        if output:
            self.transcript.append(Message(role="system", text=str(output)))
        self.pending = _pending_todo_count()
        # 命令可能改模型/权限/待办：重算 Footer 环境段（/model、/clear 等）。
        self._refresh_footer_env(force=True)
        self.refresh()
        if outcome.exit_requested:
            self.exit()
        return outcome

    def run_turn(self, text: str) -> str | None:
        """跑一轮对话：用户消息 → 流式助手消息 → 工具消息（L2.4）。

        并发保护：整轮串行在 ``_turn_lock`` 内 —— 内核的工具观察者是进程级全局
        （``agent.graph.set_tool_observer``），同时跑两轮会互相覆盖；串行也是
        UI 上“先来先答”的语义。锁在外层，保证消息顺序稳定。
        """
        # L7：达到用量上限时在对话入口返回可读提示，不发起模型请求。
        try:
            from agent import usage_limits

            blocked = usage_limits.check_before_chat()
        except Exception:  # noqa: BLE001 - 用量检查失败不阻断入口
            blocked = None
        if blocked:
            from .messages import Message

            self.transcript.append(Message(role="system", text=blocked))
            self.refresh()
            return blocked
        with self._turn_lock:
            return self._run_turn_locked(text)

    def _run_turn_locked(self, text: str) -> str | None:
        """已拿锁的一轮实现（工作线程执行；流式回调也在这个线程上）。"""
        from .messages import Message

        model = _current_model()
        provider, _, model_name = str(model or "").partition("/")
        self.transcript.append(
            Message(
                role="user",
                text=text,
                copy_text=text,
                model=model_name or model,
                provider=provider if model_name else "",
            )
        )
        # 流式占位：先建空助手消息，chunk 到达时在它身上追加（state=pending）。
        # ``thinking_level`` 来自 Settings（空串 → None）：渲染端据此选级别色，
        # ``off``/``SHOW_THINKING=0`` 只留「…thinking…」摘要。
        assistant = Message(
            role="assistant",
            text="",
            state="pending",
            streaming=True,
            model=model_name or model,
            provider=provider if model_name else "",
            thinking_level=_thinking_level(),
        )
        self.transcript.append(assistant)
        self._stream_lock = threading.Lock()
        self._stream_text = ""
        self._reasoning_text = ""
        self._ttft_s: float | None = None
        self._tool_rows.clear()
        self._request_started = time.perf_counter()
        self.state = "⠋ working"
        self.busy = True
        self.elapsed_s = None
        self.refresh()

        before = _usage_snapshot()
        started = time.monotonic()
        try:
            reply = _run_round(
                text,
                self.session,
                self.style,
                observer=self._tool_observer(),
                callbacks=self._stream_callbacks(assistant.id),
                approval_handler=_terminal_approval_handler,
            )
        except ImportError as exc:
            logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
            self._fail(
                "内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。",
                discard=assistant.id,
            )
            return None
        except KeyboardInterrupt:
            # Ctrl+C（全屏里是退出 Application）：收尾 busy 后原样向上抛。
            self._converge_stream(assistant.id, "已中断。")
            raise
        except Exception as exc:  # noqa: BLE001 - 单轮异常不拆掉界面
            logger.error("单轮处理异常：%s", exc, exc_info=True)
            self._fail("这一轮处理失败，已跳过，可以继续输入。", discard=assistant.id)
            return None
        finally:
            self.busy = False

        elapsed = max(0.0, time.monotonic() - started)
        after = _usage_snapshot()
        input_tokens, output_tokens = _usage_pair(before, after)
        self.input_tokens, self.output_tokens = input_tokens, output_tokens
        self.session_total = _session_total(after)
        # W5：按模型单价估算本轮费用并累计到会话（估算，非 Magpie 账单）。
        self.session_cost = _add_cost(
            self.session_cost, _estimate_round_cost(input_tokens, output_tokens)
        )
        self.elapsed_s = elapsed
        failed = _is_failure_reply(reply)
        self.state = "✗ error" if failed else "✓ done"
        usage = {
            "input": input_tokens,
            "output": output_tokens,
            "duration_s": elapsed,
        }
        metrics = _last_metrics()
        if isinstance(metrics.get("tps"), (int, float)):
            usage["tps"] = metrics.get("tps")
        # TTFT 只采信真实首块时刻（流式）；非流式/整段兜底留空，不伪造。
        if self._ttft_s is not None:
            usage["ttft_s"] = self._ttft_s
        elif isinstance(metrics.get("ttft_s"), (int, float)):
            usage["ttft_s"] = metrics.get("ttft_s")
        # 用最终回复覆盖 chunk 累积（backend 契约：join(chunks) == message.content，
        # 覆盖而不是再追加一份，避免重复渲染）。
        self.transcript.update(
            assistant.id,
            text=reply,
            copy_text=reply,
            state="error" if failed else "done",
            streaming=False,
            usage=usage,
            error=None if not failed else reply,
        )
        self._close_tool_rows()
        self.pending = _pending_todo_count()
        # L2.5：一轮结束后重算 Footer 环境快照（带 TTL，扫描/探测不在渲染帧里跑）。
        self._refresh_footer_env()
        self.refresh()
        return reply

    # -- 流式回调（L2.4）---------------------------------------------------
    def _stream_callbacks(self, message_id: str) -> Any:
        """构造 ``llm.StreamCallbacks``：chunk / 首块 / 工具状态 / 推理 → 消息模型。

        回调在工作线程上触发，只改锁保护的 Transcript / 状态快照，
        刷新统一走 :meth:`refresh`（内部转 ``call_soon_threadsafe``）。
        ``on_reasoning`` 是 W2-B 新增的推理增量回调：文本累加进
        ``Message.thinking``，是否展示原文由渲染端按
        ``SHOW_THINKING``/``thinking_level`` 决定（这里只负责存）。
        """
        from agent import llm

        def on_chunk(text: str) -> None:
            chunk = str(text or "")
            if not chunk:
                return
            with self._stream_lock:
                self._stream_text += chunk
                current = self._stream_text
            self.transcript.update(message_id, text=current, streaming=True)
            self.refresh()

        def on_reasoning(text: str) -> None:
            """推理增量：拼进 ``Message.thinking``（无数据时消息上保持空串）。"""
            chunk = str(text or "")
            if not chunk:
                return
            with self._stream_lock:
                self._reasoning_text += chunk
                current = self._reasoning_text
            self.transcript.update(message_id, thinking=current)
            self.refresh()

        def on_first_content(ts: float) -> None:
            # 只认第一次（工具后的第二轮请求会再次触发，TTFT 不重置）。
            if self._ttft_s is not None:
                return
            try:
                self._ttft_s = max(0.0, float(ts) - self._request_started)
            except (TypeError, ValueError):  # pragma: no cover - 后端契约外输入
                return

        def on_tool_state(name: str, state: str) -> None:
            self._tool_state(str(name or ""), str(state or ""))

        return llm.StreamCallbacks(
            on_chunk=on_chunk,
            on_first_content=on_first_content,
            on_tool_state=on_tool_state,
            on_reasoning=on_reasoning,
        )

    def _tool_state(self, name: str, state: str) -> None:
        """工具状态迁移：requested→pending 行，ok/error→终态，end→收尾。"""
        from .messages import Message

        if not name:
            return
        message_id = self._tool_rows.get(name)
        if state == "requested":
            if message_id is not None:
                current = self._find(message_id)
                if current is not None and current.state == "pending":
                    return
            message = Message(
                role="tool",
                tool_name=name,
                state="pending",
                tool_calls=[{"name": name, "state": "pending"}],
            )
            self.transcript.append(message)
            self._tool_rows[name] = message.id
            self.refresh()
            return
        if message_id is None:
            # 只收到 start/ok/end（没经过 requested）：补一行，避免丢事件。
            message = Message(
                role="tool",
                tool_name=name,
                state="pending",
                tool_calls=[{"name": name, "state": "pending"}],
            )
            self.transcript.append(message)
            message_id = message.id
            self._tool_rows[name] = message_id
        if state == "start":
            self.refresh()
            return
        if state in ("ok", "error"):
            self.transcript.update(
                message_id,
                state="done" if state == "ok" else "error",
            )
            self.refresh()
            return
        if state == "end":
            # 兜底收敛：只收到 requested 没等到 start/ok/error 时也要关掉这一行。
            current = self._find(message_id)
            if current is not None and current.state == "pending":
                self.transcript.update(message_id, state="done")
            self._tool_rows.pop(name, None)
            self.refresh()

    def _close_tool_rows(self) -> None:
        """整轮收尾：把还挂着的工具行收敛（异常/截断时不会永远转圈）。"""
        for name, message_id in list(self._tool_rows.items()):
            current = self._find(message_id)
            if current is not None and current.state == "pending":
                self.transcript.update(message_id, state="done")
            self._tool_rows.pop(name, None)

    def _find(self, message_id: str) -> Any:
        """按 id 从快照里找消息（只读，不持有写句柄）。"""
        for message in self.transcript.snapshot():
            if message.id == message_id:
                return message
        return None

    def _converge_stream(self, message_id: str, note: str) -> None:
        """中途中断：把助手消息的流式占位收敛掉（不再転圈）。"""
        with self._stream_lock:
            current = self._stream_text
        self.transcript.update(
            message_id,
            text=(current + ("\n" if current else "") + note),
            streaming=False,
            state="error",
            error=note,
        )
        self._close_tool_rows()
        self.refresh()

    # -- 内部 -------------------------------------------------------------
    def _fail(
        self,
        message: str,
        *,
        discard: str | None = None,
    ) -> None:
        """把失败信息作为错误态助手消息呈现（不抛、不退出）。

        ``discard`` 用于去掉流式占位消息，避免空助手消息留在对话里。
        """
        from .messages import Message

        self.busy = False
        self.state = "✗ error"
        if discard is not None:
            self.transcript.remove(discard)
        self.transcript.append(
            Message(role="assistant", text=message, state="error", error=message)
        )
        self._close_tool_rows()
        self.refresh()

    def _tool_observer(self) -> Any:
        """工具事件 → 追加/更新工具消息（单行摘要，不打断消息层级）。

        与 ``on_tool_state`` 共用 ``_tool_rows`` 映射：``requested`` 先建行，
        ``tool_start`` 只补参数（复用同一行），``tool_end`` 写结果与终态，
        确保一次工具调用只占一行。
        """
        from .messages import Message

        def observer(event: str, payload: dict[str, Any]) -> None:
            name = str(payload.get("name") or "")
            if event == "tool_start":
                call = {
                    "name": name,
                    "state": "pending",
                    "params": payload.get("params"),
                }
                message_id = self._tool_rows.get(name)
                if message_id is not None and self.transcript.update(
                    message_id, state="pending", tool_calls=[call]
                ) is not None:
                    self.refresh()
                    return
                message = Message(
                    role="tool", tool_name=name, state="pending", tool_calls=[call]
                )
                self.transcript.append(message)
                self._tool_rows[name] = message.id
                self.refresh()
                return
            if event != "tool_end":
                return
            result = payload.get("result")
            state = "done"
            if isinstance(result, dict) and not result.get("ok", True):
                state = "error"
            call = {"name": name, "state": state, "result": result}
            message_id = self._tool_rows.get(name)
            if message_id is not None and self.transcript.update(
                message_id, state=state, tool_calls=[call]
            ) is not None:
                self.refresh()
                return
            self.transcript.append(
                Message(role="tool", tool_name=name, state=state, tool_calls=[call])
            )
            self.refresh()

        return observer

