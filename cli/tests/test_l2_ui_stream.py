"""L2.4 验收：流式接入 UI（SPEC-L2-v1.3 3.6 / 5.2，后端契约见 docs/l2-stream-backend-report.md）。

覆盖：

- ``on_chunk`` 逐块累积进助手消息（``streaming=True``），结束时用最终回复**覆盖**
  （不重复追加，``join(chunks) == content``）；
- ``on_first_content`` 只认第一次（工具后的第二轮请求不重置 TTFT），非流式/整段兜底
  不触发时 TTFT 留空、不伪造；usage 缺失保持 ``None``（不补 0）；
- ``on_tool_state`` 的 requested/start/ok/error/end 与 graph 观察者（``tool_start`` /
  ``tool_end``）共用一行工具消息：pending → success/error，end 负责兜底收敛；
- 流式期间 ``driver.busy`` 为真（Editor 顶边框 ``⠋ working``），结束/异常/中断后清除；
- Ctrl+C 中断：收敛流式占位后原样上抛（REPL 退出语义不变）。
"""

from __future__ import annotations

import contextlib
import importlib
import time
import unittest
import unittest.mock
from typing import Any

from cli import fragments, messages, render

WORKING_LABEL = "⠋ working"


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时跳过
        test_case.skipTest("prompt_toolkit 未安装")


class _FakeHandle:
    """ScreenHandle 替身：记录 invalidate / exit。"""

    def __init__(self) -> None:
        self.invalidations = 0
        self.exited = False

    def invalidate(self) -> None:
        self.invalidations += 1

    def exit(self, result: Any = None) -> None:
        del result
        self.exited = True


class _StreamCase(unittest.TestCase):
    """公共装置：同步 ``_ScreenRepl``（便于逐步断言）+ 假 handle。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )
        self.driver = self.app_module._ScreenRepl(self.style, self.session, self.ctx)
        self.handle = _FakeHandle()
        self.driver.attach(self.handle)

    def snapshot(self) -> list[Any]:
        return self.driver.transcript.snapshot()

    def run_turn(self, agent: Any, text: str = "你好") -> str | None:
        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=agent
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            return self.driver.run_turn(text)

    def assistant(self) -> Any:
        for message in reversed(self.snapshot()):
            if message.role == "assistant":
                return message
        raise AssertionError(f"没有助手消息：{self.snapshot()!r}")


class StreamingAssistantTests(_StreamCase):
    """助手消息：chunk 累积 → 最终覆盖；streaming/busy 状态迁移。"""

    def test_chunks_accumulate_then_final_reply_overwrites(self) -> None:
        """chunk 逐块累积（streaming=True），最后用最终回复覆盖，不重复。"""
        observed: list[tuple[str, bool, str]] = []

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            self.assertIsNotNone(callbacks, "必须把回调注册表传进内核（否则不会流式）")
            callbacks.on_first_content(time.perf_counter())
            for chunk in ("你", "好", "呀"):
                callbacks.on_chunk(chunk)
                current = self.driver.transcript.snapshot()[-1]
                observed.append((current.text, current.streaming, current.state))
            return "你好呀"

        reply = self.run_turn(agent)

        self.assertEqual(reply, "你好呀")
        self.assertEqual([item[0] for item in observed], ["你", "你好", "你好呀"])
        self.assertTrue(all(item[1] for item in observed), f"流式期间应为 streaming：{observed!r}")
        self.assertTrue(all(item[2] == "pending" for item in observed), observed)

        final = self.assistant()
        self.assertEqual(final.text, "你好呀", "应与最终回复一致（覆盖而不是再追加）")
        self.assertFalse(final.streaming)
        self.assertEqual(final.state, "done")
        self.assertEqual(final.copy_text, "你好呀")

    def test_assistant_message_is_preallocated_before_chunks(self) -> None:
        """chunk 到达前助手消息已存在（避免首块无处可写 / 顺序错乱）。"""
        seen: list[list[str]] = []

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            seen.append([item.role for item in self.driver.transcript.snapshot()])
            callbacks.on_chunk("x")
            return "x"

        self.run_turn(agent)
        self.assertEqual(seen[0][-1], "assistant", seen)
        self.assertEqual(seen[0][-2], "user", seen)

    def test_first_content_only_first_wins(self) -> None:
        """``on_first_content`` 只认第一次：工具后第二轮请求不重置 TTFT。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_first_content(time.perf_counter())
            callbacks.on_first_content(time.perf_counter() + 10.0)
            return "ok"

        self.run_turn(agent)
        usage = self.assistant().usage or {}
        self.assertIn("ttft_s", usage)
        self.assertLess(usage["ttft_s"], 5.0, f"TTFT 被第二轮首块覆盖：{usage}")

    def test_non_stream_fallback_keeps_ttft_empty(self) -> None:
        """整段兜底/非流式：只有一次成品 chunk，不伪造 TTFT。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_chunk("整段回复")
            return "整段回复"

        self.run_turn(agent)
        message = self.assistant()
        self.assertEqual(message.text, "整段回复")
        self.assertNotIn("ttft_s", message.usage or {}, "没有首块事件时不得写 TTFT")

    def test_missing_usage_stays_none(self) -> None:
        """流式网关不给 usage：input/output 保持 ``None``，不补 0。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_chunk("好")
            return "好"

        self.run_turn(agent)
        usage = self.assistant().usage or {}
        self.assertIsNone(usage.get("input"))
        self.assertIsNone(usage.get("output"))

    def test_busy_flag_covers_the_turn(self) -> None:
        """流式期间 busy=True（Editor spinner），结束清除。"""
        inside: dict[str, Any] = {}

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_chunk("半")
            inside["busy"] = self.driver.busy
            inside["state"] = str(self.driver.state or "")
            return "半"

        self.assertFalse(self.driver.busy)
        self.run_turn(agent)
        self.assertTrue(inside["busy"], "流式期间 busy 必须为真")
        self.assertIn(WORKING_LABEL, inside["state"], "Footer 状态行应显示 working")
        self.assertFalse(self.driver.busy, "结束后必须清除 busy")
        self.assertEqual(self.driver.state, "✓ done")

    def test_interrupt_converges_stream_and_reraises(self) -> None:
        """Ctrl+C：收敛流式占位（不再转圈）后原样上抛，busy 清除。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_chunk("半句")
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_turn(agent)

        self.assertFalse(self.driver.busy)
        message = self.assistant()
        self.assertFalse(message.streaming)
        self.assertEqual(message.state, "error")
        self.assertIn("半句", message.text)
        self.assertIn("已中断", message.text)

    def test_exception_discards_streaming_placeholder(self) -> None:
        """异常：去掉空占位消息，只留错误消息（不留空气泡）。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            raise RuntimeError("boom")

        self.run_turn(agent)
        assistants = [item for item in self.snapshot() if item.role == "assistant"]
        self.assertEqual(len(assistants), 1, assistants)
        self.assertEqual(assistants[0].state, "error")
        self.assertIn("这一轮处理失败", assistants[0].text)
        self.assertFalse(self.driver.busy)


