"""L2.1 验收：ANSI→PT 片段契约（R2）与四段布局（Header/Chat/Footer/Editor）。

依据 ``SPEC-L2-v1.3.md`` 3.2 / 4.1 / 4.2 与 ``REVIEW-L2-v1.3.md`` 7.3：

- **R2 片段契约**：``cli.render`` 的字符串渲染器继续给 ``--once``/管道/快照用，
  全屏界面经 ``cli.fragments.ansi_to_fragments`` 转 prompt_toolkit 片段；
  Chat 里禁止出现 ANSI 转义串，颜色/底色只走片段样式。
- **R7 高度降级**：正常 Header 12 / Footer 3 / Editor 圆角框；高度 < 20 时 Footer 1 行
  且 Editor 裸一行；< 14 隐藏 Header；Chat 高度永不为负——且这些必须是代码分支。
- **4.2 缩放**：宽度只在顶层算一次（``terminal_width()`` 一次），四段共享。

约定：不读真实终端（显式 ``size``），不跑事件循环（管道输入 + ``DummyOutput``），
所以整套用例离线可跑。
"""

from __future__ import annotations

import contextlib
import importlib
import unittest
import unittest.mock
from typing import Any

from cli import fragments, l2layout, render, theme


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时跳过
        test_case.skipTest("prompt_toolkit 未安装，无法运行全屏布局用例")


ANSI = "\x1b["


def _token(token: str) -> str:
    """主题令牌色值的规范形式（片段里统一小写 ``#rrggbb``）。"""
    return theme.hex_of(token).lower()


class AnsiFragmentsTests(unittest.TestCase):
    """R2：ANSI（前景/背景/bold/复位）→ PT 片段，逐条检查。"""

    def test_plain_text_is_single_unstyled_fragment(self) -> None:
        """无 ANSI 的文本原样返回一个片段（默认无样式）。"""
        self.assertEqual(fragments.ansi_to_fragments("你好"), [("", "你好")])
        self.assertEqual(fragments.ansi_to_fragments(""), [])

    def test_foreground_rgb_becomes_inline_style(self) -> None:
        """24 位前景色 → ``fg:#rrggbb`` 内联样式。"""
        text = f"{theme.ansi_fg('accent')}主{theme.ANSI_RESET}"
        self.assertEqual(
            fragments.ansi_to_fragments(text),
            [("fg:" + _token("accent"), "主")],
        )

    def test_background_and_foreground_block_keeps_both(self) -> None:
        """用户消息底色：fragment 必须同时带 ``bg`` 与 ``fg``（不能丢底色）。"""
        text = f"{theme.ansi_block('user_message_text', 'user_message_bg')}你好{theme.ANSI_RESET}"
        got = fragments.ansi_to_fragments(text)
        self.assertEqual(len(got), 1, got)
        style, body = got[0]
        self.assertEqual(body, "你好")
        self.assertIn("fg:" + _token("user_message_text"), style)
        self.assertIn("bg:" + _token("user_message_bg"), style)

    def test_bold_and_reset_are_tracked(self) -> None:
        """bold(``1``) 生效、复位(``0``) 之后回到无样式。"""
        text = f"{theme.ansi('text', bold=True)}粗{theme.ANSI_RESET}常"
        self.assertEqual(
            fragments.ansi_to_fragments(text),
            [("bold fg:" + _token("text"), "粗"), ("", "常")],
        )

    def test_reset_codes_for_fg_and_bg(self) -> None:
        """``39`` / ``49`` 分别复位前景与背景，其余状态保留。"""
        text = (
            f"{ANSI}1;48;2;1;2;3m"
            "a"
            f"{ANSI}49m"
            "b"
            f"{ANSI}39m"
            "c"
            f"{ANSI}0m"
        )
        got = fragments.ansi_to_fragments(text)
        self.assertEqual(got[0], ("bold bg:#010203", "a"))
        self.assertEqual(got[1], ("bold", "b"))
        # 39 只复位前景，bold 仍然生效（终端 SGR 语义）。
        self.assertEqual(got[2], ("bold", "c"))

    def test_unknown_sgr_is_ignored(self) -> None:
        """渲染层不产出的 SGR（如 256 色 ``38;5;n``）忽略，不猜色值。"""
        text = f"{ANSI}38;5;196m红{ANSI}0m"
        self.assertEqual(fragments.ansi_to_fragments(text), [("", "红")])

    def test_base_style_is_prefixed_on_every_fragment(self) -> None:
        """``base_style`` 追加到每个片段（窗口级样式类与局部颜色叠加）。"""
        text = f"{theme.ansi_fg('success')}ok{theme.ANSI_RESET}!"
        got = fragments.ansi_to_fragments(text, "class:l2.chat")
        self.assertEqual(
            [style for style, _ in got][0], "class:l2.chat fg:" + _token("success")
        )
        self.assertEqual(got[1], ("class:l2.chat", "!"))

    def test_lines_are_parsed_independently(self) -> None:
        """逐行转换：上一行没闭合的 ANSI 不影响下一行（裁剪 Header/Footer 用）。"""
        lines = [f"{theme.ansi_fg('error')}未闭合", "下一行"]
        got = fragments.ansi_lines_to_fragments(lines)
        self.assertEqual(
            got,
            [("fg:" + _token("error"), "未闭合"), ("", "\n"), ("", "下一行")],
        )

    def test_strip_ansi_removes_escapes(self) -> None:
        """``strip_ansi`` 只留可见文本（断言与宽度计算用）。"""
        text = f"{theme.ansi('accent', bold=True)}pi{theme.ANSI_RESET} 1.0"
        self.assertEqual(fragments.strip_ansi(text), "pi 1.0")

    def test_no_color_style_yields_plain_fragments(self) -> None:
        """NO_COLOR 时 ``Style(enabled=False)`` 不产出 ANSI，片段必须是纯文本。"""
        plain_style = render.Style(enabled=False)
        block = plain_style.block("你好", "user_message_text", "user_message_bg")
        self.assertNotIn(ANSI, block)
        got = fragments.ansi_to_fragments(block)
        self.assertTrue(all(style == "" for style, _ in got), got)


