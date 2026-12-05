"""W2-A 收尾验收：``on_reasoning`` → ``Message.thinking`` 的最后一根线。

覆盖（本轮任务 1–4）：

1. 流式 ``run_agent`` 的 ``on_reasoning`` 增量真的写进当前 assistant 消息的
   ``Message.thinking``（分片累积、无数据保持空串）；
2. ``thinking_level`` 取自 ``Settings.thinking_level``（空串 → ``None``，异常 →
   ``None``，不猜级别）；
3. 展示策略：``SHOW_THINKING=1`` 显示原文；=0（且 debug 关）或 ``thinking_off``
   只留一行 ``…thinking…`` 摘要；
4. 鼠标 Copy：``cli.app`` 直接用 ``MessageScreen``（不注入 copier）时，全屏 Chat
   控件的点击能走到剪贴板（headless 用 monkeypatch 记录）并显示「已复制」。

全部 headless：内核用假 agent 驱动，剪贴板用替身，无终端依赖。
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import os
import unittest
import unittest.mock
from typing import Any

from cli import fragments, messages, render

REASONING = "先确认需求再回答"


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时跳过
        test_case.skipTest("prompt_toolkit 未安装")


def _plain(text: str) -> str:
    return fragments.strip_ansi(str(text))


class _FakeHandle:
    """``ScreenHandle`` 替身：只记录刷新/退出（不碰 PT 控件）。"""

    def __init__(self) -> None:
        self.invalidations = 0
        self.exited = False

    def invalidate(self) -> None:
        self.invalidations += 1

    def exit(self, result: Any = None) -> None:
        del result
        self.exited = True


class _DriverCase(unittest.TestCase):
    """公共装置：同步 ``_ScreenRepl``（无后台线程）+ 假内核 + 假 handle。"""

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

    def assistant(self) -> Any:
        for message in reversed(self.snapshot()):
            if message.role == "assistant":
                return message
        raise AssertionError(f"没有助手消息：{self.snapshot()!r}")

    def run_turn(self, agent: Any, text: str = "你好") -> str | None:
        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=agent
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            return self.driver.run_turn(text)

    def settings_with(self, **overrides: Any) -> Any:
        """按真实 Settings 复制一份（只改给定字段），供 config 层替身用。"""
        from agent import config

        return dataclasses.replace(config.get_settings(), **overrides)

    @contextlib.contextmanager
    def patched_settings(self, **overrides: Any):
        """把 ``agent.config.get_settings`` 换成只改几个字段的副本。"""
        settings = self.settings_with(**overrides)
        with unittest.mock.patch.object(
            self.app_module.config, "get_settings", lambda: settings
        ):
            yield settings

    def reasoning_agent(self, record: list[str] | None = None) -> Any:
        """假内核：先发 3 段推理、再发正文，返回最终回复。"""

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del text, history
            self.assertIsNotNone(callbacks, "必须把回调注册表传进内核")
            self.assertIsNotNone(
                callbacks.on_reasoning, "回调注册表缺少 on_reasoning → 推理数据会丢"
            )
            for piece in ("先确认", "需求", "再回答"):
                callbacks.on_reasoning(piece)
                if record is not None:
                    record.append(self.assistant().thinking)
            callbacks.on_chunk("答案")
            return "答案"

        return agent


class ReasoningWiringTests(_DriverCase):
    """任务 1：``on_reasoning`` 增量 → ``Message.thinking``。"""

    def test_reasoning_chunks_accumulate_on_assistant_message(self) -> None:
        """分片推理累积进 ``thinking``；结束后仍保留。"""
        seen: list[str] = []
        self.run_turn(self.reasoning_agent(seen))

        self.assertEqual(seen, ["先确认", "先确认需求", "先确认需求再回答"], seen)
        final = self.assistant()
        self.assertEqual(final.thinking, "先确认需求再回答")
        self.assertEqual(final.text, "答案", "正文与推理互不覆盖")
        self.assertFalse(final.streaming)
        self.assertEqual(final.state, "done")

    def test_reasoning_without_data_leaves_thinking_empty(self) -> None:
        """内核不发推理时 ``thinking`` 保持空串（渲染端因此一行都不画）。"""

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del text, history
            callbacks.on_chunk("只有正文")
            return "只有正文"

        self.run_turn(agent)
        self.assertEqual(self.assistant().thinking, "")

    def test_empty_reasoning_fragment_is_ignored(self) -> None:
        """空分片不触发消息更新（不刷屏、不产生空行）。"""

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del text, history
            callbacks.on_reasoning("")
            callbacks.on_reasoning(None)  # type: ignore[arg-type]
            callbacks.on_reasoning("真推理")
            return "答案"

        self.run_turn(agent)
        self.assertEqual(self.assistant().thinking, "真推理")

    def test_reasoning_resets_between_turns(self) -> None:
        """下一轮从头累积，不会把上一轮的推理续在前一条消息上。"""
        self.run_turn(self.reasoning_agent())
        self.run_turn(self.reasoning_agent())

        assistants = [item for item in self.snapshot() if item.role == "assistant"]
        self.assertEqual(len(assistants), 2, assistants)
        self.assertEqual(assistants[0].thinking, "先确认需求再回答")
        self.assertEqual(assistants[1].thinking, "先确认需求再回答")


class ThinkingLevelWiringTests(_DriverCase):
    """任务 2：``thinking_level`` 取 ``Settings.thinking_level``（空/异常 → None）。"""

    def test_level_copied_from_settings(self) -> None:
        """``Settings.thinking_level='high'`` → 助手消息 ``thinking_level='high'``。"""
        with self.patched_settings(thinking_level="high"):
            self.run_turn(self.reasoning_agent())
        self.assertEqual(self.assistant().thinking_level, "high")

    def test_level_normalized_to_lowercase(self) -> None:
        """大小写/空白归一（``HIGH `` → ``high``）。"""
        with self.patched_settings(thinking_level=" HIGH "):
            self.run_turn(self.reasoning_agent())
        self.assertEqual(self.assistant().thinking_level, "high")

    def test_empty_level_becomes_none(self) -> None:
        """未知档位（空串）→ ``None``：渲染端不当作 ``off``、也不猜色。"""
        with self.patched_settings(thinking_level=""):
            self.run_turn(self.reasoning_agent())
        self.assertIsNone(self.assistant().thinking_level)

    def test_settings_failure_becomes_none(self) -> None:
        """配置读取异常 → ``None``（本轮照常完成，不抛）。"""
        from agent import config

        real = config.get_settings()

        class _BadLevel:
            """代理真实 Settings：只有 ``thinking_level`` 读时抛异常。"""

            def __getattr__(self, name: str) -> Any:
                if name == "thinking_level":
                    raise RuntimeError("config down")
                return getattr(real, name)

        with unittest.mock.patch.object(
            self.app_module.config, "get_settings", lambda: _BadLevel()
        ):
            self.run_turn(self.reasoning_agent())
        self.assertIsNone(self.assistant().thinking_level)
        self.assertEqual(self.assistant().text, "答案", "配置异常不能中断本轮")

    def test_helper_reads_level(self) -> None:
        """``_thinking_level()`` 直接行为：合法/空/异常三档。"""
        with self.patched_settings(thinking_level="max"):
            self.assertEqual(self.app_module._thinking_level(), "max")
        with self.patched_settings(thinking_level=""):
            self.assertIsNone(self.app_module._thinking_level())


class ThinkingDisplayPolicyTests(_DriverCase):
    """任务 2/3：``SHOW_THINKING`` / ``thinking_off`` 决定显示原文还是只留摘要。"""

    def _lines(self, message: Any, width: int = 60) -> str:
        return "\n".join(messages.chat_lines([message], width, self.style))

    def _message(self, **overrides: Any) -> messages.Message:
        base: dict[str, Any] = {
            "role": "assistant",
            "text": "答案",
            "thinking": REASONING,
            "thinking_level": "high",
        }
        base.update(overrides)
        return messages.Message(**base)

    def test_show_thinking_on_renders_raw_text(self) -> None:
        """``SHOW_THINKING=1``：推理原文可见（斜体 + 级别色由 render 层负责）。"""
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "1"}):
            self.assertTrue(messages.show_thinking_enabled())
            joined = self._lines(self._message())
        self.assertIn(REASONING, _plain(joined))
        self.assertNotIn(render.THINKING_SUMMARY_LABEL, _plain(joined))

    def test_show_thinking_off_renders_summary_only(self) -> None:
        """``SHOW_THINKING=0`` 且 debug 关：只留 ``…thinking…`` 摘要。"""
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "0"}), \
                unittest.mock.patch.object(render, "debug_enabled", lambda: False):
            self.assertFalse(messages.show_thinking_enabled())
            joined = self._lines(self._message())
        self.assertIn(render.THINKING_SUMMARY_LABEL, _plain(joined))
        self.assertNotIn(REASONING, _plain(joined))

    def test_thinking_off_hides_even_when_show_on(self) -> None:
        """``thinking_off`` 优先级最高：``SHOW_THINKING=1`` 也只留摘要。"""
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "1"}):
            joined = self._lines(self._message(thinking_level="off"))
        self.assertIn(render.THINKING_SUMMARY_LABEL, _plain(joined))
        self.assertNotIn(REASONING, _plain(joined))

    def test_unknown_level_is_not_treated_as_off(self) -> None:
        """``thinking_level=None``（未知）不是 ``off``：``SHOW_THINKING=1`` 时照常显示。"""
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "1"}):
            joined = self._lines(self._message(thinking_level=None))
        self.assertIn(REASONING, _plain(joined))

    def test_debug_toggle_still_opens_raw_text(self) -> None:
        """``SHOW_THINKING`` 关但 debug 开：保留 L3 的调试可见性。"""
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "0"}), \
                unittest.mock.patch.object(render, "debug_enabled", lambda: True):
            joined = self._lines(self._message())
        self.assertIn(REASONING, _plain(joined))

    def test_policy_helper_direct(self) -> None:
        """``thinking_hidden`` 的显式参数口径（测试可注入，不读环境）。"""
        self.assertTrue(messages.thinking_hidden("off", show=True))
        self.assertTrue(messages.thinking_hidden("high", show=False, debug=False))
        self.assertFalse(messages.thinking_hidden("high", show=False, debug=True))
        self.assertFalse(messages.thinking_hidden("high", show=True, debug=False))
        self.assertFalse(messages.thinking_hidden(None, show=True, debug=False))

    def test_end_to_end_turn_then_render(self) -> None:
        """整轮：假推理 → 消息模型 → Chat 行（开关两档各断言一次）。"""
        self.run_turn(self.reasoning_agent())
        assistant = self.assistant()
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "1"}), \
                unittest.mock.patch.object(render, "debug_enabled", lambda: False):
            shown = _plain("\n".join(messages.chat_lines([assistant], 60, self.style)))
        with unittest.mock.patch.dict(os.environ, {"SHOW_THINKING": "0"}), \
                unittest.mock.patch.object(render, "debug_enabled", lambda: False):
            hidden = _plain("\n".join(messages.chat_lines([assistant], 60, self.style)))
        self.assertIn("先确认需求再回答", shown)
        self.assertIn(render.THINKING_SUMMARY_LABEL, hidden)
        self.assertNotIn("先确认需求再回答", hidden)


class MouseCopyAppWiringTests(_DriverCase):
    """任务 3：``cli.app`` 造的 ``MessageScreen``（不注入 copier）点击能复制。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        super().setUp()
        from prompt_toolkit.data_structures import Point  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.mouse_events import (  # pyright: ignore[reportMissingImports]
            MouseButton,
            MouseEvent,
            MouseEventType,
        )
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.Point = Point
        self.MouseEvent = MouseEvent
        self.MouseButton = MouseButton
        self.MouseEventType = MouseEventType
        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()
        # 与 cli/app.py 的 _run_repl_screen 同一套构造（只给 header/footer，
        # 不注入 copier：走真实的 cli.clipboard.copy_text）。
        self.screen = messages.MessageScreen(
            self.driver.transcript,
            self.style,
            header=self.driver.header,
            footer=self.driver.footer,
        )
        self.app = self.completion.build_prompt_application(
            full_screen=True,
            screen=self.screen,
            on_submit=self.driver.on_submit,
            placeholder="输入",
            busy=lambda: self.driver.busy,
            size=(90, 30),
            input=self._pipe,
            output=self._output,
        )
        content = getattr(self.app.layout.container, "content", self.app.layout.container)
        self.chat_window = list(content.get_children())[1]
        self.control = self.chat_window.content
        self.width = self.completion._FullScreenLayout(self.screen, (90, 30)).chat_width

    def _click(self, row: int) -> Any:
        return self.control.mouse_handler(
            self.MouseEvent(
                position=self.Point(x=1, y=row),
                event_type=self.MouseEventType.MOUSE_UP,
                button=self.MouseButton.LEFT,
                modifiers=frozenset(),
            )
        )

    def test_chat_control_has_click_zones(self) -> None:
        """App 造出来的 Chat 控件是带行级动作的 ``_ChatTextControl``。"""
        self.assertIsInstance(self.control, self.completion._ChatTextControl)
        self.assertIsNotNone(self.control._action_at, "Chat 控件没接到行级动作查表")

    def test_click_user_copy_row_writes_clipboard_and_shows_status(self) -> None:
        """点用户消息 ``[Copy]``：剪贴板被写入，状态「已复制」出现在 Chat 行里。"""
        self.run_turn(self.reasoning_agent())
        copied: list[str] = []

        def fake_copy(text: str) -> bool:
            copied.append(text)
            return True

        rows = self.screen.chat_rows(self.width)
        user_rows = [
            index
            for index, (_line, action) in enumerate(rows)
            if action is not None
            and action.kind == messages.ACTION_COPY
            and action.text == "你好"
        ]
        self.assertTrue(user_rows, [(i, _plain(l)) for i, (l, a) in enumerate(rows) if a])

        with unittest.mock.patch.object(messages.clipboard, "copy_text", fake_copy):
            result = self._click(user_rows[0])

        self.assertIsNone(result, "命中动作后应返回 None（已处理）")
        self.assertEqual(copied, ["你好"], "点击没把用户原文送进剪贴板")
        self.assertEqual(self.screen.status, messages.COPY_OK_TEXT)
        later = [_plain(line) for line in self.screen.chat_lines(self.width)]
        self.assertTrue(any(messages.COPY_OK_TEXT in line for line in later), later)

    def test_click_code_block_head_copies_code(self) -> None:
        """点助手代码块标题行：复制代码原文（不含围栏）。"""

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del text, history
            callbacks.on_chunk("```py\nx = 1\n```")
            return "```py\nx = 1\n```"

        self.run_turn(agent)
        copied: list[str] = []
        rows = self.screen.chat_rows(self.width)
        head_rows = [
            index
            for index, (line, action) in enumerate(rows)
            if action is not None
            and action.kind == messages.ACTION_COPY
            and _plain(line).lstrip().startswith("╭")
        ]
        self.assertTrue(head_rows, "代码块标题行没有 Copy 区域")

        with unittest.mock.patch.object(
            messages.clipboard, "copy_text", lambda text: copied.append(text) or True
        ):
            self._click(head_rows[0])

        self.assertEqual(copied, ["x = 1"])

    def test_click_blank_row_is_harmless(self) -> None:
        """点非交互区域：返回 ``NotImplemented``，不写剪贴板、不抛异常。"""
        self.run_turn(self.reasoning_agent())
        rows = self.screen.chat_rows(self.width)
        blank = [index for index, (_line, action) in enumerate(rows) if action is None]
        self.assertTrue(blank)
        copied: list[str] = []
        with unittest.mock.patch.object(
            messages.clipboard, "copy_text", lambda text: copied.append(text) or True
        ):
            result = self._click(blank[0])
        self.assertIs(result, NotImplemented)
        self.assertEqual(copied, [])
        self.assertEqual(self.screen.status, "")

    def test_tool_row_click_toggles_card(self) -> None:
        """点工具行：展开卡片（说明 App 的 Chat 控件与折叠卡接线正常）。"""

        def agent(
            text: str,
            *,
            history: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del text, history
            callbacks.on_tool_state("bash", "requested")
            callbacks.on_tool_state("bash", "ok")
            return "done"

        self.run_turn(agent)
        rows = self.screen.chat_rows(self.width)
        tool_rows = [
            index
            for index, (_line, action) in enumerate(rows)
            if action is not None and action.kind == messages.ACTION_TOGGLE_TOOL
        ]
        self.assertTrue(tool_rows)
        self._click(tool_rows[0])
        tool = [item for item in self.snapshot() if item.role == "tool"][-1]
        self.assertTrue(tool.expanded, "点击没切换工具卡片展开态")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
