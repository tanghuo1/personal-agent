"""L2.2 验收：消息模型（REVIEW R4）+ Chat 渲染（SPEC 5.2 / 3.4）。

覆盖：

- :class:`cli.messages.Message` 的 R4 全字段与默认值；
- :class:`cli.messages.Transcript` 的追加/更新/清空/快照语义（L2.3 加锁后 API 不变）；
- :func:`chat_lines`：用户整行蓝底 + 左右 1 空格 + 右下 ``[Copy]``、助手 Markdown、
  工具单行、消息间空 1 行；
- 全屏 Application 接消息模型后：Chat 片段不含 ANSI、宽度由布局统一给出、
  追加后滚到底；
- ``_ScreenRepl`` 主循环：每轮 user/assistant/tool 追加为 Message，Footer 状态更新，
  ``/exit`` 请求退出，失败路径产出错误消息。
"""

from __future__ import annotations

import contextlib
import importlib
import unittest
import unittest.mock
from typing import Any

from cli import fragments, l2layout, messages, render, theme


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时跳过
        test_case.skipTest("prompt_toolkit 未安装")


ANSI = "\x1b["


def _token(token: str) -> str:
    """主题令牌色值的规范形式（片段里统一小写 ``#rrggbb``）。"""
    return theme.hex_of(token).lower()


class MessageModelTests(unittest.TestCase):
    """REVIEW R4：字段齐全、默认值可用、复制文本可回落。"""

    R4_FIELDS = (
        "id",
        "role",
        "text",
        "state",
        "tool_name",
        "ts",
        "usage",
        "tool_calls",
        "model",
        "provider",
        "copy_text",
        "finish_reason",
        "error",
        "streaming",
    )

    def test_all_review_fields_exist_with_defaults(self) -> None:
        """R4 列出的字段全部存在，且不传参也能构造。"""
        message = messages.Message()
        for name in self.R4_FIELDS:
            self.assertTrue(hasattr(message, name), f"Message 缺字段 {name}")
        self.assertEqual(message.role, "user")
        self.assertEqual(message.state, "done")
        self.assertFalse(message.streaming)
        self.assertIsNone(message.usage)
        self.assertIsNone(message.tool_calls)

    def test_ids_are_unique(self) -> None:
        """默认 id 唯一（追加/去重/滚动定位依赖它）。"""
        first, second = messages.Message(), messages.Message()
        self.assertNotEqual(first.id, second.id)
        self.assertTrue(first.id)

    def test_copy_body_falls_back_to_text(self) -> None:
        """``copy_text`` 为空时回落到正文，避免复制 Markdown 标记。"""
        self.assertEqual(messages.Message(text="**粗**").copy_body, "**粗**")
        self.assertEqual(
            messages.Message(text="**粗**", copy_text="粗").copy_body, "粗"
        )

    def test_with_changes_returns_new_instance(self) -> None:
        """更新走新实例（旧对象不被就地改，渲染方看到的快照始终一致）。"""
        original = messages.Message(text="a")
        updated = original.with_changes(text="b", state="error")
        self.assertEqual(original.text, "a")
        self.assertEqual(updated.text, "b")
        self.assertEqual(updated.state, "error")
        self.assertEqual(updated.id, original.id)


class TranscriptTests(unittest.TestCase):
    """消息容器：唯一写入点，渲染方只拿快照副本。"""

    def test_append_update_clear_snapshot(self) -> None:
        transcript = messages.Transcript()
        first = transcript.append(messages.Message(role="user", text="hi"))
        transcript.append(messages.Message(role="assistant", text="hello"))
        self.assertEqual(len(transcript), 2)

        updated = transcript.update(first.id, state="error", error="boom")
        self.assertIsNotNone(updated)
        assert updated is not None  # 供类型检查收敛
        self.assertEqual(updated.state, "error")
        self.assertEqual(transcript.snapshot()[0].error, "boom")

        snapshot = transcript.snapshot()
        snapshot.clear()
        self.assertEqual(len(transcript), 2, "快照被清空不能影响容器")

        transcript.clear()
        self.assertEqual(len(transcript), 0)

    def test_update_unknown_id_returns_none(self) -> None:
        """未知 id 更新返回 ``None``（调用方据此决定追加新消息）。"""
        self.assertIsNone(messages.Transcript().update("nope", text="x"))

    def test_extend_returns_added(self) -> None:
        transcript = messages.Transcript()
        added = transcript.extend(
            [messages.Message(role="system", text="a"), messages.Message(text="b")]
        )
        self.assertEqual(len(added), 2)
        self.assertEqual(len(transcript), 2)


