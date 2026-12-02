"""W2-A（L3 UI 细节）验收：剪贴板 / 鼠标 Copy / 折叠卡 / 代码块 Copy / spinner /
滚动条 / 窄屏截断 / thinking 渲染。

本文件只测 W2-A 负责的五个细节（SPEC-UI-replica-v3 3.5 / 6.3 / 6.4 / 12 / L3）：

1. ``cli.clipboard.copy_text``：Windows ``clip`` / macOS ``pbcopy`` / Linux
   ``xclip``+``wl-copy``，失败退 OSC52，全失败返回 ``False`` 且不抛异常；
2. 鼠标 Copy：用户消息 ``[Copy]`` 行、代码块标题行都能被点中，复制**纯文本**并
   短暂显示「已复制」；点到非交互区域不报错、不产生副作用；
3. 工具折叠卡：默认单行、点击展开（最多 6 行），展开状态存在 ``Message`` 上，
   重绘不丢；Ctrl+O 是等效的键盘入口；
4. 代码块 Copy：``╭─ lang ─── [Copy] ╮`` + 代码行 + ``╰──╯``，复制原文不含围栏；
5. spinner（10 帧 / 120ms / 工作线程 + ``call_soon_threadsafe``）、滚动条
   （内容不足自动隐藏）、窄屏截断（不切半个中文/emoji）、thinking 级别色。

全部 headless：子进程、时钟、剪贴板都注入替身；非 TTY 断言“零 ANSI”。
"""

from __future__ import annotations

import base64
import contextlib
import importlib
import time
import unittest
import unittest.mock
from typing import Any

from cli import clipboard, fragments, l2layout, messages, render, theme


def _require_prompt_toolkit(test_case: unittest.TestCase) -> None:
    try:
        importlib.import_module("prompt_toolkit")
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时跳过
        test_case.skipTest("prompt_toolkit 未安装")


ANSI = "\x1b["


def _plain(text: str) -> str:
    return fragments.strip_ansi(str(text))


def _token(token: str) -> str:
    """主题令牌色值的规范形式（片段里统一小写 ``#rrggbb``）。"""
    return theme.hex_of(token).lower()


