"""L2 验收第 4 条：补全 / 历史 / Ctrl+C / Ctrl+D 在全屏模式保留。

依据 SPEC-UI-replica-v3 第 15 节 L2 清单第 4 条与 SPEC-L2-v1.3 5.4：

- Editor 仍是可编辑 ``BufferControl``，带 ``CommandCompleter`` 与 ``InMemoryHistory``；
- 补全菜单（``CompletionsMenu``）在全屏布局内（Footer 上方的预留行段），
  输入 ``/`` 时能看到候选；
- ``Ctrl+D``（空输入）退出 = ``EOFError``；``Ctrl+C`` 中断 = ``KeyboardInterrupt``，
  与行内模式语义一致；
- 历史：提交过的文本进 ``Buffer.history``，↑ 可回溯（这里直接断言历史条目）。
"""

from __future__ import annotations

import contextlib
import importlib
import unittest
import unittest.mock
from typing import Any

from cli import l2layout, messages, render


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover
        test_case.skipTest("prompt_toolkit 未安装")


class FullScreenKeysTests(unittest.TestCase):
    """全屏 Application 的键位与补全/历史保留。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def build(self) -> Any:
        return self.completion.build_prompt_application(
            full_screen=True,
            screen=l2layout.StaticScreenContent(chat="hi"),
            size=(100, 30),
            input=self._pipe,
            output=self._output,
        )

    def buffer_of(self, app: Any) -> Any:
        """从布局里取唯一的可编辑 Buffer。"""
        from prompt_toolkit.layout.controls import (  # pyright: ignore[reportMissingImports]
            BufferControl,
        )

        found: list[Any] = []

        def walk(node: Any) -> None:
            content: Any = getattr(node, "content", None)
            if isinstance(content, BufferControl):
                found.append(content.buffer)
            for child in getattr(node, "get_children", lambda: ())():
                walk(child)

        walk(app.layout.container)
        self.assertEqual(len(found), 1, f"应当只有一个编辑器 Buffer：{found!r}")
        return found[0]

    def test_editor_keeps_completer_and_history(self) -> None:
        """全屏模式下 Buffer 仍有斜杠补全器与历史。"""
        buffer = self.buffer_of(self.build())
        self.assertIsNotNone(buffer.completer, "全屏 Editor 丢了补全器")
        self.assertIsNotNone(buffer.history, "全屏 Editor 丢了历史")

    def test_completion_menu_is_part_of_the_layout(self) -> None:
        """补全菜单在全屏布局里（不是丢掉的浮层），且带候选来源。"""
        from prompt_toolkit.layout.menus import (  # pyright: ignore[reportMissingImports]
            CompletionsMenu,
        )

        app = self.build()
        menus: list[Any] = []

        def walk(node: Any) -> None:
            if isinstance(node, CompletionsMenu):
                menus.append(node)
            for child in getattr(node, "get_children", lambda: ())():
                walk(child)

        walk(app.layout.container)
        self.assertEqual(len(menus), 1, f"全屏布局缺补全菜单：{menus!r}")

    def test_slash_input_produces_completions(self) -> None:
        """输入 ``/`` 时补全器给出候选（离线，不启动事件循环）。"""
        buffer = self.buffer_of(self.build())
        document = buffer.document.__class__("/", cursor_position=1)
        completions = list(buffer.completer.get_completions(document, None))
        self.assertTrue(completions, "输入 / 没有补全候选")
        self.assertTrue(
            any(item.text.startswith("/") or item.text for item in completions),
            completions,
        )

    def test_ctrl_d_exits_with_eof(self) -> None:
        """Ctrl+D（空输入）→ EOFError，与裸 input() 语义一致。"""
        app = self.build()
        self._pipe.send_text("\x04")
        with self.assertRaises(EOFError):
            app.run()

    def test_ctrl_c_raises_keyboard_interrupt(self) -> None:
        """Ctrl+C → KeyboardInterrupt（上层 REPL 捕获后退出）。"""
        app = self.build()
        self._pipe.send_text("\x03")
        with self.assertRaises(KeyboardInterrupt):
            app.run()

    def test_submitted_text_enters_history(self) -> None:
        """提交过的文本进历史（↑ 可回溯）。"""
        captured: dict[str, Any] = {}
        buffer_holder: dict[str, Any] = {}

        def on_submit(text: str, handle: Any) -> None:
            captured["text"] = text
            buffer_holder["buffer"] = handle.buffer
            handle.exit()

        app = self.completion.build_prompt_application(
            full_screen=True,
            screen=l2layout.StaticScreenContent(chat="hi"),
            size=(100, 30),
            input=self._pipe,
            output=self._output,
            on_submit=on_submit,
        )
        self._pipe.send_text("你好\r")
        # on_submit 里主动 handle.exit()，app.run() 正常返回（不抛异常）。
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            app.run()

        self.assertEqual(captured.get("text"), "你好")
        buffer: Any = buffer_holder.get("buffer")
        self.assertIsNotNone(buffer)
        history: Any = getattr(buffer, "history", None)
        self.assertIsNotNone(history, "全屏 Editor 未记录历史")
        strings = [str(item) for item in history.get_strings()]
        self.assertIn("你好", strings, f"历史未记录提交文本：{strings!r}")


class ScreenReplKeySemanticsTests(unittest.TestCase):
    """``_ScreenRepl`` 的退出/中断语义（与 Application 键位对接）。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )

    def test_exit_command_requests_exit(self) -> None:
        driver = self.app_module._ScreenRepl(self.style, self.session, self.ctx)

        class _Handle:
            exited = False

            def invalidate(self) -> None:
                pass

            def exit(self, result: Any = None) -> None:
                self.exited = True

        handle = _Handle()
        driver.on_submit("/exit", handle)
        self.assertTrue(handle.exited)

    def test_ctrl_c_during_turn_propagates(self) -> None:
        """流式期间 Ctrl+C（KeyboardInterrupt）原样上抛，不被吞掉。"""
        driver = self.app_module._ScreenRepl(self.style, self.session, self.ctx)

        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=KeyboardInterrupt
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            with self.assertRaises(KeyboardInterrupt):
                driver.run_turn("你好")

    def test_no_color_chat_has_zero_ansi(self) -> None:
        """NO_COLOR（Style 关闭）时 Chat 片段里没有任何 ANSI。"""
        style = render.Style(enabled=False)
        lines = messages.chat_lines(
            [
                messages.Message(role="user", text="你好"),
                messages.Message(role="assistant", text="收到"),
            ],
            60,
            style,
        )
        for line in lines:
            self.assertNotIn("\x1b[", line, f"关闭颜色时仍有 ANSI：{line!r}")