class ChatRenderTests(unittest.TestCase):
    """SPEC 5.2：用户蓝底整行 + [Copy]、助手 Markdown、工具单行、消息间空 1 行。"""

    def setUp(self) -> None:
        self.style = render.Style(enabled=True)

    def test_user_message_has_full_width_background_and_copy(self) -> None:
        """用户消息：整行 #213B49 底、左右 1 空格、右下 ``[Copy]``。"""
        lines = messages.chat_lines(
            [messages.Message(role="user", text="你好")], 40, self.style
        )
        self.assertGreaterEqual(len(lines), 2, lines)
        style, body = fragments.ansi_to_fragments(lines[0])[0]
        self.assertIn("bg:" + _token("user_message_bg"), style)
        self.assertTrue(body.startswith(" ") and body.endswith(" "), repr(body))
        self.assertEqual(
            render._text_width(body), 40, f"整行底色应铺满宽度：{body!r}"
        )
        copy_lines = fragments.strip_ansi(lines[-1])
        self.assertTrue(copy_lines.rstrip().endswith("[Copy]"), copy_lines)
        self.assertEqual(len(copy_lines), 40, "``[Copy]`` 行应右对齐到整行宽度")

    def test_messages_are_separated_by_one_blank_line(self) -> None:
        """消息之间空 1 行（不是 0 行、也不是 2 行）。"""
        lines = messages.chat_lines(
            [
                messages.Message(role="user", text="问"),
                messages.Message(role="assistant", text="答"),
            ],
            40,
            self.style,
        )
        blanks = [index for index, line in enumerate(lines) if not fragments.strip_ansi(line).strip()]
        self.assertEqual(len(blanks), 1, f"应只有 1 个空行：{lines!r}")
        self.assertEqual(fragments.strip_ansi(lines[blanks[0] + 1]).strip(), "答")

    def test_single_message_has_no_trailing_blank_line(self) -> None:
        """只有一条消息时不留尾随空行（Chat 贴底时更干净）。"""
        lines = messages.chat_lines(
            [messages.Message(role="assistant", text="只一条")], 40, self.style
        )
        self.assertTrue(lines[-1].strip(), lines)

    def test_assistant_uses_markdown_tokens(self) -> None:
        """助手 Markdown：行内代码走 ``md_code`` 令牌，正文不整体加粗。"""
        lines = messages.chat_lines(
            [messages.Message(role="assistant", text="看 `code` 与 **粗**")],
            40,
            self.style,
        )
        joined = fragments.strip_ansi("\n".join(lines))
        self.assertIn("看 `code` 与 **粗**", joined, "Markdown 字符不应被删掉")
        styles = [style for line in lines for style, _text in fragments.ansi_to_fragments(line)]
        self.assertIn("fg:" + _token("md_code"), styles)
        self.assertNotIn("bold", " ".join(styles), "助手正文不得整体加粗")

    def test_tool_message_is_single_line(self) -> None:
        """工具：单行摘要，不插成对话气泡（无用户蓝底）。"""
        message = messages.Message(
            role="tool",
            tool_name="bash",
            state="pending",
            tool_calls=[{"name": "bash", "params": {"command": "ls -la"}}],
        )
        lines = messages.chat_lines([message], 40, self.style)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("bash", fragments.strip_ansi(lines[0]))

    def test_tool_summary_omits_missing_duration(self) -> None:
        """工具摘要缺耗时/参数就省略，不填假数据。"""
        summary = messages.tool_summary(messages.Message(role="tool", tool_name="ls"))
        self.assertEqual(summary, "✓ ls")

    def test_error_message_shows_reason(self) -> None:
        """错误态：正文后追加错误行（``✗`` 前缀）。"""
        message = messages.Message(
            role="assistant", text="", state="error", error="网关超时"
        )
        lines = messages.chat_lines([message], 40, self.style)
        self.assertTrue(any("网关超时" in fragments.strip_ansi(line) for line in lines), lines)

    def test_chat_lines_are_width_bounded(self) -> None:
        """所有渲染行不超过给定宽度（中文按 2 列）。"""
        message = messages.Message(role="user", text="中文" * 40)
        for line in messages.chat_lines([message], 30, self.style):
            self.assertLessEqual(
                render._text_width(line), 30, f"超宽：{line!r}"
            )