# ---------------------------------------------------------------------------
# 1. 剪贴板
# ---------------------------------------------------------------------------
class ClipboardTests(unittest.TestCase):
    """``cli.clipboard``：后端顺序、无 shell、超时、OSC52 兜底、永不抛异常。"""

    def _run_recorder(self, returncode: int = 0, error: Exception | None = None):
        """``subprocess.run`` 替身：记录调用参数。"""
        calls: list[tuple[list[str], dict[str, Any]]] = []

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            calls.append((list(command), dict(kwargs)))
            if error is not None:
                raise error

            class _Completed:
                returncode = 0 if kwargs.get("input") else 1

            return _Completed()

        del returncode
        return calls, fake_run

    def test_windows_uses_clip_without_shell(self) -> None:
        """Windows 走 ``clip.exe``：argv 列表、无 shell、带超时、stdin 传字节。"""
        calls, fake_run = self._run_recorder()
        with unittest.mock.patch.object(clipboard, "_system", lambda: "win32"), \
                unittest.mock.patch.object(
                    clipboard.shutil, "which", lambda name: f"/usr/bin/{name}"
                ), \
                unittest.mock.patch.object(clipboard.subprocess, "run", fake_run):
            self.assertTrue(clipboard.copy_text("你好 clip"))

        self.assertEqual(len(calls), 1, calls)
        command, kwargs = calls[0]
        self.assertEqual(command[0], "clip")
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["timeout"], clipboard.TIMEOUT_S)
        self.assertIsInstance(kwargs["input"], bytes)
        # ``clip.exe`` 读控制台代码页：先用本地编码（cp936 等），编不出来再退。
        # 这里只断言正文真的进了 stdin（不规定具体编码）。
        ascii_view = kwargs["input"].decode("ascii", "ignore")
        self.assertIn("clip", ascii_view)
        self.assertTrue(kwargs["input"], "stdin 应有正文")

    def test_macos_uses_pbcopy_utf8(self) -> None:
        """macOS 走 ``pbcopy``，UTF-8 编码。"""
        calls, fake_run = self._run_recorder()
        with unittest.mock.patch.object(clipboard, "_system", lambda: "darwin"), \
                unittest.mock.patch.object(clipboard.shutil, "which", lambda name: name), \
                unittest.mock.patch.object(clipboard.subprocess, "run", fake_run):
            self.assertTrue(clipboard.copy_text("hi"))
        self.assertEqual(calls[0][0], ["pbcopy"])
        self.assertEqual(calls[0][1]["input"], b"hi")

    def test_linux_falls_back_to_wl_copy(self) -> None:
        """Linux：``xclip`` 失败（未安装）后尝试 ``wl-copy``。"""
        calls, fake_run = self._run_recorder()

        def which(name: str) -> str | None:
            return None if name == "xclip" else name

        with unittest.mock.patch.object(clipboard, "_system", lambda: "linux"), \
                unittest.mock.patch.object(clipboard.shutil, "which", which), \
                unittest.mock.patch.object(clipboard.subprocess, "run", fake_run):
            self.assertTrue(clipboard.copy_text("hi"))

        self.assertEqual([c[0] for c in calls], [["wl-copy"]])

    def test_xclip_selection_argv(self) -> None:
        """``xclip`` 必须带 ``-selection clipboard``（不是 PRIMARY）。"""
        calls, fake_run = self._run_recorder()
        with unittest.mock.patch.object(clipboard, "_system", lambda: "linux"), \
                unittest.mock.patch.object(clipboard.shutil, "which", lambda name: name), \
                unittest.mock.patch.object(clipboard.subprocess, "run", fake_run):
            clipboard.copy_text("hi")
        self.assertEqual(calls[0][0], ["xclip", "-selection", "clipboard"])

    def test_failure_falls_back_to_osc52(self) -> None:
        """子进程全失败 → OSC52 转义（base64 UTF-8）写 stdout，返回 ``True``。"""
        written: list[str] = []

        class _FakeStdout:
            def isatty(self) -> bool:
                return True

            def write(self, text: str) -> int:
                written.append(text)
                return len(text)

            def flush(self) -> None:
                pass

        with unittest.mock.patch.object(clipboard, "_system", lambda: "linux"), \
                unittest.mock.patch.object(clipboard.shutil, "which", lambda name: None), \
                unittest.mock.patch.object(clipboard.sys, "stdout", _FakeStdout()):
            self.assertTrue(clipboard.copy_text("复制我"))

        joined = "".join(written)
        self.assertTrue(joined.startswith(clipboard.OSC52_PREFIX), joined)
        payload = joined[len(clipboard.OSC52_PREFIX): -len(clipboard.OSC52_SUFFIX)]
        self.assertEqual(base64.b64decode(payload).decode("utf-8"), "复制我")

    def test_total_failure_returns_false_without_raising(self) -> None:
        """非 TTY + 无后端：返回 ``False``，不抛异常。"""
        class _NotTty:
            def isatty(self) -> bool:
                return False

            def write(self, text: str) -> int:  # pragma: no cover - 不应被调用
                raise AssertionError("非 TTY 不得写 OSC52")

        with unittest.mock.patch.object(clipboard, "_system", lambda: "linux"), \
                unittest.mock.patch.object(clipboard.shutil, "which", lambda name: None), \
                unittest.mock.patch.object(clipboard.sys, "stdout", _NotTty()):
            self.assertFalse(clipboard.copy_text("x"))

    def test_subprocess_errors_are_swallowed(self) -> None:
        """子进程超时 / 不存在都不外抛（回到 OSC52 / ``False``）。"""
        class _NotTty:
            def isatty(self) -> bool:
                return False

        for error in (
            FileNotFoundError("nope"),
            TimeoutError("慢"),
            OSError("炸"),
        ):
            with self.subTest(error=type(error).__name__), \
                    unittest.mock.patch.object(clipboard, "_system", lambda: "linux"), \
                    unittest.mock.patch.object(clipboard.shutil, "which", lambda name: name), \
                    unittest.mock.patch.object(
                        clipboard.subprocess, "run", unittest.mock.Mock(side_effect=error)
                    ), \
                    unittest.mock.patch.object(clipboard.sys, "stdout", _NotTty()):
                self.assertFalse(clipboard.copy_text("x"))

    def test_empty_text_is_not_copied(self) -> None:
        """空文本直接 ``False``（不占用剪贴板、不敲子进程）。"""
        run = unittest.mock.Mock()
        with unittest.mock.patch.object(clipboard.subprocess, "run", run):
            self.assertFalse(clipboard.copy_text(""))
            self.assertFalse(clipboard.copy_text(None))  # type: ignore[arg-type]
        run.assert_not_called()

    def test_probe_reports_candidates_and_availability(self) -> None:
        """探测结果给出候选命令与“已安装”子集（worker_done 取证用）。"""
        def which(name: str) -> str | None:
            return name if name == "wl-copy" else None

        with unittest.mock.patch.object(clipboard.shutil, "which", which):
            probe = clipboard.probe_backends("linux")
        self.assertEqual(probe["platform"], "linux")
        self.assertEqual(
            probe["candidates"],
            [["xclip", "-selection", "clipboard"], ["wl-copy"]],
        )
        self.assertEqual(probe["available"], [["wl-copy"]])