class ToolStateTests(_StreamCase):
    """工具行：requested/start/ok/error/end 与观察者共用一行。"""

    def tool_rows(self) -> list[Any]:
        return [item for item in self.snapshot() if item.role == "tool"]

    def test_full_lifecycle_uses_single_row(self) -> None:
        """requested → start → tool_end → ok → end：始终只有一行，终态 done。"""
        callbacks = self.driver._stream_callbacks("assistant-id")
        observer = self.driver._tool_observer()

        callbacks.on_tool_state("bash", "requested")
        rows = self.tool_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].state, "pending")

        callbacks.on_tool_state("bash", "start")
        observer("tool_start", {"name": "bash", "params": {"command": "ls -la"}})
        self.assertEqual(len(self.tool_rows()), 1, "start 不能新增第二行")

        observer("tool_end", {"name": "bash", "result": {"ok": True, "message": "ok"}})
        callbacks.on_tool_state("bash", "ok")
        callbacks.on_tool_state("bash", "end")

        rows = self.tool_rows()
        self.assertEqual(len(rows), 1, f"一次工具调用只占一行：{rows!r}")
        self.assertEqual(rows[0].state, "done")
        self.assertEqual(rows[0].tool_calls[0]["result"], {"ok": True, "message": "ok"})

    def test_error_result_marks_row_error(self) -> None:
        """工具结果 ok=False：行终态为 error。"""
        callbacks = self.driver._stream_callbacks("assistant-id")
        observer = self.driver._tool_observer()
        callbacks.on_tool_state("add_todo", "requested")
        observer("tool_end", {"name": "add_todo", "result": {"ok": False, "message": "失败"}})
        callbacks.on_tool_state("add_todo", "error")
        callbacks.on_tool_state("add_todo", "end")

        rows = self.tool_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].state, "error")

    def test_requested_without_start_converges_on_end(self) -> None:
        """只收到 requested（被上限截断）：end 时自己收敛，不留 pending 行。"""
        callbacks = self.driver._stream_callbacks("assistant-id")
        callbacks.on_tool_state("bash", "requested")
        callbacks.on_tool_state("bash", "end")

        rows = self.tool_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].state, "done", "end 必须兜底收敛")
        self.assertEqual(self.driver._tool_rows, {})

    def test_pending_and_done_render_differently(self) -> None:
        """pending 行是 ⏳ 提示，done 行是 ✓ 摘要（单行）。"""
        callbacks = self.driver._stream_callbacks("assistant-id")
        callbacks.on_tool_state("bash", "requested")
        pending_lines = [line for line in self.driver.transcript.snapshot() if line.role == "tool"]
        pending_rendered = messages.chat_lines(pending_lines, 60, self.style)
        self.assertTrue(any("⏳" in fragments.strip_ansi(line) for line in pending_rendered))

        self.driver._tool_observer()(
            "tool_end", {"name": "bash", "result": {"ok": True, "message": "ok"}}
        )
        done_rendered = messages.chat_lines(self.tool_rows(), 60, self.style)
        self.assertEqual(len(done_rendered), 1, done_rendered)
        self.assertTrue(any("✓" in fragments.strip_ansi(line) for line in done_rendered))

    def test_turn_end_closes_leftover_rows(self) -> None:
        """整轮结束时把还挂着的工具行收敛（异常/截断不会永远转圈）。"""
        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            callbacks.on_tool_state("bash", "requested")
            return "done"

        self.run_turn(agent)
        rows = self.tool_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].state, "done", "收尾必须关闭 pending 工具行")