class MessageScreenTests(unittest.TestCase):
    """ScreenContent 适配：Chat 读消息快照，Header/Footer 用同一宽度。"""

    def setUp(self) -> None:
        self.widths: list[tuple[str, int]] = []
        self.transcript = messages.Transcript([messages.Message(text="一")])
        self.screen = messages.MessageScreen(
            self.transcript,
            render.Style(enabled=False),
            header=lambda width: self.widths.append(("h", width)) or "HEADER",
            footer=lambda width: self.widths.append(("f", width)) or "FOOTER",
        )

    def test_header_footer_and_chat_share_width(self) -> None:
        """四段共享同一宽度（SPEC 4.2：宽度只在顶层算一次）。"""
        self.screen.header(120)
        self.screen.footer(120)
        self.screen.chat_lines(120)
        self.assertEqual(self.widths, [("h", 120), ("f", 120)])

    def test_chat_lines_read_transcript_snapshot(self) -> None:
        """Chat 行来自消息快照：追加后重进渲染即可见。"""
        before = self.screen.chat_lines(40)
        self.transcript.append(messages.Message(role="assistant", text="二"))
        after = self.screen.chat_lines(40)
        self.assertEqual(len(after), len(before) + 2, "新增助手消息 = 正文 1 行 + 空行 1 行")


class _FakeHandle:
    """ScreenHandle 的测试替身：记录 invalidate / exit 调用。"""

    def __init__(self) -> None:
        self.invalidations = 0
        self.exited = False
        self.exit_result: Any = None

    def invalidate(self) -> None:
        self.invalidations += 1

    def exit(self, result: Any = None) -> None:
        self.exited = True
        self.exit_result = result


class ScreenReplTests(unittest.TestCase):
    """主循环：每轮 user/assistant/tool 追加为 Message（仍非流式）。"""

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

    def test_turn_appends_user_and_assistant_messages(self) -> None:
        """一轮：先追加用户消息，再追加助手消息，并刷新 Footer 状态。"""
        with unittest.mock.patch.object(
            self.app_module, "run_agent", return_value="收到。"
        ), unittest.mock.patch.object(
            self.app_module, "_usage_snapshot", return_value={}
        ):
            self.driver.on_submit("你好", self.handle)

        snapshot = self.driver.transcript.snapshot()
        roles = [message.role for message in snapshot]
        self.assertEqual(roles, ["system", "user", "assistant"], roles)
        self.assertEqual(snapshot[1].text, "你好")
        self.assertEqual(snapshot[2].text, "收到。")
        self.assertEqual(snapshot[2].state, "done")
        self.assertEqual(self.driver.state, "✓ done")
        self.assertIsNotNone(self.driver.elapsed_s)
        self.assertGreater(self.handle.invalidations, 0, "状态变化后必须请求重绘")

    def test_tool_events_become_tool_messages(self) -> None:
        """工具开始/结束 → 同一条工具消息从 pending 更新为 done（单行）。"""
        captured: dict[str, Any] = {}

        def fake_round(
            text: str,
            session: Any,
            style: Any,
            *,
            observer: Any = None,
            callbacks: Any = None,
            approval_handler: Any = None,
        ) -> str:
            del approval_handler
            captured["observer"] = observer
            observer("tool_start", {"name": "bash", "params": {"command": "ls"}})
            observer("tool_end", {"name": "bash", "result": {"ok": True, "message": "ok"}})
            return "完成"

        with unittest.mock.patch.object(
            self.app_module, "_run_round", side_effect=fake_round
        ), unittest.mock.patch.object(
            self.app_module, "_usage_snapshot", return_value={}
        ):
            self.driver.on_submit("跑一下", self.handle)

        tools = [m for m in self.driver.transcript.snapshot() if m.role == "tool"]
        self.assertEqual(len(tools), 1, f"工具事件应更新同一条消息：{tools!r}")
        self.assertEqual(tools[0].tool_name, "bash")
        self.assertEqual(tools[0].state, "done")
        self.assertTrue(tools[0].tool_calls)

    def test_failure_reply_marks_error_state(self) -> None:
        """内核兜底失败提示 → 助手消息 state=error，Footer 显示 ✗ error。"""
        from agent import llm

        with unittest.mock.patch.object(
            self.app_module, "run_agent", return_value=llm.TIMEOUT_ERROR_MESSAGE
        ), unittest.mock.patch.object(
            self.app_module, "_usage_snapshot", return_value={}
        ):
            self.driver.on_submit("hello", self.handle)

        last = self.driver.transcript.snapshot()[-1]
        self.assertEqual(last.role, "assistant")
        self.assertEqual(last.state, "error")
        self.assertEqual(self.driver.state, "✗ error")

    def test_exception_in_round_appends_error_message(self) -> None:
        """抛异常不拆界面：追加错误消息并保持可继续输入。"""
        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=RuntimeError("boom")
        ), unittest.mock.patch.object(
            self.app_module, "_usage_snapshot", return_value={}
        ):
            self.driver.on_submit("你好", self.handle)

        last = self.driver.transcript.snapshot()[-1]
        self.assertEqual(last.state, "error")
        self.assertIn("这一轮处理失败", last.text)
        self.assertEqual(self.driver.state, "✗ error")

    def test_exit_command_requests_application_exit(self) -> None:
        """``/exit`` → 请求退出 Application（不抛异常）。"""
        self.driver.on_submit("/exit", self.handle)
        self.assertTrue(self.handle.exited)

    def test_blank_input_does_not_append_message(self) -> None:
        """空输入只重绘，不产生消息。"""
        before = len(self.driver.transcript)
        self.driver.on_submit("   ", self.handle)
        self.assertEqual(len(self.driver.transcript), before)

    def test_slash_command_output_becomes_system_message(self) -> None:
        """斜杠命令输出进 Chat（system 消息），不进入用户消息流。"""
        with unittest.mock.patch.object(
            self.app_module.command_module,
            "dispatch",
            return_value=self.app_module.command_module.CommandOutcome(output="帮助文本"),
        ):
            self.driver.on_submit("/help", self.handle)

        snapshot = self.driver.transcript.snapshot()
        self.assertEqual(snapshot[-1].role, "system")
        self.assertEqual(snapshot[-1].text, "帮助文本")