# ---------------------------------------------------------------------------
# 2. 鼠标 Copy / 折叠卡 / 代码块 Copy（消息层）
# ---------------------------------------------------------------------------
class _Recorder:
    """剪贴板替身：记录被复制的文本。"""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.copies: list[str] = []

    def __call__(self, text: str) -> bool:
        self.copies.append(text)
        return self.ok


class MouseCopyTests(unittest.TestCase):
    """用户消息 / 代码块的 ``[Copy]`` 行带 ``ACTION_COPY``；复制纯文本 + 状态提示。"""

    def setUp(self) -> None:
        self.style = render.Style(enabled=True)
        self.copier = _Recorder()
        self.transcript = messages.Transcript()
        self.now = [1000.0]
        self.screen = messages.MessageScreen(
            self.transcript,
            self.style,
            copier=self.copier,
            clock=lambda: self.now[0],
        )

    def _action_rows(self, width: int = 60) -> list[tuple[int, messages.ChatAction]]:
        rows = self.screen.chat_rows(width)
        return [
            (index, action)
            for index, (_line, action) in enumerate(rows)
            if action is not None
        ]

    def test_user_message_copy_row_copies_plain_text(self) -> None:
        """用户消息的 ``[Copy]`` 行复制 ``copy_text``（纯文本，非 Markdown）。"""
        self.transcript.append(
            messages.Message(role="user", text="**加粗**", copy_text="加粗")
        )
        hits = self._action_rows()
        self.assertEqual(len(hits), 1, hits)
        _index, action = hits[0]
        self.assertEqual(action.kind, messages.ACTION_COPY)
        self.assertEqual(action.text, "加粗")

        self.screen.apply_action(action)
        self.assertEqual(self.copier.copies, ["加粗"])
        self.assertEqual(self.screen.status, messages.COPY_OK_TEXT)

    def test_copy_failure_shows_failure_status(self) -> None:
        """剪贴板后端全失败 → 状态文案是失败提示（不抛异常）。"""
        self.screen = messages.MessageScreen(
            self.transcript, self.style, copier=_Recorder(ok=False)
        )
        self.transcript.append(messages.Message(role="user", text="hi"))
        _index, action = self._action_rows()[0]
        self.screen.apply_action(action)
        self.assertEqual(self.screen.status, messages.COPY_FAIL_TEXT)
        self.assertIn(messages.COPY_FAIL_TEXT, _plain("\n".join(self.screen.chat_lines(60))))

    def test_copier_exception_is_swallowed(self) -> None:
        """剪贴板实现抛异常也不能拆掉界面。"""
        def boom(_text: str) -> bool:
            raise RuntimeError("clipboard down")

        self.screen = messages.MessageScreen(self.transcript, self.style, copier=boom)
        self.transcript.append(messages.Message(role="user", text="hi"))
        _index, action = self._action_rows()[0]
        self.assertEqual(self.screen.apply_action(action), messages.COPY_FAIL_TEXT)

    def test_status_line_expires_after_ttl(self) -> None:
        """「已复制」只短暂显示：超过 TTL 后从 Chat 行里消失。"""
        self.transcript.append(messages.Message(role="user", text="hi"))
        _index, action = self._action_rows()[0]
        self.screen.apply_action(action)
        visible = [line for line in self.screen.chat_lines(60)]
        self.assertTrue(
            any(messages.COPY_OK_TEXT in _plain(line) for line in visible), visible
        )
        self.now[0] += messages.COPY_STATUS_TTL + 1.0
        visible_later = [_plain(line) for line in self.screen.chat_lines(60)]
        self.assertFalse(any(messages.COPY_OK_TEXT in line for line in visible_later))

    def test_code_block_head_copies_raw_code_without_fences(self) -> None:
        """代码块标题行复制代码原文（不含 ```围栏与语言名）。"""
        code = "def f(x):\n    return x + 1"
        self.transcript.append(
            messages.Message(
                role="assistant",
                text=f"说明：\n\n```python\n{code}\n```\n\n完。",
            )
        )
        rows = self.screen.chat_rows(60)
        heads = [
            (index, action)
            for index, (line, action) in enumerate(rows)
            if action is not None and "```" not in _plain(line)
        ]
        self.assertEqual(len(heads), 1, heads)
        index, action = heads[0]
        self.assertIn(render.COPY_LABEL, _plain(rows[index][0]))
        self.assertEqual(action.text, code)

        self.screen.apply_action(action)
        self.assertEqual(self.copier.copies, [code])

    def test_non_action_rows_have_no_action(self) -> None:
        """普通正文行不带点击语义（点上去什么也不做）。"""
        self.transcript.append(messages.Message(role="assistant", text="普通正文"))
        rows = self.screen.chat_rows(60)
        self.assertTrue(rows)
        self.assertTrue(all(action is None for _line, action in rows), rows)


