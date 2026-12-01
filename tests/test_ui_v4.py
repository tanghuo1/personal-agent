"""UI 复刻第一批验收：标题行 / Hero / 三列状态栏与主题令牌。

依据 ``MASTER-PLAN-2026-12-01.md`` 7.2–7.9 与 ``cli/render.py``、``cli/theme.py`` 契约：
- 布局按宽度降级：``>=100`` 双列、``70–99`` 上下堆叠、``<70`` 纯文本行序列；
  标题行 ``<70`` 只留品牌名；
- 非 TTY 不画线框，只输出可读纯文本；
- ``NO_COLOR=1`` 时全部输出 0 个 ANSI 转义；
- 颜色令牌全部来自 :mod:`cli.theme`，``cli/render.py`` 不写死 ANSI 序列。

全部用例用显式 ``width`` 参数驱动，不依赖真实终端尺寸；``NO_COLOR`` /
``PERSONAL_AGENT_UI`` / ``COLOR`` 由用例自己设置，``DATA_DIR`` 指向临时目录。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ANSI_ESCAPE = "\x1b["
#: 线框拐角字符：只有真的画边框时才出现（``─``/``│`` 也用作文本分隔符，不参与判定）。
BOX_CORNERS = ("┌", "┐", "└", "┘")
#: 进度块字符：只有宽屏状态栏才画。
PROGRESS_CHARS = ("█", "░")

COMMANDS = (
    ("help", "显示帮助"),
    ("model", "切换模型"),
    ("usage", "查看用量"),
)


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
        for char in BOX_CORNERS:
            with self.subTest(char=char):
                self.assertNotIn(char, text, f"{label} 仍画了线框 {char!r}：{text!r}")

    def assert_order(self, text: str, markers: tuple[str, ...]) -> None:
        """断言若干标记在文本中按给定顺序首次出现。"""
        positions = []
        for marker in markers:
            self.assertIn(marker, text, f"输出缺少 {marker!r}：{text!r}")
            positions.append(text.index(marker))
        self.assertEqual(positions, sorted(positions), f"字段顺序不符合契约：{text!r}")


class TitleRowTests(UiCase):
    """标题行（7.3 #1 / 7.7）：品牌 + 状态 + 模式，窄屏只留品牌。"""

    def test_wide_title_row_contains_fields_in_order(self) -> None:
        """7.7：品牌、版本、在线状态、模式按顺序出现在同一行。"""
        output = self.render.render_title_row("0.1.0", True, "普通", width=120)

        self.assertEqual(len(output.splitlines()), 1, "标题行应为单行")
        self.assert_order(output, ("私人助理", "v0.1.0", "● online", "普通"))
        self.assertIn("─", output, "宽屏标题行应有分隔线")
        self.assert_no_ansi(output, "标题行")

    def test_medium_title_row_keeps_full_layout(self) -> None:
        """7.8：90 列仍属于宽屏档，字段一个不少。"""
        output = self.render.render_title_row("0.1.0", True, "普通", width=90)

        self.assert_order(output, ("私人助理", "v0.1.0", "● online", "普通"))
        self.assertIn("─", output, "90 列标题行不应降级为纯品牌")

    def test_narrow_title_row_keeps_only_brand(self) -> None:
        """7.8：``<70`` 列只输出品牌名，避免折行错乱。"""
        output = self.render.render_title_row("0.1.0", True, "普通", width=60)

        self.assertEqual(output, "私人助理")
        self.assert_no_box(output, "窄屏标题行")
        self.assertNotIn("online", output)

    def test_offline_state_and_missing_mode(self) -> None:
        """7.7：离线显示 ``○ offline``；模式为空时不追加空段。"""
        offline = self.render.render_title_row("0.1.0", False, "", width=120)
        unknown = self.render.render_title_row("0.1.0", None, "", width=120)

        self.assertIn("○ offline", offline)
        self.assertNotIn("● online", offline)
        self.assertNotIn("│", offline, f"模式为空时仍输出分隔符：{offline!r}")
        self.assertNotIn("online", unknown, "未知状态不应臆断为在线")

    def test_non_tty_title_row_has_no_box(self) -> None:
        """7.8：非 TTY 不画线框，但信息仍完整。"""
        os.environ.pop("PERSONAL_AGENT_UI", None)
        with patch.object(self.render, "_is_tty", return_value=False):
            output = self.render.render_title_row("0.1.0", True, "普通", width=120)

        self.assert_no_box(output, "非 TTY 标题行")
        self.assert_order(output, ("私人助理", "● online", "普通"))


