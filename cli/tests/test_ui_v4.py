"""UI 复刻 L1 验收：Header（标题位 / 双列 / Logo / Welcome 卡片）、三列状态栏与主题令牌。

依据 ``SPEC-UI-replica-v3.md`` 第 3–10、15 节（L1 验收清单）更新：

- Header 总高 12 行（顶边框 1 + 内容 10 + 底边框 1），标题位为品牌名 + 版本号，
  边框为圆角 ``╭ ╮ ╰ ╯ ─ │``；
- 布局按宽度降级：``>=100`` 双列、``70–99`` 上下堆叠、``<70`` 纯文本行序列；
- 非 TTY 不画线框，只输出可读纯文本；
- ``NO_COLOR=1`` 时全部输出 0 个 ANSI 转义；
- 颜色令牌全部来自 :mod:`cli.theme`，``cli/render.py`` 不写死 ANSI 序列；
- 用户消息底色、助手消息字重与 Editor 结构在 ``tests/test_ui_v3_l1.py`` 覆盖。

全部用例用显式 ``width`` 参数驱动，不依赖真实终端尺寸；``NO_COLOR`` /
``PERSONAL_AGENT_UI`` / ``COLOR`` 由用例自己设置，``DATA_DIR`` 指向临时目录。
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ANSI_ESCAPE = "\x1b["
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
#: 圆角线框拐角：只有真的画 v3 边框时才出现。
BOX_CORNERS = ("╭", "╮", "╰", "╯")
#: 旧方角线框：v3 Header 不再使用。
LEGACY_CORNERS = ("┌", "┐", "└", "┘")
#: 进度块字符：只有宽屏状态栏才画。
PROGRESS_CHARS = ("█", "░")

COMMANDS = (
    ("help", "显示帮助"),
    ("model", "切换模型"),
    ("usage", "查看用量"),
)

#: Header 渲染入口候选（L1 允许继续用 ``render_hero``，也允许新增 ``render_header``）。
HEADER_FUNCS = ("render_header", "render_hero")


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class UiCase(unittest.TestCase):
    """导入渲染层与主题层，并把环境变量收敛到可控默认值。"""

    maxDiff = None

    def setUp(self) -> None:
        self.render = require_module(self, "cli.render")
        self.theme = require_module(self, "cli.theme")
        self.config = require_module(self, "agent.config")

        self.root = Path(tempfile.mkdtemp(prefix="agent-ui-v4-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "APPDATA": str(self.root / "appdata"),
                "NO_COLOR": "1",
                "PERSONAL_AGENT_UI": "rich",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("COLOR", None)

    # -- 断言辅助 -----------------------------------------------------------
    def assert_no_ansi(self, text: str, label: str) -> None:
        """断言输出里没有任何 ANSI 转义。"""
        self.assertNotIn(ANSI_ESCAPE, text, f"{label} 在 NO_COLOR 下仍有 ANSI：{text!r}")

    def assert_no_box(self, text: str, label: str) -> None:
        """断言输出里没有画边框（只看拐角，``─``/``│`` 可能是文本分隔符）。"""
        for char in BOX_CORNERS + LEGACY_CORNERS:
            with self.subTest(char=char):
                self.assertNotIn(char, text, f"{label} 仍画了线框 {char!r}：{text!r}")

    def assert_order(self, text: str, markers: tuple[str, ...]) -> None:
        """断言若干标记在文本中按给定顺序首次出现。"""
        positions = []
        for marker in markers:
            self.assertIn(marker, text, f"输出缺少 {marker!r}：{text!r}")
            positions.append(text.index(marker))
        self.assertEqual(positions, sorted(positions), f"字段顺序不符合契约：{text!r}")

    def rgb(self, token: str) -> tuple[int, int, int]:
        """取令牌 RGB；令牌缺失时以断言失败呈现（便于定位 v3 令牌表缺口）。"""
        try:
            return self.theme.rgb(token)
        except KeyError as exc:  # 未知令牌
            self.fail(f"主题缺少 v3 令牌 {token!r}（SPEC v3 第 3 节）：{exc}")

    # -- Header 渲染 --------------------------------------------------------
    def header(self, width: int, *, style=None, **extra: object) -> str:
        """渲染 v3 Header（``render_header`` 优先，L1 兼容 ``render_hero``）。"""
        fn = None
        for name in HEADER_FUNCS:
            candidate = getattr(self.render, name, None)
            if callable(candidate):
                fn = candidate
                break
        if fn is None:
            self.fail(
                "未找到 Header 渲染入口（期望 render_header 或 render_hero，"
                "见 SPEC v3 第 4 节 / 第 12 节）"
            )
        kwargs: dict[str, object] = {
            "tagline": "标语行",
            "model_line": "⌁ test-model",
            "cwd": "/a/b/c/d",
            "welcome_commands": list(COMMANDS),
            "commands": list(COMMANDS),
            "session_line": "",
            "version": self.render.read_version(),
            "width": width,
            "style": style if style is not None else self.render.Style(enabled=False),
        }
        kwargs.update(extra)
        params = inspect.signature(fn).parameters
        accepted = {name: value for name, value in kwargs.items() if name in params}
        try:
            return str(fn(**accepted))
        except TypeError as exc:  # 参数形态不兼容时给出可定位的失败
            self.fail(f"{fn.__name__}() 调用失败：{exc}")

    @staticmethod
    def parse_columns(text: str) -> tuple[int, int] | None:
        """从 Header 输出解析左右列宽（列之间固定 `` │ ``，4.1 节）。"""
        for line in ANSI_RE.sub("", text).splitlines():
            if not (line.startswith("│") and line.endswith("│")):
                continue
            positions = [index for index, char in enumerate(line) if char == "│"]
            if len(positions) == 3:
                return positions[1] - positions[0] - 2, positions[2] - positions[1] - 2
        return None


class HeaderTitleTests(UiCase):
    """Header 标题位（4.1 / 4.2 / 4.3）：品牌 + 版本、12 行高与宽度降级。"""

    def test_wide_header_is_twelve_lines(self) -> None:
        """4.1：``W=120`` 时 Header 总高 12 行（1 + 10 + 1）。"""
        lines = ANSI_RE.sub("", self.header(120)).rstrip("\n").splitlines()

        self.assertEqual(len(lines), 12, f"Header 高度不是 12 行：{lines!r}")
        self.assertEqual(lines[-1], "╰" + "─" * 118 + "╯", f"底边框不符：{lines[-1]!r}")
        self.assertEqual(self.parse_columns("\n".join(lines)), (87, 28))

    def test_title_slot_has_brand_and_version(self) -> None:
        """4.2：顶边框标题位 ``╭─── <品牌名> v<版本号> ─────``。"""
        version = self.render.read_version()
        self.assertTrue(version, "read_version() 未取到版本号")

        top = ANSI_RE.sub("", self.header(120)).splitlines()[0]
        self.assertTrue(top.startswith("╭") and top.endswith("╮"), f"顶边框不是圆角：{top!r}")
        self.assertIn("私人助理", top, f"标题位缺少品牌名：{top!r}")
        self.assertIn(f"v{version}", top, f"标题位缺少版本号：{top!r}")

    def test_medium_header_keeps_rounded_card(self) -> None:
        """10.2：90 列仍属于堆叠档，边框保留且 Welcome 卡片存在。"""
        plain = ANSI_RE.sub("", self.header(90))

        for char in BOX_CORNERS:
            with self.subTest(char=char):
                self.assertIn(char, plain, f"90 列 Header 缺少圆角 {char!r}")
        self.assertIn("Welcome", plain, "90 列 Header 缺少 Welcome 卡片")
        for char in LEGACY_CORNERS:
            with self.subTest(char=char):
                self.assertNotIn(char, plain, f"90 列 Header 仍用旧方角 {char!r}")

    def test_narrow_header_is_plain_text(self) -> None:
        """10.2：``<70`` 列退化为纯文本行序列，不画边框。"""
        plain = ANSI_RE.sub("", self.header(60))

        for char in BOX_CORNERS + ("│",):
            with self.subTest(char=char):
                self.assertNotIn(char, plain, f"60 列仍画线框 {char!r}：{plain!r}")
        self.assertIn("私人助理", plain, "窄屏仍应保留品牌名")
        self.assertTrue(re.search(r"[█▄]", plain), f"窄屏应保留纯文本 Logo：{plain!r}")

    def test_header_omits_session_state_fields(self) -> None:
        """4.4：待办数、轮次、会话状态移入 footer，不进入 Header。"""
        plain = ANSI_RE.sub("", self.header(120, session_line="待办 3 · 轮次 2"))

        self.assertNotIn("会话状态", plain)
        self.assertNotIn("轮次", plain)
        self.assertNotIn("待办", plain)

    def test_non_tty_header_has_no_box(self) -> None:
        """7.8 / 10.3：非 TTY 时退化为纯文本，但仍保留品牌与模型信息。"""
        os.environ.pop("PERSONAL_AGENT_UI", None)
        with patch.object(self.render, "_is_tty", return_value=False):
            plain = ANSI_RE.sub("", self.header(120))

        self.assert_no_box(plain, "非 TTY Header")
        self.assertIn("私人助理", plain)
        self.assertIn("test-model", plain)


class HeaderLayoutTests(UiCase):
    """Header 布局（4.3 / 4.4 / 4.5 / 4.6）：双列、堆叠、纯文本与 Logo 配色。"""

    def test_wide_header_is_two_columns(self) -> None:
        """4.1：``>=100`` 列时左右两列以 `` │ `` 并排。"""
        lines = ANSI_RE.sub("", self.header(120)).splitlines()
        welcome = next(line for line in lines if "Welcome" in line)

        positions = [index for index, char in enumerate(welcome) if char == "│"]
        self.assertEqual(len(positions), 3, f"双列分隔结构不符：{welcome!r}")
        self.assertGreater(
            welcome.index("Welcome"), positions[1], "Welcome 未出现在右列"
        )
        self.assertEqual(self.parse_columns("\n".join(lines)), (87, 28))

    def test_wide_header_shows_logo_model_and_cwd(self) -> None:
        """4.4 / 4.6：左列 Logo、模型行与工作目录齐全。"""
        plain = ANSI_RE.sub("", self.header(120))

        self.assertTrue(re.search(r"[█▄]", plain), f"Header 缺少 Logo：{plain!r}")
        self.assertIn("test-model", plain, "Header 缺少模型行")
        self.assertIn("/a/b/c/d", plain, "宽屏 Header 应展示完整工作目录")
        tagline = getattr(self.render, "SPLASH_TAGLINE", "")
        self.assertTrue("标语行" in plain or (tagline and tagline in plain), "Header 缺少标语行")

    def test_medium_header_stacks_card_under_logo(self) -> None:
        """10.2：``70–99`` 列时 Welcome 卡片堆叠在 Logo 下方。"""
        lines = ANSI_RE.sub("", self.header(90)).splitlines()
        welcome_index = next(index for index, line in enumerate(lines) if "Welcome" in line)
        logo_lines = [index for index, line in enumerate(lines[:welcome_index]) if re.search(r"[█▄]", line)]

        self.assertTrue(logo_lines, "90 列 Header 未渲染 Logo")
        self.assertLess(max(logo_lines), welcome_index, "Welcome 卡片未堆叠在 Logo 下方")
        self.assertNotIn("█", lines[welcome_index], "Welcome 卡片仍与 Logo 并排")

    def test_narrow_header_keeps_logo_and_model(self) -> None:
        """10.2：``<70`` 列只保留可读文本行（Logo / 模型 / Welcome）。"""
        plain = ANSI_RE.sub("", self.header(60))

        self.assertTrue(re.search(r"[█▄]", plain))
        self.assertIn("test-model", plain)
        self.assertIn("Welcome", plain)
        self.assertNotIn("┌", plain)

    def test_logo_uses_accent_token(self) -> None:
        """4.6：Logo 颜色只走 ``accent`` 令牌。"""
        red, green, blue = self.rgb("accent")
        raw = self.header(120, style=self.render.Style(enabled=True))
        logo_line = next(line for line in raw.splitlines() if re.search(r"[█▄]", ANSI_RE.sub("", line)))

        self.assertIn(
            f"38;2;{red};{green};{blue}",
            logo_line,
            f"Logo 未使用 accent 令牌：{logo_line!r}",
        )
        self.assertNotIn(ANSI_ESCAPE + "48;", logo_line, "Logo 行不应铺背景色")


class FooterBarTests(UiCase):
    """三列状态栏（7.2 / 7.3）：字段顺序、进度块与宽度降级。"""

    def footer(self, width: int, **kwargs) -> str:
        """按固定参数渲染底部状态栏。"""
        params = {
            "model": "test-model",
            "cwd": "/a/b/c/d",
            "pending_todos": 2,
            "branch": "main",
            "state": "✓ done",
            "elapsed_s": 5,
            "used_tokens": 400,
            "limit_tokens": 1000,
            "input_tokens": 9600,
            "output_tokens": 72,
            "cost_usd": 0.012,
            "model_line": "⌁ test-model",
            "env_line": "◆ env-line",
            "width": width,
        }
        params.update(kwargs)
        return self.render.render_footer_bar(**params)

    def test_wide_footer_three_columns_in_order(self) -> None:
        """7.2：首行依次为左列、进度块、百分比/用量、出入 token 与费用。"""
        output = self.footer(120)
        lines = output.splitlines()

        self.assertEqual(len(lines), 4, f"宽屏状态栏应为 4 行（状态栏/cwd/模型/环境）：{output!r}")
        self.assert_order(
            lines[0],
            (
                "🤖 私人助理",
                "main",
                "待办 2",
                "✓ done 5s",
                "≡",
                "█",
                "40.0%",
                "400/1k",
                "⬆9.6k",
                "⬇72",
                "$0.012",
            ),
        )
        self.assertEqual(lines[1], "/a/b/c/d")
        self.assertEqual(lines[2], "⌁ test-model")
        self.assertEqual(lines[3], "◆ env-line")
        self.assert_no_ansi(output, "宽屏状态栏")

    def test_medium_footer_keeps_tokens_without_truncation(self) -> None:
        """10.2：90 列仍显示进度块与模型/环境行（目录仍可全显）。"""
        output = self.footer(90)
        lines = output.splitlines()

        self.assertIn("█", lines[0], "90 列不应砍掉进度块")
        self.assertIn("40.0%", lines[0])
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[1], "/a/b/c/d", "90 列目录不该被缩写")
        self.assertIn("◆ env-line", output)

    def test_narrow_footer_is_compact(self) -> None:
        """10.2：``<70`` 列时砍掉进度块/百分比/模型行/环境行，保留 token 数字。"""
        output = self.footer(60)
        lines = output.splitlines()

        first = lines[0]
        self.assertNotIn("%", first, f"窄屏仍显示百分比：{first!r}")
        self.assertNotIn("blog", first, "窄屏不应出现进度块")
        for char in PROGRESS_CHARS:
            with self.subTest(char=char):
                self.assertNotIn(char, first, f"窄屏仍画进度块 {char!r}")
        self.assertIn("≡ 400/1k", first, "窄屏应保留已用/上限数字")
        self.assertIn("⬆9.6k", first)
        self.assertIn("⬇72", first)
        self.assertNotIn("$0.012", first, "窄屏应优先砍掉费用")
        self.assertEqual(lines, [first, "/c/d"], f"窄屏应只留两行：{output!r}")
        self.assert_no_ansi(output, "窄屏状态栏")

    def test_footer_without_usage_hides_token_columns(self) -> None:
        """7.2：网关未返回用量时省略 token 列，不伪造数字。"""
        output = self.footer(
            120,
            used_tokens=None,
            input_tokens=None,
            output_tokens=None,
            cost_usd=None,
        )

        first = output.splitlines()[0]
        for marker in ("≡", "⬆", "⬇", "$"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, first, f"无用量数据仍显示 {marker!r}：{first!r}")
        self.assertIn("待办 2", first)

    def test_zero_pending_todos_is_hidden(self) -> None:
        """7.2：待办为 0 时不显示该字段（避免噪音）。"""
        output = self.footer(120, pending_todos=0)

        self.assertNotIn("待办", output.splitlines()[0])


class NoColorAndThemeTests(UiCase):
    """``NO_COLOR`` 语义与 v3 主题令牌单一来源。"""

    def test_no_color_means_zero_ansi_everywhere(self) -> None:
        """3.4 / 10.3：``NO_COLOR=1`` 时 Header / 分区 / 消息 / 状态栏都不含 ANSI。"""
        plain = self.render.Style()
        header = self.header(120, style=plain)
        user = self.render.render_user_message("你好", width=40, style=plain)
        assistant = self.render.render_assistant_message("收到。", width=40, style=plain)
        footer = self.render.render_footer_bar(
            model="m", cwd="/a/b/c/d", pending_todos=1, branch="main", width=120, style=plain
        )
        sections = self.render.render_sections(
            [self.render.Section("Skills", ["demo"])], width=120, style=plain
        )

        for label, text in (
            ("Header", header),
            ("用户消息", user),
            ("助手消息", assistant),
            ("状态栏", footer),
            ("分区", sections),
        ):
            with self.subTest(label=label):
                self.assert_no_ansi(text, label)

    def test_ansi_present_when_color_enabled(self) -> None:
        """3.2：允许颜色时用户消息确实输出 24 位背景色（避免用例变成空断言）。"""
        os.environ.pop("NO_COLOR", None)
        os.environ["PERSONAL_AGENT_UI"] = "rich"
        red, green, blue = self.rgb("user_message_bg")

        with patch.object(self.render, "_is_tty", return_value=True):
            output = self.render.render_user_message(
                "你好", width=40, style=self.render.Style(enabled=True)
            )

        self.assertIn(ANSI_ESCAPE, output, "开启颜色后仍没有 ANSI，颜色链路可能未生效")
        self.assertIn(
            f"48;2;{red};{green};{blue}",
            output,
            "用户消息底色未来自 user_message_bg 令牌（期望 24 位背景色）",
        )

    def test_style_methods_use_theme_tokens(self) -> None:
        """3.1：``Style`` 的每个语义方法都走 ``theme.ansi`` 对应令牌。

        ``dim`` 是 v4 旧名（等价 ``muted``），v3 的 ``dim`` 令牌对应 ``faint``；
        其余 v3 令牌走 ``text`` / ``border_accent`` / ``border_muted``。
        """
        expected = {
            "bold": "text",
            "text": "text",
            "dim": "muted",
            "muted": "muted",
            "faint": "dim",
            "red": "error",
            "green": "success",
            "yellow": "warning",
            "cyan": "accent",
            "accent": "accent",
            "link": "link",
            "border": "border",
            "border_accent": "border_accent",
            "border_muted": "border_muted",
        }
        style = self.render.Style(enabled=True)

        for method, token in expected.items():
            with self.subTest(method=method):
                calls: list[tuple[str, bool]] = []

                def fake_ansi(name: str, *, bold: bool = False) -> str:
                    calls.append((name, bold))
                    return "<ANSI>"

                with patch.object(self.theme, "ansi", new=fake_ansi):
                    rendered = getattr(style, method)("文本")

                self.assertEqual(rendered, f"<ANSI>文本{self.theme.ANSI_RESET}")
                self.assertEqual(calls[0][0], token, f"{method} 未使用令牌 {token!r}")

    def test_disabled_style_returns_plain_text(self) -> None:
        """3.4：关闭颜色时 ``Style`` 原样返回文本。"""
        style = self.render.Style(enabled=False)

        for method in ("bold", "dim", "red", "green", "yellow", "cyan", "link", "border"):
            with self.subTest(method=method):
                self.assertEqual(getattr(style, method)("文本"), "文本")

    def test_render_source_has_no_hardcoded_ansi(self) -> None:
        """3.4 / 第 12 节：``cli/render.py`` 不写死 ANSI，唯一转义只用于识别 ``_ANSI_RE``。"""
        source = (
            Path(__file__).resolve().parents[1] / "cli" / "render.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("\033[", source, "render.py 出现八进制 ANSI 转义")

        escape_lines = [
            line for line in source.splitlines() if "\\x1b" in line or "\\033" in line
        ]
        self.assertEqual(
            len(escape_lines), 1, f"render.py 出现多处 ANSI 字面量：{escape_lines}"
        )
        self.assertIn(
            "_ANSI_RE", escape_lines[0], f"ANSI 字面量不在 _ANSI_RE 定义里：{escape_lines[0]!r}"
        )

    def test_theme_tokens_are_consistent(self) -> None:
        """3.1–3.3：v3 令牌齐全、色值合法、未知令牌直接报错。"""
        required = {
            "accent",
            "border",
            "border_accent",
            "border_muted",
            "text",
            "muted",
            "dim",
            "success",
            "warning",
            "error",
            "link",
            "user_message_bg",
            "user_message_text",
            "custom_message_bg",
            "tool_pending_bg",
            "tool_success_bg",
            "tool_error_bg",
            "md_heading",
            "md_link",
            "md_link_url",
            "md_code",
            "md_code_block",
            "md_code_block_border",
            "md_quote",
            "md_hr",
            "md_list_bullet",
        }
        declared = tuple(
            getattr(self.theme, name, None) for name in ("ALL_TOKENS", "V3_TOKENS")
        )
        declared_tokens = next((tuple(value) for value in declared if value), ())
        if declared_tokens:
            self.assertEqual(
                required - set(declared_tokens), set(), "主题缺少 v3 令牌"
            )

        for token in sorted(set(self.theme.TOKENS) | required | set(declared_tokens)):
            with self.subTest(token=token):
                value = self.theme.hex_of(token)
                self.assertRegex(value, r"^#[0-9A-Fa-f]{6}$", f"令牌 {token} 色值非法：{value!r}")
                red, green, blue = self.theme.rgb(token)
                self.assertTrue(all(0 <= item <= 255 for item in (red, green, blue)))
                self.assertIn("38;2;", self.theme.ansi(token), "ANSI 前缀不是 24 位前景色")
                self.assertEqual(
                    self.theme.rich_style(token, bold=True), f"bold {value}", "Rich 样式未带令牌"
                )
        with self.assertRaises(KeyError) as caught:
            self.theme.hex_of("no-such-token")
        self.assertIn("未知主题令牌", str(caught.exception))

    def test_token_table_covers_every_token(self) -> None:
        """第 3 节：``token_table`` 覆盖全部令牌（自检/文档用）。"""
        names = getattr(self.theme, "ALL_TOKENS", None) or self.theme.TOKENS
        table = self.theme.token_table(names)

        self.assertEqual([row[0] for row in table], list(names))
        for token, value, label in table:
            with self.subTest(token=token):
                self.assertTrue(value.startswith("#"))
                self.assertTrue(label)


if __name__ == "__main__":
    unittest.main()