class ToolCardTests(unittest.TestCase):
    """工具折叠卡片：默认单行、点击展开、状态在 ``Message`` 上、Ctrl+O 备用。"""

    def setUp(self) -> None:
        self.style = render.Style(enabled=True)
        self.transcript = messages.Transcript()
        self.screen = messages.MessageScreen(
            self.transcript, self.style, copier=_Recorder()
        )
        self.tool = self.transcript.append(
            messages.Message(
                role="tool",
                tool_name="bash",
                state="done",
                tool_calls=[
                    {
                        "name": "bash",
                        "params": {"command": "ls -la"},
                        "result": {"ok": True, "message": "共 3 个文件"},
                        "duration_s": 0.4,
                    }
                ],
            )
        )

    def test_collapsed_tool_row_is_single_line(self) -> None:
        """折叠态就是一行 ``✓ bash · ls -la · 0.4s``（带展开指示符）。"""
        rows = messages.chat_lines([self.tool], 60, self.style)
        self.assertEqual(len(rows), 1, rows)
        plain = _plain(rows[0])
        self.assertIn("✓ bash", plain)
        self.assertIn("ls -la", plain)
        self.assertIn("0.4s", plain)

    def test_click_toggles_expanded_state_on_message(self) -> None:
        """点击工具行切换 ``Message.expanded``，且重绘后仍保留（存在消息上）。"""
        rows = self.screen.chat_rows(60)
        action = rows[0][1]
        assert action is not None
        self.assertEqual(action.kind, messages.ACTION_TOGGLE_TOOL)

        self.screen.apply_action(action)
        self.assertTrue(self.transcript.snapshot()[0].expanded, "展开状态没写回消息")
        expanded = messages.chat_lines(self.transcript.snapshot(), 60, self.style)
        self.assertGreater(len(expanded), 1, expanded)
        self.assertIn(messages._TOOL_EXPANDED_MARK, _plain(expanded[0]))
        self.assertTrue(
            any("参数" in _plain(line) for line in expanded), expanded
        )
        self.assertTrue(
            any("共 3 个文件" in _plain(line) for line in expanded), expanded
        )

        # 再点一次收回单行。
        again = self.screen.chat_rows(60)[0][1]
        assert again is not None
        self.screen.apply_action(again)
        self.assertFalse(self.transcript.snapshot()[0].expanded)

    def test_expanded_card_is_capped_at_six_rows(self) -> None:
        """展开最多 6 行，超出以省略号收尾。"""
        tool = messages.Message(
            role="tool",
            tool_name="bash",
            state="done",
            expanded=True,
            tool_calls=[
                {
                    "name": "bash",
                    "params": {"command": "x" * 400},
                    "result": {"ok": True, "message": "y" * 400},
                }
            ],
        )
        rows = messages.message_rows(tool, 40, self.style)
        self.assertLessEqual(len(rows), messages.TOOL_EXPANDED_MAX_ROWS, rows)
        self.assertIn(messages.TOOL_ELLIPSIS, _plain(rows[-1][0]))

    def test_toggle_last_tool_keyboard_path(self) -> None:
        """Ctrl+O 的等效入口：切换最后一条工具卡片。"""
        other = self.transcript.append(
            messages.Message(role="tool", tool_name="read_text_file", state="done")
        )
        self.assertTrue(self.screen.toggle_last_tool())
        states = {message.id: message.expanded for message in self.transcript.snapshot()}
        self.assertTrue(states[other.id])
        self.assertFalse(states[self.tool.id], "只应切换最后一条工具行")

    def test_toggle_ignores_non_tool_messages(self) -> None:
        """非工具消息（助手/用户）不能被展开。"""
        assistant = self.transcript.append(
            messages.Message(role="assistant", text="正文")
        )
        self.assertFalse(self.screen.toggle_tool(assistant.id))
        self.assertFalse(self.transcript.snapshot()[-1].expanded)