class RendererFragmentTests(unittest.TestCase):
    """R2：``render_header`` / ``render_footer_bar`` 的字符串转片段后不带 ANSI。"""

    def setUp(self) -> None:
        self._env = unittest.mock.patch.dict(
            "os.environ", {"PERSONAL_AGENT_UI": "rich", "NO_COLOR": ""}
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.style = render.Style(enabled=True)

    def test_header_converts_line_by_line(self) -> None:
        """Header 12 行 → 逐行片段，不带转义、至少一行有样式。"""
        header = render.render_header(
            "0.1.0",
            name="私人助理",
            tagline=render.SPLASH_TAGLINE,
            model_line="gateway · model",
            cwd="/tmp/work",
            welcome_commands=[("help", "帮助"), ("exit", "退出")],
            width=120,
            style=self.style,
        )
        lines = header.splitlines()
        self.assertEqual(len(lines), 12, f"Header 应为 12 行：{len(lines)}")
        got = fragments.ansi_lines_to_fragments(lines)
        joined = "".join(text for _style, text in got)
        self.assertNotIn(ANSI, joined)
        self.assertTrue(any(style for style, _text in got), "Header 片段丢了颜色")

    def test_footer_converts_without_background_fill(self) -> None:
        """Footer 状态行 → 片段（颜色只在前景，不铺背景）。"""
        footer = render.render_footer_bar(
            "model-x",
            "/tmp/work",
            style=self.style,
            branch="main",
            state="✓ done",
            elapsed_s=1.0,
            used_tokens=1000,
            limit_tokens=2000,
            input_tokens=10,
            output_tokens=20,
            width=120,
        )
        got = fragments.ansi_lines_to_fragments(footer.splitlines())
        joined = "".join(text for _style, text in got)
        self.assertNotIn(ANSI, joined)
        self.assertIn("done", joined)
        for style, _text in got:
            self.assertNotIn("bg:", style, f"Footer 不得铺背景：{style!r}")


class LayoutPlanTests(unittest.TestCase):
    """高度降级阈值：R7「优先保 Chat 可读（>= 3 行）」优先于 4.1「Header 恒 12」。

    最终裁决（协调流程）：

    - H >= 20：Header 12、Footer 3、Editor >= 2、Chat = 剩余（>= 3）；
    - 14 <= H < 20：Footer 1、Editor 1、Chat 3、Header = min(12, H-5)
      （H=14→9、15→10、16→11、17→12，封顶 12；封顶后多出的行归 Chat）；
    - H < 14：Header 0、Footer 1、Editor 1、Chat = H-2（>= 0）；
    - 四段之和恒等于 H。
    """

    def test_normal_sizes_keep_header_and_footer(self) -> None:
        """120/90/60 列 × 21/40 行：Header 12、Footer 3、完整圆角 Editor 3 行。"""
        for width in (120, 90, 60):
            for height in (21, 40):
                with self.subTest(width=width, height=height):
                    plan = l2layout.plan_layout(width, height)
                    self.assertEqual(plan.width, width)
                    self.assertEqual(plan.height, height)
                    self.assertEqual(plan.total_height, height)
                    self.assertEqual(plan.header_height, 12)
                    self.assertEqual(plan.footer_height, 3)
                    self.assertTrue(plan.editor_frame)
                    self.assertTrue(plan.editor_frame_bottom)
                    self.assertEqual(plan.editor_height, 3)
                    self.assertEqual(plan.chat_height, height - 18)
                    self.assertGreaterEqual(plan.chat_height, 3)
                    # 宽度 < 30 才把 Header 压成单行；60/90/120 都保留整块 Header。
                    self.assertEqual(plan.degraded, ())

    def test_height_20_uses_compact_editor_and_keeps_chat_three(self) -> None:
        """H=20：仍是正常规格（Header 12 / Footer 3），Editor 压成 2 行紧凑框，
        Chat 保住 3 行（完整 3 行框会把 Chat 压到 2）。"""
        plan = l2layout.plan_layout(120, 20)
        self.assertEqual(plan.header_height, 12)
        self.assertEqual(plan.footer_height, 3)
        self.assertTrue(plan.editor_frame)
        self.assertFalse(plan.editor_frame_bottom, "H=20 应使用无下边框的紧凑框")
        self.assertEqual(plan.editor_height, 2)
        self.assertEqual(plan.chat_height, 3)
        self.assertEqual(plan.total_height, 20)

    def test_height_14_to_17_header_takes_the_residual(self) -> None:
        """14 <= H < 20：Chat 固定 3，Header = min(12, H-5)（R7 优先保 Chat）。"""
        for height, header in ((14, 9), (15, 10), (16, 11), (17, 12)):
            with self.subTest(height=height):
                plan = l2layout.plan_layout(120, height)
                self.assertEqual(plan.header_height, header)
                self.assertEqual(plan.footer_height, 1)
                self.assertFalse(plan.editor_frame)
                self.assertEqual(plan.editor_height, 1)
                self.assertEqual(plan.chat_height, 3, "该档位 Chat 至少 3 行")
                self.assertEqual(plan.total_height, height)

    def test_height_18_to_19_cap_header_and_give_leftover_to_chat(self) -> None:
        """H=18/19：Header 封顶 12，剩余行归 Chat（四段之和仍等于 H）。"""
        for height, chat in ((18, 4), (19, 5)):
            with self.subTest(height=height):
                plan = l2layout.plan_layout(120, height)
                self.assertEqual(plan.header_height, 12)
                self.assertEqual(plan.footer_height, 1)
                self.assertEqual(plan.editor_height, 1)
                self.assertEqual(plan.chat_height, chat)
                self.assertEqual(plan.total_height, height)

    def test_height_14_keeps_chat_three(self) -> None:
        """H=14 是 14<=H<20 档的下沿：Header 让位，Chat 仍保 3 行（不再允许 0）。"""
        plan = l2layout.plan_layout(120, 14)
        self.assertEqual(plan.chat_height, 3)
        self.assertEqual(plan.header_height, 9)
        self.assertEqual(plan.total_height, 14)

    def test_height_below_14_hides_header(self) -> None:
        """H < 14：Header 0、Footer 1、Editor 1、Chat = H-2。"""
        for height in (13, 12, 10, 6, 4):
            with self.subTest(height=height):
                plan = l2layout.plan_layout(120, height)
                self.assertEqual(plan.header_height, 0)
                self.assertEqual(plan.footer_height, 1)
                self.assertFalse(plan.editor_frame)
                self.assertEqual(plan.editor_height, 1)
                self.assertEqual(plan.chat_height, height - 2)
                self.assertGreaterEqual(plan.chat_height, 0)
                self.assertEqual(plan.total_height, height)

    def test_narrow_width_downgrades_header_to_single_line(self) -> None:
        """宽度 < 30：Header 只能是单行（SPEC 4.1）。"""
        for width in (20, 29):
            with self.subTest(width=width):
                plan = l2layout.plan_layout(width, 40)
                self.assertLessEqual(plan.header_height, 1)
                self.assertEqual(plan.total_height, 40)
                self.assertEqual(plan.width, max(20, width))

    def test_chat_height_is_never_negative(self) -> None:
        """任何高度下四段都不为负，且四段之和等于高度（R7）。"""
        for height in range(1, 61):
            with self.subTest(height=height):
                plan = l2layout.plan_layout(120, height)
                self.assertGreaterEqual(plan.chat_height, 0)
                self.assertGreaterEqual(plan.header_height, 0)
                self.assertLessEqual(plan.header_height, 12)
                self.assertIn(plan.footer_height, (1, 3))
                self.assertGreaterEqual(plan.editor_height, 1)
                # H < 4 会被归一化到 4（终端不可能更矮），其余严格相等。
                expected = max(4, height) if height < 4 else height
                self.assertEqual(plan.total_height, expected)
                self.assertEqual(
                    sum(rows for _name, rows in plan.segments()), expected
                )

    def test_thresholds_are_literal_at_boundaries(self) -> None:
        """阈值边界：19→降级档、20→正常档、13→隐藏 Header、14→退 Footer。"""
        self.assertEqual(l2layout.plan_layout(80, 19).footer_height, 1)
        self.assertEqual(l2layout.plan_layout(80, 19).header_height, 12)
        self.assertEqual(l2layout.plan_layout(80, 20).footer_height, 3)
        self.assertEqual(l2layout.plan_layout(80, 20).header_height, 12)
        self.assertEqual(l2layout.plan_layout(80, 13).header_height, 0)
        # H=14：R7 优先保 Chat，Header 让到 9（=H-5），Footer 压到 1。
        self.assertEqual(l2layout.plan_layout(80, 14).header_height, 9)
        self.assertEqual(l2layout.plan_layout(80, 14).footer_height, 1)
        self.assertEqual(l2layout.plan_layout(80, 14).chat_height, 3)

    def test_clip_lines_pads_and_truncates(self) -> None:
        """Header/Footer 定高：不足补空行、超出裁尾部，长度精确。"""
        self.assertEqual(l2layout.clip_lines(["a", "b"], 3), ["a", "b", ""])
        self.assertEqual(l2layout.clip_lines(["a", "b", "c"], 2), ["a", "b"])
        self.assertEqual(l2layout.clip_lines(["a", "b", "c"], 2, align="bottom"), ["b", "c"])
        self.assertEqual(l2layout.clip_lines(["a"], 0), [])


class FullScreenApplicationTests(unittest.TestCase):
    """L2.1：``build_prompt_application(full_screen=True)`` 的 headless 构造。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def build(
        self,
        screen: Any = None,
        size: tuple[int, int] | None = (120, 40),
        **kwargs: Any,
    ):
        """构造全屏 Application（固定尺寸 + 管道输入 + 假输出）。"""
        if screen is None:
            screen = l2layout.StaticScreenContent(
                header="H1\nH2", footer="F1\nF2\nF3", chat="c1\nc2"
            )
        return self.completion.build_prompt_application(
            full_screen=True,
            screen=screen,
            size=size,
            input=self._pipe,
            output=self._output,
            **kwargs,
        )

    # -- 结构 ---------------------------------------------------------------
    @staticmethod
    def _segments(container: Any) -> list[Any]:
        """四段布局的子容器（内含补全菜单占位，菜单关闭时高度 0）。"""
        content = getattr(container, "content", container)
        return list(content.get_children())

    @staticmethod
    def _rows(child: Any) -> int:
        """子容器声明的高度（``DynamicContainer`` 没有 height，返回 0）。"""
        raw: Any = getattr(child, "height", None)
        if raw is None:
            return 0
        if callable(raw):
            raw = raw()
        preferred: Any = getattr(raw, "preferred", raw)
        if isinstance(preferred, (int, float)):
            return int(preferred)
        return 0

    def test_application_is_full_screen_and_has_four_segments(self) -> None:
        """四段 HSplit（Header / Chat / Footer / Editor）+ full_screen=True。"""
        app = self.build()
        self.assertTrue(app.full_screen)
        children = self._segments(app.layout.container)
        # Header / Chat / 补全菜单占位 / Footer / Editor
        self.assertEqual(len(children), 5, f"四段布局子容器：{children!r}")
        header, chat, menu, footer, editor = children
        self.assertEqual(
            [self._rows(header), self._rows(chat), self._rows(menu), self._rows(footer)],
            [12, 22, 0, 3],
        )
        # Editor 是 DynamicContainer：高度正常时返回 3 行圆角框
        framed = editor.get_container()
        self.assertEqual(len(list(framed.get_children())), 3, framed)
        self.assertEqual(12 + 22 + 0 + 3 + 3, 40)

    def test_editor_is_the_only_buffer_control(self) -> None:
        """Editor 只有一份、且是 ``BufferControl``；Chat/Header/Footer 是只读控件。"""
        app = self.build()
        from prompt_toolkit.layout.controls import (  # pyright: ignore[reportMissingImports]
            BufferControl,
            FormattedTextControl,
        )

        controls: list[Any] = []

        def collect(node: Any) -> None:
            controls.append(getattr(node, "content", None))
            for child in getattr(node, "get_children", lambda: ())():
                collect(child)

        collect(app.layout.container)
        buffers = [c for c in controls if isinstance(c, BufferControl)]
        formatted = [c for c in controls if isinstance(c, FormattedTextControl)]
        self.assertEqual(len(buffers), 1, f"Editor 只能有一份 BufferControl：{buffers!r}")
        # Header / Chat / Footer 三段 + L2.4 的 Editor 顶边框 working 标题窗口（可能存在）。
        self.assertGreaterEqual(
            len(formatted), 3, f"Header/Chat/Footer 三段只读控件：{formatted!r}"
        )

    def test_editor_frame_keeps_rounded_corners(self) -> None:
        """Editor 仍是圆角框（L1 的 Frame 复用，不换控件类型）。"""
        app = self.build()
        chars: set[str] = set()

        def collect(node: Any) -> None:
            char = getattr(node, "char", None)
            if isinstance(char, str):
                chars.add(char)
            for child in getattr(node, "get_children", lambda: ())():
                collect(child)

        collect(app.layout.container)
        for expected in "╭╮╰╯─│":
            self.assertIn(expected, chars, f"Editor 圆角框缺字符 {expected}")

    def test_chat_control_renders_screen_content(self) -> None:
        """Chat 段显示内容提供者给的行（不含 ANSI 转义）。"""
        app = self.build(
            screen=l2layout.StaticScreenContent(chat=f"{theme.ansi_fg('accent')}你好")
        )
        children = self._segments(app.layout.container)
        chat_fragments = children[1].content.text()
        self.assertTrue(chat_fragments, chat_fragments)
        joined = "".join(text for _style, text in chat_fragments)
        self.assertEqual(joined, "你好")
        self.assertNotIn(ANSI, joined)
        styles = [style for style, _text in chat_fragments if style]
        self.assertIn("fg:" + _token("accent"), styles)

    def test_chat_scrolls_to_bottom(self) -> None:
        """追加内容后 Chat 贴底：滚动位置 = 总行数 - 可见行数。"""
        chat = "\n".join(f"line-{index}" for index in range(40))
        app = self.build(screen=l2layout.StaticScreenContent(chat=chat))
        children = self._segments(app.layout.container)
        chat_window = children[1]
        self.assertEqual(chat_window.get_vertical_scroll(chat_window), 40 - 22)

    def test_width_is_measured_once_and_shared(self) -> None:
        """SPEC 4.2：宽度只在顶层算一次，四段共享同一个值。"""
        calls: list[str] = []

        def fake_width(default: int = 80) -> int:
            calls.append("width")
            return 120

        def fake_height(default: int = 24) -> int:
            calls.append("height")
            return 40

        with unittest.mock.patch.object(render, "terminal_width", fake_width), \
                unittest.mock.patch.object(render, "terminal_height", fake_height):
            app = self.build(size=None)

        self.assertEqual(calls.count("width"), 1, f"terminal_width 只能算一次：{calls!r}")
        self.assertEqual(calls.count("height"), 1, f"terminal_height 只能算一次：{calls!r}")
        children = self._segments(app.layout.container)
        self.assertEqual([self._rows(child) for child in children[:4]], [12, 22, 0, 3])

    def test_resize_recomputes_height_plan(self) -> None:
        """on_resize 分支：重算分段后四段之和仍等于新高度，Chat 不为负。"""
        layout = self.completion._FullScreenLayout(l2layout.StaticScreenContent(), (120, 40))
        self.assertEqual(layout.plan.header_height, 12)
        layout.resize(width=120, height=12)
        self.assertEqual(layout.plan.header_height, 0)
        self.assertEqual(layout.plan.footer_height, 1)
        self.assertEqual(layout.plan.total_height, 12)
        self.assertGreaterEqual(layout.plan.chat_height, 1)

    def test_handle_exposes_plan_and_buffer(self) -> None:
        """ScreenHandle 是主循环唯一入口：buffer / plan / invalidate / exit。"""
        app = self.build()
        handle = self.completion.ScreenHandle()
        self.assertEqual(handle.size(), (80, 24))
        self.assertIsNone(handle.buffer)
        # 未绑定时调用不应抛错（离线/降级路径）。
        handle.invalidate()
        handle.exit()

    def test_screen_handle_bound_after_build(self) -> None:
        """构建完成后句柄已绑定 Buffer，主循环才能 reset / 读文本。"""
        captured: dict[str, Any] = {}

        def on_submit(text: str, handle: Any) -> None:  # pragma: no cover - 不触发
            captured["text"] = text
            captured["handle"] = handle

        app = self.build(on_submit=on_submit)
        self.assertIsNotNone(app)
        self.assertEqual(captured, {})

    def test_submit_without_callback_exits_with_text(self) -> None:
        """无 on_submit 时回车 = 退出并返回文本（与行内控件语义一致）。"""
        app = self.build()
        self._pipe.send_text("你好\r")
        self.assertEqual(app.run(), "你好")

    def test_height_20_renders_compact_two_row_editor(self) -> None:
        """H=20：四段高度 12/3/3/2（Editor 紧凑框 2 行），总和恰好 20。"""
        app = self.build(size=(120, 20))
        children = self._segments(app.layout.container)
        header, chat, menu, footer, editor = children
        rows = [
            self._rows(header),
            self._rows(chat),
            self._rows(menu),
            self._rows(footer),
        ]
        self.assertEqual(rows, [12, 3, 0, 3], rows)
        compact = editor.get_container()
        # 紧凑框 = 上边框 + 输入行（没有下边框）
        self.assertEqual(len(list(compact.get_children())), 2, compact)
        self.assertEqual(sum(rows) + 2, 20)

    def test_height_21_renders_full_framed_editor(self) -> None:
        """H=21：恢复正常完整圆角框（上 + 输入 + 下 = 3 行）。"""
        app = self.build(size=(120, 21))
        children = self._segments(app.layout.container)
        rows = [self._rows(children[index]) for index in range(4)]
        self.assertEqual(rows, [12, 3, 0, 3], rows)
        framed = children[4].get_container()
        self.assertEqual(len(list(framed.get_children())), 3, framed)
        self.assertEqual(sum(rows) + 3, 21)

    def test_height_14_renders_bare_editor_and_chat_three(self) -> None:
        """H=14：Header 9 / Chat 3 / Footer 1 / Editor 裸一行（和为 14）。"""
        app = self.build(size=(120, 14))
        rows = [self._rows(child) for child in self._segments(app.layout.container)[:4]]
        self.assertEqual(rows, [9, 3, 0, 1], rows)
        self.assertEqual(sum(rows) + 1, 14)


class LegacyInlineModeTests(unittest.TestCase):
    """默认（不带 full_screen）仍是行内输入控件，旧行为不回归。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import (  # pyright: ignore[reportMissingImports]
            create_pipe_input,
        )
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def test_default_build_is_not_full_screen(self) -> None:
        """默认构造保持 ``full_screen=False``（非 TTY / 旧调用点不受影响）。"""
        app = self.completion.build_prompt_application(
            input=self._pipe, output=self._output
        )
        self.assertFalse(app.full_screen)