class HeroTests(UiCase):
    """Hero 面板（7.4）：双列 / 堆叠 / 纯文本三档。"""

    def hero(self, width: int, **kwargs) -> str:
        """按固定参数渲染 Hero 面板。"""
        params = {
            "tagline": "标语行",
            "model_line": "⌁ test-model",
            "cwd": "/a/b/c/d",
            "welcome_commands": COMMANDS,
            "session_line": "· 3 轮",
            "width": width,
        }
        params.update(kwargs)
        return self.render.render_hero(**params)

    def test_wide_hero_is_two_columns(self) -> None:
        """7.8：``>=100`` 列时左区（Logo/标语/模型/目录）+ 右侧 Welcome 卡片。"""
        output = self.hero(120)

        self.assertIn("┌", output, "宽屏 Hero 应画外框")
        self.assertIn("└", output, "宽屏 Hero 应画外框")
        self.assert_order(output, ("▄▄▄▄▄▄▄▄", "标语行", "⌁ test-model", "/a/b/c/d"))
        for marker in ("Welcome", "Commands", "/help", "/model", "/usage", "会话状态 · 3 轮"):
            with self.subTest(marker=marker):
                self.assertIn(marker, output, f"宽屏 Hero 缺少 {marker!r}")
        self.assertIn("test-model", output)
        self.assert_no_ansi(output, "宽屏 Hero")
        # 双列：Logo 行上同时出现右侧卡片的拐角（证明左右并排）。
        first_logo_line = next(
            line for line in output.splitlines() if "▄▄▄▄▄▄▄▄" in line
        )
        self.assertIn("┌", first_logo_line, "宽屏未按双列并排渲染")

    def test_medium_hero_stacks_columns(self) -> None:
        """7.8：``70–99`` 列时上下堆叠，命令压成一行并保留全部条目。"""
        output = self.hero(90)

        self.assertIn("┌", output)
        self.assert_order(output, ("▄▄▄▄▄▄▄▄", "标语行", "Welcome", "Commands"))
        self.assertIn("/help, /model, /usage", output, f"堆叠布局命令未排成一行：{output!r}")
        self.assertIn("/c/d", output, "中窄屏应缩写目录（保留末两级）")
        self.assertNotIn("/a/b/c/d", output)
        self.assert_no_ansi(output, "堆叠 Hero")

    def test_narrow_hero_is_plain_text(self) -> None:
        """7.8：``<70`` 列时退化为纯文本行序列（无边框）。"""
        output = self.hero(60)

        self.assert_no_box(output, "窄屏 Hero")
        self.assertIn("▄▄▄▄▄▄▄", output, "窄屏 Hero 应保留 Logo")
        self.assert_order(output, ("标语行", "⌁ test-model", "/c/d", "Welcome", "Commands"))
        self.assertIn("/help, /model, /usage", output)
        self.assert_no_ansi(output, "窄屏 Hero")

    def test_non_tty_hero_has_no_box_at_any_width(self) -> None:
        """7.8：非 TTY 时不画边框，只输出可读文本行。"""
        os.environ.pop("PERSONAL_AGENT_UI", None)
        with patch.object(self.render, "_is_tty", return_value=False):
            output = self.hero(120)

        self.assert_no_box(output, "非 TTY Hero")
        self.assert_order(output, ("标语行", "⌁ test-model", "/a/b/c/d"))
        self.assertIn("/help", output)

    def test_notice_is_rendered_readably(self) -> None:
        """7.4：网关/模型提示以「提示：」行展示，不打断布局。"""
        output = self.hero(120, notice="网关未连接")

        self.assertIn("提示：网关未连接", output)
        self.assert_no_ansi(output, "带提示的 Hero")