# ---------------------------------------------------------------------------
# 3. 代码块渲染 + 窄屏截断
# ---------------------------------------------------------------------------
class CodeBlockRenderTests(unittest.TestCase):
    """``╭─ lang ─── [Copy] ╮`` 标题栏、边框色、原文解析、窄屏不切半个字符。"""

    def setUp(self) -> None:
        self.style = render.Style(enabled=True)

    def test_code_block_frame_uses_tokens(self) -> None:
        """代码块：``md_code_block`` 绿色代码 + ``md_code_block_border`` 边框。"""
        message = messages.Message(role="assistant", text="```ts\nlet a = 1\n```")
        lines = messages.chat_lines([message], 60, self.style)
        plain = [_plain(line) for line in lines]
        self.assertTrue(plain[0].startswith("╭"), plain)
        self.assertIn("ts", plain[0])
        self.assertIn(render.COPY_LABEL, plain[0])
        self.assertEqual(plain[1].strip(), "let a = 1")
        self.assertTrue(plain[-1].startswith("╰"), plain)

        styles = [
            style
            for line in lines
            for style, _text in fragments.ansi_to_fragments(line)
        ]
        joined = " ".join(styles)
        self.assertIn("fg:" + _token("md_code_block"), joined)
        self.assertIn("fg:" + _token("md_code_block_border"), joined)

    def test_split_markdown_blocks_recovers_code(self) -> None:
        """围栏解析：代码原文（不含围栏）与语言名可复原；未闭合也不丢内容。"""
        blocks = render.split_markdown_blocks(
            "前\n```python\nx = 1\n```\n后\n```js\nlet y\n"
        )
        self.assertEqual(
            [(block.kind, block.lang, block.body) for block in blocks],
            [
                ("text", "", "前"),
                ("code", "python", "x = 1"),
                ("text", "", "后"),
                ("code", "js", "let y"),
            ],
        )

    def test_head_keeps_copy_on_narrow_screen(self) -> None:
        """窄屏（<70）代码块头仍然给出 ``[Copy]``，且不超宽。"""
        for width in (70, 48, 30, 24, 12, 8, 6):
            with self.subTest(width=width):
                head = render.code_block_head("typescript", width=width, style=self.style)
                plain = _plain(head)
                self.assertIn(render.COPY_LABEL, plain, plain)
                self.assertLessEqual(render._text_width(plain), max(6, width), plain)

    def test_narrow_head_drops_lang_before_copy(self) -> None:
        """宽度不够时先丢语言名，保 ``[Copy]``。"""
        head = _plain(render.code_block_head("中文语言", width=14, style=self.style))
        self.assertIn(render.COPY_LABEL, head, head)
        self.assertNotIn("中文语言", head)

    def test_truncation_never_splits_wide_chars_or_emoji(self) -> None:
        """截断点不切半个中文/emoji，也不留下悬空的 ZWJ。"""
        text = "中文😀👨‍👩‍👧‍👦全角，。" * 8
        for width in range(4, 24):
            with self.subTest(width=width):
                truncated = render._truncate(text, width)
                plain = _plain(truncated)
                self.assertLessEqual(render._text_width(plain), width, plain)
                if plain and plain.endswith("\u200d"):
                    self.fail(f"截断后留下悬空 ZWJ：{plain!r}")

    def test_tool_row_and_code_head_fit_narrow_width(self) -> None:
        """窄屏工具行 / 代码块头都严格不超过给定宽度（含中文/emoji）。"""
        tool = messages.Message(
            role="tool",
            tool_name="bash",
            state="done",
            tool_calls=[{"name": "bash", "params": {"command": "中文命令😀" * 6}}],
        )
        assistant = messages.Message(
            role="assistant", text="```中文\n" + "中文😀" * 20 + "\n```"
        )
        for width in (30, 40, 69):
            with self.subTest(width=width):
                for line, _action in messages.message_rows(tool, width, self.style):
                    self.assertLessEqual(render._text_width(_plain(line)), width)
                for line, _action in messages.message_rows(assistant, width, self.style):
                    self.assertLessEqual(render._text_width(_plain(line)), width)