class FullScreenChatIntegrationTests(unittest.TestCase):
    """全屏 Application + 消息模型：Chat 片段无 ANSI、宽度统一、追加后滚底。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def _collect_controls(self, app: Any) -> list[Any]:
        from prompt_toolkit.layout.controls import (  # pyright: ignore[reportMissingImports]
            FormattedTextControl,
        )

        found: list[Any] = []

        def walk(node: Any) -> None:
            content = getattr(node, "content", None)
            if isinstance(content, FormattedTextControl):
                found.append(content)
            for child in getattr(node, "get_children", lambda: ())():
                walk(child)

        walk(app.layout.container)
        return found

    def test_chat_fragments_have_no_ansi_and_share_width(self) -> None:
        """Chat 片段不含 ANSI；四段收到同一个宽度。"""
        transcript = messages.Transcript(
            [messages.Message(role="user", text="问"), messages.Message(role="assistant", text="答")]
        )
        widths: list[int] = []

        def header(width: int) -> str:
            widths.append(width)
            return "H"

        def footer(width: int) -> str:
            widths.append(width)
            return "F"

        screen = messages.MessageScreen(
            transcript, render.Style(enabled=True), header=header, footer=footer
        )
        app = self.completion.build_prompt_application(
            full_screen=True,
            screen=screen,
            size=(90, 30),
            input=self._pipe,
            output=self._output,
        )
        controls = self._collect_controls(app)
        # 额外可能多出 Editor 顶边框的 working 标题控件（L2.4），前三段顺序不变。
        self.assertGreaterEqual(len(controls), 3, controls)
        # 三段内容的取数出口都吃布局层给的同一宽度（按钮不各自调 terminal_width）。
        header_fragments = controls[0].text()
        chat_fragments_list = controls[1].text()
        footer_fragments = controls[2].text()
        joined = "".join(text for _style, text in chat_fragments_list)
        self.assertNotIn(ANSI, joined)
        self.assertIn("问", joined)
        self.assertIn("答", joined)
        header_text = "".join(text for _s, text in header_fragments)
        footer_text = "".join(text for _s, text in footer_fragments)
        self.assertEqual(header_text.splitlines()[0], "H")
        self.assertEqual(footer_text.splitlines()[0], "F")
        self.assertEqual(widths, [90, 90], f"Header/Footer 宽度必须与布局一致：{widths}")

    def test_chat_scrolls_to_bottom_after_append(self) -> None:
        """追加消息后 Chat 贴底（滚动位置 = 行数 - 可见行数）。"""
        transcript = messages.Transcript()
        screen = messages.MessageScreen(transcript, render.Style(enabled=False))
        app = self.completion.build_prompt_application(
            full_screen=True,
            screen=screen,
            size=(90, 30),
            input=self._pipe,
            output=self._output,
        )
        content = getattr(app.layout.container, "content", app.layout.container)
        children = list(content.get_children())
        chat_window = children[1]
        before = chat_window.get_vertical_scroll(chat_window)
        transcript.extend(
            [messages.Message(role="assistant", text=f"第{i}行") for i in range(20)]
        )
        after = chat_window.get_vertical_scroll(chat_window)
        self.assertGreater(after, before)
        plan = l2layout.plan_layout(90, 30)
        self.assertEqual(after, len(screen.chat_lines(90)) - plan.chat_height)


class NonInteractiveModeUnchangedTests(unittest.TestCase):
    """一次性 / 非 TTY：仍走裸 input() 与打印路径，不画全屏。"""

    def test_interactive_disabled_under_unittest(self) -> None:
        """单测环境下 ``_interactive_input_enabled()`` 为 False（走 L1 打印路径）。"""
        app_module = importlib.import_module("cli.app")
        self.assertFalse(app_module._interactive_input_enabled())