class FooterBarTests(UiCase):
    """三列状态栏（7.4 / 7.8）：字段顺序、进度块与宽度降级。"""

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
        """7.4：首行依次为左列、进度块、百分比/用量、出入 token 与费用。"""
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
        """7.8：90 列仍显示进度块与模型/环境行（目录仍可全显）。"""
        output = self.footer(90)
        lines = output.splitlines()

        self.assertIn("█", lines[0], "90 列不应砍掉进度块")
        self.assertIn("40.0%", lines[0])
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[1], "/a/b/c/d", "90 列目录不该被缩写")
        self.assertIn("◆ env-line", output)

    def test_narrow_footer_is_compact(self) -> None:
        """7.8：``<70`` 列时砍掉进度块/百分比/模型行/环境行，保留 token 数字。"""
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
        """7.4：网关未返回用量时省略 token 列，不伪造数字。"""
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
        """7.4：待办为 0 时不显示该字段（避免噪音）。"""
        output = self.footer(120, pending_todos=0)

        self.assertNotIn("待办", output.splitlines()[0])


class NoColorAndThemeTests(UiCase):
    """``NO_COLOR`` 语义与主题令牌单一来源。"""

    def test_no_color_means_zero_ansi_everywhere(self) -> None:
        """7.5/3.5：``NO_COLOR=1`` 时标题行、Hero、状态栏都不含 ANSI。"""
        title = self.render.render_title_row("0.1.0", True, "普通", width=120)
        hero = self.render.render_hero(
            tagline="标语", model_line="⌁ m", cwd="/a/b/c/d", welcome_commands=COMMANDS, width=120
        )
        footer = self.render.render_footer_bar(
            model="m", cwd="/a/b/c/d", pending_todos=1, branch="main", width=120
        )

        for label, text in (("标题行", title), ("Hero", hero), ("状态栏", footer)):
            with self.subTest(label=label):
                self.assert_no_ansi(text, label)

    def test_ansi_present_when_color_enabled(self) -> None:
        """7.5：允许颜色时确实输出 ANSI（避免 NO_COLOR 用例变成空断言）。"""
        os.environ.pop("NO_COLOR", None)
        os.environ["PERSONAL_AGENT_UI"] = "rich"

        with patch.object(self.render, "_is_tty", return_value=True):
            output = self.render.render_title_row("0.1.0", True, "普通", width=120)

        self.assertIn(ANSI_ESCAPE, output, "开启颜色后仍没有 ANSI，颜色链路可能未生效")
        red, green, blue = self.theme.rgb("text")
        self.assertIn(
            f"38;2;{red};{green};{blue}",
            output,
            "主文字色值未来自主题令牌（期望 24 位前景色）",
        )

    def test_style_methods_use_theme_tokens(self) -> None:
        """7.5：``Style`` 的每个语义方法都走 ``theme.ansi`` 对应令牌。"""
        expected = {
            "bold": "text",
            "dim": "muted",
            "muted": "muted",
            "red": "error",
            "green": "success",
            "yellow": "warning",
            "cyan": "accent",
            "accent": "accent",
            "link": "link",
            "border": "border",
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
        """3.5：关闭颜色时 ``Style`` 原样返回文本。"""
        style = self.render.Style(enabled=False)

        for method in ("bold", "dim", "red", "green", "yellow", "cyan", "link", "border"):
            with self.subTest(method=method):
                self.assertEqual(getattr(style, method)("文本"), "文本")

    def test_render_source_has_no_hardcoded_ansi(self) -> None:
        """7.5：``cli/render.py`` 不写死 ANSI，唯一的转义只用于识别/剥离。"""
        source = (
            Path(__file__).resolve().parents[1] / "cli" / "render.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("\033[", source, "render.py 出现八进制 ANSI 转义")

        # 正则里必须用转义的 \x1b 来“识别/剥离”ANSI；除此之外不得出现裸转义字面量。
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
        """7.5：令牌表完整、色值合法、未知令牌直接报错。"""
        self.assertEqual(
            set(self.theme.TOKENS),
            {
                "bg",
                "surface",
                "border",
                "text",
                "muted",
                "accent",
                "success",
                "warning",
                "error",
                "link",
            },
        )
        for token in self.theme.TOKENS:
            with self.subTest(token=token):
                value = self.theme.hex_of(token)
                self.assertRegex(value, r"^#[0-9A-F]{6}$", f"令牌 {token} 色值非法：{value!r}")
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
        """7.5：``token_table`` 供自检/文档使用，覆盖全部令牌。"""
        table = self.theme.token_table()

        self.assertEqual([row[0] for row in table], list(self.theme.TOKENS))
        for token, value, label in table:
            with self.subTest(token=token):
                self.assertTrue(value.startswith("#"))
                self.assertTrue(label)


if __name__ == "__main__":
    unittest.main()