# ---------------------------------------------------------------------------
# 4. thinking 渲染
# ---------------------------------------------------------------------------
class ThinkingRenderTests(unittest.TestCase):
    """``Message.thinking``：级别色 + 斜体；``off`` / debug 关闭只留摘要；缺失不显示。"""

    def setUp(self) -> None:
        self.style = render.Style(enabled=True)

    def test_missing_thinking_renders_nothing(self) -> None:
        """没有 thinking 数据时不出现任何 thinking 行（B 未接入也安全）。"""
        rows = messages.message_rows(
            messages.Message(role="assistant", text="正文"), 60, self.style
        )
        self.assertEqual([_plain(line) for line, _ in rows], ["正文"])

    def test_level_token_mapping(self) -> None:
        """级别 → ``thinking_*`` 令牌；未知级别回退 ``thinking_off``。"""
        self.assertEqual(theme.thinking_token("high"), "thinking_high")
        self.assertEqual(theme.thinking_token("xhigh"), "thinking_xhigh")
        self.assertEqual(theme.thinking_token(None), "thinking_off")
        self.assertEqual(theme.thinking_token("nope"), "thinking_off")

    def test_level_color_and_italic_applied(self) -> None:
        """debug 开启时按级别色 + 斜体渲染 thinking 原文。"""
        message = messages.Message(
            role="assistant",
            text="正文",
            thinking="先想清楚再回答",
            thinking_level="high",
        )
        with unittest.mock.patch.object(render, "debug_enabled", lambda: True):
            lines = messages.chat_lines([message], 60, self.style)
        joined = "\n".join(lines)
        self.assertIn("先想清楚再回答", _plain(joined))
        self.assertIn("\x1b[3m", joined, "thinking 行缺斜体")
        red, green, blue = theme.rgb("thinking_high")
        self.assertIn(f"38;2;{red};{green};{blue}", joined, "thinking 行缺级别色")

    def test_off_level_hides_raw_text(self) -> None:
        """``thinking_off`` 只留一行 ``…thinking…`` 摘要。"""
        message = messages.Message(
            role="assistant",
            text="正文",
            thinking="这段不该显示",
            thinking_level="off",
        )
        with unittest.mock.patch.object(render, "debug_enabled", lambda: True):
            lines = messages.chat_lines([message], 60, self.style)
        joined = _plain("\n".join(lines))
        self.assertIn(render.THINKING_SUMMARY_LABEL, joined)
        self.assertNotIn("这段不该显示", joined)

    def test_debug_off_hides_raw_text(self) -> None:
        """debug 关闭时同样只留摘要（原文属调试信息）。"""
        message = messages.Message(
            role="assistant",
            text="正文",
            thinking="内部推理",
            thinking_level="medium",
        )
        with unittest.mock.patch.object(render, "debug_enabled", lambda: False):
            lines = messages.chat_lines([message], 60, self.style)
        joined = _plain("\n".join(lines))
        self.assertIn(render.THINKING_SUMMARY_LABEL, joined)
        self.assertNotIn("内部推理", joined)
        self.assertTrue(messages.thinking_hidden("off"))
        self.assertTrue(messages.thinking_hidden("high", debug=False))
        self.assertFalse(messages.thinking_hidden("high", debug=True))