class SpinnerTests(unittest.TestCase):
    """L2.4：流式期间 Editor 顶边框嵌 ``⠋ working``，空闲时清除。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        from cli.l2layout import StaticScreenContent

        self.screen_cls = StaticScreenContent
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def build(self, busy: Any) -> Any:
        return self.completion.build_prompt_application(
            full_screen=True,
            screen=self.screen_cls(chat="hi"),
            size=(100, 30),
            busy=busy,
            input=self._pipe,
            output=self._output,
        )

    @staticmethod
    def texts(app: Any) -> list[str]:
        """收集所有 ``FormattedTextControl`` 的纯文本（片段或 str 都摊平）。"""
        from prompt_toolkit.layout.controls import (  # pyright: ignore[reportMissingImports]
            FormattedTextControl,
        )

        found: list[str] = []

        def flatten(value: Any) -> str:
            if isinstance(value, str):
                return value
            try:
                return "".join(text for _style, text in value)
            except (TypeError, ValueError):  # pragma: no cover - 非片段结构
                return ""

        def walk(node: Any) -> None:
            char = getattr(node, "char", None)
            if isinstance(char, str):
                found.append(char)
            content: Any = getattr(node, "content", None)
            if isinstance(content, FormattedTextControl):
                raw = content.text
                found.append(flatten(raw() if callable(raw) else raw))
            for child in getattr(node, "get_children", lambda: ())():
                walk(child)

        walk(app.layout.container)
        return found

    def test_working_label_shown_while_busy(self) -> None:
        """busy=True 时顶边框出现 ``⠋ working``，圆角边框字符不丢。"""
        app = self.build(lambda: True)
        joined = "\n".join(self.texts(app))
        self.assertIn(WORKING_LABEL, joined)
        chars = set(joined)
        for expected in "╭╮╰╯─│":
            self.assertIn(expected, chars, f"边框字符丢失：{expected}")

    def test_working_label_cleared_when_idle(self) -> None:
        """busy=False 时顶边框无 working 标签（结束后清除）。"""
        app = self.build(lambda: False)
        joined = "\n".join(self.texts(app))
        self.assertNotIn("working", joined)
        chars = set(joined)
        for expected in "╭╮╰╯─│":
            self.assertIn(expected, chars)

    def test_busy_provider_failure_is_tolerated(self) -> None:
        """busy 回调抛异常时按空闲处理（重绘不能因此崩）。"""
        def broken() -> bool:
            raise RuntimeError("state gone")

        app = self.build(broken)
        joined = "\n".join(self.texts(app))
        self.assertNotIn(WORKING_LABEL, joined)