# ---------------------------------------------------------------------------
# 5. spinner / 滚动条 / 非 TTY 纯文本
# ---------------------------------------------------------------------------
class SpinnerTests(unittest.TestCase):
    """10 帧字符组、120ms 节奏、后台线程 + 重绘请求、空闲自动停。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from cli import completion

        self.completion = completion

    def test_frame_sequence_matches_spec(self) -> None:
        """帧序列固定为 ``⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏``，循环往复。"""
        self.assertEqual(render.SPINNER_FRAMES, "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
        self.assertEqual(
            [render.spinner_char(index) for index in range(10)],
            list("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"),
        )
        self.assertEqual(render.spinner_char(10), "⠋")
        self.assertEqual(render.working_label(3), "⠸ working")
        self.assertEqual(render.SPINNER_INTERVAL_S, 0.120)

    def test_animator_ticks_and_labels(self) -> None:
        """``tick`` 逐帧推进；``label`` 空闲时为空串。"""
        flags = {"busy": False}
        spinner = self.completion.SpinnerAnimator(lambda: flags["busy"])
        self.assertEqual(spinner.label(), "")
        flags["busy"] = True
        self.assertEqual(spinner.label(), "⠋ working")
        self.assertEqual(spinner.tick(), "⠙")
        self.assertEqual(spinner.label(), "⠙ working")

    def test_background_thread_requests_redraw_while_busy(self) -> None:
        """忙碌时后台线程按 120ms 推进并请求重绘；空闲后线程退出。"""
        flags = {"busy": True}
        redraws: list[float] = []
        spinner = self.completion.SpinnerAnimator(
            lambda: flags["busy"],
            lambda: redraws.append(time.monotonic()),
            interval=0.01,
        )
        try:
            spinner.ensure_running()
            deadline = time.monotonic() + 3.0
            while len(redraws) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(redraws), 2, "spinner 没有请求重绘")
            self.assertTrue(spinner.running or spinner.index >= 2)
        finally:
            flags["busy"] = False
        deadline = time.monotonic() + 3.0
        while spinner.running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(spinner.running, "空闲后 spinner 线程必须退出")

    def test_redraw_goes_through_call_soon_threadsafe(self) -> None:
        """跨线程重绘走 ``loop.call_soon_threadsafe``（不直接摸控件）。"""
        calls: list[str] = []

        class _Loop:
            def is_running(self) -> bool:
                return True

            def call_soon_threadsafe(self, callback: Any) -> None:
                calls.append("scheduled")
                callback()

        class _App:
            loop = _Loop()

            def invalidate(self) -> None:
                calls.append("invalidated")

        self.completion._redraw_from_thread(_App())
        self.assertEqual(calls, ["scheduled", "invalidated"])

    def test_redraw_is_noop_before_app_runs(self) -> None:
        """Application 未运行（无 loop）时静默跳过，不炸线程。"""
        class _App:
            loop = None

            def invalidate(self) -> None:  # pragma: no cover - 不应被调用
                raise AssertionError("未运行时不得直接 invalidate")

        self.completion._redraw_from_thread(_App())
        self.completion._redraw_from_thread(None)

    def test_layout_working_label_uses_spinner_frames(self) -> None:
        """Editor 顶边框文案来自 spinner 帧（忙碌时有字符，空闲为空）。"""
        flags = {"busy": True}
        layout = self.completion._FullScreenLayout(
            l2layout.StaticScreenContent(), (80, 24), lambda: flags["busy"]
        )
        layout.spinner = self.completion.SpinnerAnimator(
            lambda: flags["busy"], None, interval=0.01
        )
        try:
            label = layout.working_label()
            self.assertTrue(label.endswith("working"), label)
            self.assertIn(label.split(" ")[0], render.SPINNER_FRAMES)
        finally:
            flags["busy"] = False
            layout.spinner.stop()
        self.assertEqual(layout.working_label(), "")


class ScrollbarTests(unittest.TestCase):
    """Chat 滚动条：内容不足自动隐藏；渲染宽度固定预留 1 列。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        self.completion = importlib.import_module("cli.completion")
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def _chat_window(self, transcript: messages.Transcript) -> Any:
        screen = messages.MessageScreen(transcript, render.Style(enabled=False))
        app = self.completion.build_prompt_application(
            full_screen=True,
            screen=screen,
            size=(90, 24),
            input=self._pipe,
            output=self._output,
        )
        content = getattr(app.layout.container, "content", app.layout.container)
        return list(content.get_children())[1]

    def test_chat_width_reserves_scrollbar_column(self) -> None:
        """Chat 渲染宽度 = 总宽度 - 1（滚动条出现时不会顶掉右边界）。"""
        layout = self.completion._FullScreenLayout(
            l2layout.StaticScreenContent(chat="a"), (90, 24)
        )
        self.assertEqual(layout.chat_width, 89)
        self.assertEqual(layout.width, 90)

    def test_scrollbar_hidden_when_content_fits(self) -> None:
        """内容不足时滚动条宽度收敛为 0（自动隐藏）。"""
        transcript = messages.Transcript([messages.Message(role="assistant", text="一行")])
        window = self._chat_window(transcript)
        self.assertTrue(window.right_margins)
        margin = window.right_margins[0]
        self.assertFalse(margin.filter(), "内容不足时滚动条应隐藏")

    def test_scrollbar_shown_when_content_overflows(self) -> None:
        """内容超出可见行数时滚动条出现。"""
        transcript = messages.Transcript(
            [messages.Message(role="assistant", text=f"第{i}行") for i in range(60)]
        )
        window = self._chat_window(transcript)
        self.assertTrue(window.right_margins[0].filter(), "内容超出时滚动条应显示")


class NonTtyPlainTextTests(unittest.TestCase):
    """非 TTY / ``NO_COLOR``：Chat 输出零 ANSI（含代码块、thinking、工具卡）。"""

    def test_plain_style_has_no_ansi(self) -> None:
        self.style = render.Style(enabled=False)
        transcript = messages.Transcript(
            [
                messages.Message(role="user", text="问一句"),
                messages.Message(
                    role="assistant",
                    text="答\n\n```py\nx = 1\n```",
                    thinking="推理",
                    thinking_level="high",
                ),
                messages.Message(
                    role="tool",
                    tool_name="bash",
                    state="done",
                    expanded=True,
                    tool_calls=[
                        {"name": "bash", "params": {"command": "ls"}, "result": {"ok": True}}
                    ],
                ),
            ]
        )
        with unittest.mock.patch.object(render, "debug_enabled", lambda: True):
            joined = "\n".join(messages.chat_lines(transcript.snapshot(), 60, self.style))
        self.assertNotIn(ANSI, joined, joined)
        self.assertIn("x = 1", joined)
        self.assertIn(render.COPY_LABEL, joined)
        self.assertIn("推理", joined)


# ---------------------------------------------------------------------------
# 6. 全屏 Application 接线（鼠标事件 → 片段行号 → 动作）
# ---------------------------------------------------------------------------
class FullScreenMouseWiringTests(unittest.TestCase):
    """``_ChatTextControl``：内容行号命中动作才执行，点空白不报错。"""

    def setUp(self) -> None:
        _require_prompt_toolkit(self)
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
        self.copier = _Recorder()
        self.transcript = messages.Transcript(
            [
                messages.Message(role="user", text="你好", copy_text="你好"),
                messages.Message(
                    role="tool",
                    tool_name="bash",
                    state="done",
                    tool_calls=[{"name": "bash", "params": {"command": "ls"}}],
                ),
            ]
        )
        self.screen = messages.MessageScreen(
            self.transcript, render.Style(enabled=True), copier=self.copier,
            header=lambda width: "H", footer=lambda width: "F",
        )
        self.app = self.completion.build_prompt_application(
            full_screen=True,
            screen=self.screen,
            size=(90, 30),
            input=self._pipe,
            output=self._output,
        )
        content = getattr(self.app.layout.container, "content", self.app.layout.container)
        self.chat_window = list(content.get_children())[1]
        self.control = self.chat_window.content

    def _click(self, row: int) -> Any:
        return self.control.mouse_handler(
            self.MouseEvent(
                position=self.Point(x=2, y=row),
                event_type=self.MouseEventType.MOUSE_UP,
                button=self.MouseButton.LEFT,
                modifiers=frozenset(),
            )
        )

    def test_control_is_chat_formatted_text_control(self) -> None:
        """Chat 控件仍是只读 ``FormattedTextControl``（片段保持二元组）。"""
        self.assertIsInstance(self.control, self.completion._ChatTextControl)
        fragments_list = self.control.text()
        self.assertTrue(all(len(item) == 2 for item in fragments_list), fragments_list)

    def _chat_width(self) -> int:
        """当前布局的 Chat 渲染宽度（与控件实际收到的宽度一致）。"""
        return self.completion._FullScreenLayout(self.screen, (90, 30)).chat_width

    def test_click_copy_row_copies(self) -> None:
        """点用户消息的 ``[Copy]`` 行 → 复制纯文本。"""
        rows = self.screen.chat_rows(self._chat_width())
        copy_rows = [
            index
            for index, (_line, action) in enumerate(rows)
            if action is not None and action.kind == messages.ACTION_COPY
        ]
        self.assertTrue(copy_rows)
        self._click(copy_rows[0])
        self.assertEqual(self.copier.copies, ["你好"])

    def test_click_tool_row_toggles(self) -> None:
        """点工具行 → 展开；再点 → 折叠。"""
        width = self._chat_width()
        rows = self.screen.chat_rows(width)
        tool_rows = [
            index
            for index, (_line, action) in enumerate(rows)
            if action is not None and action.kind == messages.ACTION_TOGGLE_TOOL
        ]
        self.assertTrue(tool_rows)
        self._click(tool_rows[0])
        self.assertTrue(self.transcript.snapshot()[1].expanded)
        self.assertGreater(len(self.screen.chat_rows(width)), len(rows))

    def test_click_blank_row_does_nothing(self) -> None:
        """点非交互区域：返回 ``NotImplemented``，不复制、不抛异常。"""
        width = self._chat_width()
        rows = self.screen.chat_rows(width)
        blank_rows = [
            index for index, (_line, action) in enumerate(rows) if action is None
        ]
        self.assertTrue(blank_rows)
        result = self._click(blank_rows[0])
        self.assertIs(result, NotImplemented)
        self.assertEqual(self.copier.copies, [])

    def test_click_below_content_does_not_raise(self) -> None:
        """点内容之外的行：查表越界也只返回 ``NotImplemented``。"""
        self.assertIs(self._click(500), NotImplemented)

    def test_ctrl_o_binding_toggles_last_tool(self) -> None:
        """Ctrl+O 键位已注册在 Application 上，并调用 ``toggle_last_tool``。"""
        bindings = self.app.key_bindings.get_bindings_for_keys(("c-o",))
        self.assertTrue(bindings, "未注册 Ctrl+O")
        toggle_bindings = [
            binding
            for binding in bindings
            if getattr(binding.handler, "__name__", "") == "_toggle_last_tool"
        ]
        self.assertTrue(toggle_bindings, "Ctrl+O 没有绑定到 _toggle_last_tool")
        invalidations: list[str] = []
        event = type(
            "Event",
            (),
            {"app": type("App", (), {"invalidate": lambda _self: invalidations.append("x")})()},
        )()
        for binding in toggle_bindings:
            binding.handler(event)
        self.assertTrue(self.transcript.snapshot()[1].expanded)
        self.assertTrue(invalidations, "Ctrl+O 后应请求重绘")

    def test_mouse_support_enabled(self) -> None:
        """全屏 Application 开着 mouse_support（片段点击才能到达控件）。"""
        flag = self.app.mouse_support
        self.assertTrue(flag() if callable(flag) else flag)
