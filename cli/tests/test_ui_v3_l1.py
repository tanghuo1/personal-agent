"""UI v3 L1 验收：主题 / Header / 分区 / 消息 / Editor / 指标 / 宽度 / footer 去重。

依据 ``SPEC-UI-replica-v3.md`` 第 3–10、15 节（L1 验收清单）编写：

- 第 3 节：v3 令牌取值、不得铺全屏背景、``NO_COLOR`` 零 ANSI；
- 第 4 节：Header 12 行、标题位品牌+版本、列宽算法 ``W=100 → right=27,left=68``、
  Logo 7 行 × 12 列（4 行图形、accent）、Welcome 卡片只列命令名、宽度降级；
- 第 5 节：Skills / Prompts / Extensions 逗号分隔、空区隐藏、超宽 ``+N``；
  Skill warnings 汇总行与明细缩进；
- 第 6 节：用户消息整行底色 + 左右 1 空格 + 右下 ``[Copy]``；助手消息不去 bold 无标题头；
- 第 7 节：footer 上下文占用 >70% warning、>90% error、上限未知不显示百分比；
- 第 8 节：Editor 圆角框、``>`` 提示符、左缩进 2 列、working spinner；
- 第 9 节：TTFT / TPS 有数据才显示、缺字段省略；
- 第 10 节：``_text_width`` 中文=2、emoji 宽字符、``_truncate`` / ``_wrap_text`` 不截半个字符。

约定：

- 所有用例用显式 ``width`` 参数驱动，不依赖真实终端尺寸；
- 环境变量收敛到临时 ``DATA_DIR`` / ``APPDATA``，``NO_COLOR=1``，
  ``PERSONAL_AGENT_UI=rich``（让线框在非 TTY 下也可断言）；
- 不联网、不起 MCP 子进程：只会调用 ``cli.render`` 的纯函数与 ``cli.app._run_repl``
  （其中网关探测、内核、记忆读取全部 monkeypatch）。
"""

from __future__ import annotations

import importlib
import inspect
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

#: v3 第 3.1–3.3 节令牌表（小写色值，比较时统一转小写）。
V3_TOKENS: dict[str, str] = {
    # 3.1 基础前景与状态色
    "accent": "#a798d7",
    "border": "#5fa8cc",
    "border_accent": "#a08ed5",
    "border_muted": "#768186",
    "text": "#dee0e1",
    "muted": "#9da5a9",
    "dim": "#7e888e",
    "success": "#68b78d",
    "warning": "#cd9a22",
    "error": "#ea7f81",
    "link": "#69add0",
    # 3.2 消息与工具底色
    "user_message_bg": "#213b49",
    "user_message_text": "#dee0e1",
    "custom_message_bg": "#3a3055",
    "tool_pending_bg": "#34383a",
    "tool_success_bg": "#254131",
    "tool_error_bg": "#5b282a",
    # 3.3 Markdown 色
    "md_heading": "#cd9a22",
    "md_link": "#69add0",
    "md_link_url": "#9da5a9",
    "md_code": "#a798d7",
    "md_code_block": "#68b78d",
    "md_code_block_border": "#9da5a9",
    "md_quote": "#9da5a9",
    "md_hr": "#9da5a9",
    "md_list_bullet": "#a798d7",
}

#: 4.3 列宽算法所在函数名候选（规格未固定函数名，按实现现状/并行约定探测）。
COLUMN_WIDTH_FUNCS = (
    "column_widths",
    "_column_widths",
    "compute_column_widths",
    "header_column_widths",
    "_header_column_widths",
    "hero_column_widths",
    "_hero_column_widths",
    "split_columns",
    "_split_columns",
)

#: Header 渲染入口候选（L1 允许继续用 ``render_hero``，也允许新增 ``render_header``）。
HEADER_FUNCS = ("render_header", "render_hero")

#: Logo 常量候选（规格 4.6 要求“实现数组固定 7 行、12 列”）。
LOGO_ATTRS = ("HEADER_LOGO", "HERO_LOGO", "LOGO_ROWS", "HEADER_LOGO_ROWS", "LOGO")

#: 线框拐角字符（``─`` / ``│`` 也可能是文本分隔符，不参与窄屏判定）。
BOX_CORNERS = ("╭", "╮", "╰", "╯", "┌", "┐", "└", "┘")


def strip_ansi(text: str) -> str:
    """去掉 SGR 转义，便于按显示宽度断言。"""
    return ANSI_RE.sub("", str(text))


def call_with_supported_kwargs(fn, kwargs: dict):
    """只把函数签名接受的参数传给 ``fn``。

    并行实现的 Header / Editor 入口可能用不同参数名（``welcome_commands`` 与
    ``commands``、``cwd`` 与 ``workdir`` 等），调用方一次给全，本函数按签名裁剪。
    """
    params = inspect.signature(fn).parameters
    if any(item.kind is item.VAR_KEYWORD for item in params.values()):
        return fn(**kwargs)
    accepted = {name: value for name, value in kwargs.items() if name in params}
    return fn(**accepted)


class UiV3Case(unittest.TestCase):
    """公共装置：导入渲染/主题层，环境收敛到临时目录与固定开关。"""

    maxDiff = None

    def setUp(self) -> None:
        self.render = importlib.import_module("cli.render")
        self.theme = importlib.import_module("cli.theme")
        self.commands = importlib.import_module("cli.commands")

        self.root = Path(tempfile.mkdtemp(prefix="agent-ui-v3-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("COLOR", "NO_COLOR", "PERSONAL_AGENT_UI"):
            os.environ.pop(name, None)
        os.environ.update(
            {
                "DATA_DIR": str(self.root / "data"),
                "APPDATA": str(self.root / "appdata"),
                "NO_COLOR": "1",
                "PERSONAL_AGENT_UI": "rich",
            }
        )

    # -- 样式与颜色 ---------------------------------------------------------
    def style(self, enabled: bool = False):
        """固定颜色的 ``Style``（显式开关，不受 TTY 影响）。"""
        return self.render.Style(enabled=enabled)

    def rgb(self, token: str) -> tuple[int, int, int]:
        """取令牌 RGB；令牌缺失时以断言失败呈现（便于定位 v3 令牌表缺口）。"""
        try:
            return self.theme.rgb(token)
        except KeyError as exc:  # 未知令牌
            self.fail(f"主题缺少 v3 令牌 {token!r}（SPEC v3 第 3 节）：{exc}")

    def fg(self, token: str) -> str:
        """令牌的 24 位前景色 SGR 片段（``38;2;r;g;b``）。"""
        red, green, blue = self.rgb(token)
        return f"38;2;{red};{green};{blue}"

    def bg(self, token: str) -> str:
        """令牌的 24 位背景色 SGR 片段（``48;2;r;g;b``）。"""
        red, green, blue = self.rgb(token)
        return f"48;2;{red};{green};{blue}"

    # -- 令牌列表 -----------------------------------------------------------
    def declared_tokens(self) -> tuple[str, ...]:
        """主题层声明的全量令牌（v3 表优先，旧 ``TOKENS`` 兼容）。"""
        for name in ("ALL_TOKENS", "V3_TOKENS"):
            value = getattr(self.theme, name, None)
            if value:
                return tuple(value)
        return tuple(self.theme.TOKENS)

    # -- 断言辅助 -----------------------------------------------------------
    def assert_no_ansi(self, text: str, label: str) -> None:
        """断言输出没有 ANSI 转义（``NO_COLOR`` 语义）。"""
        self.assertNotIn("\x1b[", str(text), f"{label} 仍有 ANSI：{text!r}")

    def assert_no_background(self, text: str, label: str) -> None:
        """断言输出没有背景色 ANSI（第 3.4 节：不得铺全屏底色）。"""
        self.assertNotIn("48;", str(text), f"{label} 输出了背景色 ANSI：{text!r}")

    def assert_fits(self, text: str, width: int, label: str) -> None:
        """断言每行显示宽度不超过 ``width``。"""
        for line in strip_ansi(text).splitlines():
            with self.subTest(line=line):
                self.assertLessEqual(
                    self.render._text_width(line), width, f"{label} 超宽：{line!r}"
                )

    # -- Header 入口 --------------------------------------------------------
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
            "width": width,
            "style": style if style is not None else self.style(False),
            "tagline": "v3 标语",
            "model_line": "⌁ test-model",
            "cwd": "/a/b/c/d",
            "welcome_commands": list(self.commands.COMMAND_HELP),
            "commands": list(self.commands.COMMAND_HELP),
            "session_line": "",
            "version": self.render.read_version(),
        }
        kwargs.update(extra)
        try:
            return str(call_with_supported_kwargs(fn, kwargs))
        except TypeError as exc:  # 参数形态不兼容时给出可定位的失败
            self.fail(f"{fn.__name__}() 调用失败：{exc}")

    # -- Editor 入口 --------------------------------------------------------
    def editor(self, text: str = "输入…", *, width: int = 60, style=None, **kwargs) -> str:
        """调用 ``render_editor``（仅传其签名支持的参数）。"""
        fn = getattr(self.render, "render_editor", None)
        if not callable(fn):
            self.fail("render_editor() 尚未实现（SPEC v3 第 8.1 节 / 第 12 节函数映射）")
        options: dict[str, object] = {
            "width": width,
            "style": style if style is not None else self.style(False),
            "working": False,
        }
        options.update(kwargs)
        accepted = {
            name: value
            for name, value in options.items()
            if name in inspect.signature(fn).parameters
        }
        return str(fn(text, **accepted))

    # -- 列宽算法 -----------------------------------------------------------
    def _column_width_function(self):
        """返回列宽算法函数（未提供则 ``None``）。"""
        for name in COLUMN_WIDTH_FUNCS:
            candidate = getattr(self.render, name, None)
            if callable(candidate):
                return candidate
        return None

    @staticmethod
    def _normalise_widths(result) -> tuple[int, int] | None:
        """把列宽函数返回值规整成 ``(left, right)``（允许附带 ``use_tips``）。"""
        if isinstance(result, dict):
            left, right = result.get("left"), result.get("right")
        else:
            values = list(result)
            if len(values) == 3 and isinstance(values[-1], bool):
                values = values[:2]
            if len(values) != 2:
                return None
            left, right = values
        if isinstance(left, bool) or isinstance(right, bool):
            return None
        if not isinstance(left, int) or not isinstance(right, int):
            return None
        return int(left), int(right)

    def _parse_columns(self, text: str) -> tuple[int, int] | None:
        """从 Header 输出里解析左右列宽（列之间固定 `` │ ``，4.1 节）。"""
        for line in strip_ansi(text).splitlines():
            if not (line.startswith("│") and line.endswith("│")):
                continue
            positions = [index for index, char in enumerate(line) if char == "│"]
            if len(positions) != 3:
                continue
            left = positions[1] - positions[0] - 2
            right = positions[2] - positions[1] - 2
            return left, right
        return None

    def column_widths(self, terminal_width: int) -> tuple[int, int]:
        """取列宽：优先直接调用算法函数，否则解析 Header 输出。

        规格 4.3 未固定函数名与返回顺序，因此以 Header 输出为准校正左右次序。
        """
        parsed = self._parse_columns(self.header(terminal_width))
        fn = self._column_width_function()
        if callable(fn):
            attempts: list[object] = []
            for argument in (terminal_width, terminal_width - 2):
                try:
                    result = self._normalise_widths(fn(argument))
                except Exception as exc:  # noqa: BLE001 - 测试里记录后统一报错
                    attempts.append(f"{argument} -> {type(exc).__name__}: {exc}")
                    continue
                if result is not None:
                    if parsed is not None and result != parsed and tuple(reversed(result)) == parsed:
                        return parsed
                    return result
                attempts.append(f"{argument} -> {result!r}")
            self.fail(f"{fn.__name__}() 未返回列宽对：{attempts}")
        if parsed is None:
            self.fail(
                f"既没有列宽函数（{', '.join(COLUMN_WIDTH_FUNCS)}），"
                f"也无法从 W={terminal_width} 的 Header 输出解析左右列"
            )
        return parsed

    # -- Logo ---------------------------------------------------------------
    def logo_rows(self) -> tuple[str, list[str]]:
        """返回 ``(常量名, 7 行 Logo)``；规格 4.6 要求固定 7 行 × 12 列。"""
        for name in LOGO_ATTRS:
            value = getattr(self.render, name, None)
            if isinstance(value, (list, tuple)) and len(value) == 7:
                rows = [str(row) for row in value]
                return name, rows
        self.fail(
            "未找到 7 行 Logo 常量（期望 "
            + " / ".join(LOGO_ATTRS)
            + "，见 SPEC v3 第 4.6 节）"
        )


class ThemeTokenTests(UiV3Case):
    """第 3 节：v3 令牌取值、背景规则与 ``NO_COLOR``。"""

    def test_v3_tokens_exist_with_exact_values(self) -> None:
        """3.1–3.3：每个 v3 令牌都存在，且色值与规格逐项一致。"""
        missing = [token for token in V3_TOKENS if token not in set(self.declared_tokens())]
        self.assertEqual(missing, [], f"主题缺少 v3 令牌：{missing}")

        mismatched = {
            token: (self.theme.hex_of(token).lower(), expected)
            for token, expected in V3_TOKENS.items()
            if self.theme.hex_of(token).lower() != expected
        }
        self.assertEqual(mismatched, {}, "v3 令牌色值与规格不一致（实际, 期望）")

    def test_token_table_covers_v3_tokens(self) -> None:
        """第 3 节：自检/文档用的 ``token_table`` 也覆盖 v3 令牌。"""
        table = {
            row[0]: row[1].lower() for row in self.theme.token_table(self.declared_tokens())
        }
        missing = [token for token in V3_TOKENS if token not in table]
        self.assertEqual(missing, [], f"token_table 缺少令牌：{missing}")

    def test_no_fullscreen_background_in_surfaces(self) -> None:
        """3.4：除用户消息/工具底色外，任何渲染都不输出背景 ANSI。"""
        style = self.style(True)
        surfaces = {
            "Header": self.header(120, style=style),
            "分区": self.render.render_sections(
                [self.render.Section("Skills", ["demo"])], width=120, style=style
            ),
            "警告树": self.render.render_warning_tree(
                [
                    {
                        "name": "demo",
                        "entries": [
                            {"path": "/p/skills/demo/SKILL.md", "selected": True, "note": "project"}
                        ],
                    }
                ],
                width=120,
                style=style,
            ),
            "助手消息": self.render.render_assistant_message("这是一段回答。", width=120, style=style),
            "性能条": self.render.render_perf_strip(
                {"ttft_s": 0.4, "tps": 20.0, "duration_s": 1.2}, width=120, style=style
            ),
            "Footer": self.render.render_footer_bar(
                model="m",
                cwd="/a/b/c/d",
                pending_todos=0,
                branch="main",
                used_tokens=400,
                limit_tokens=1000,
                width=120,
                style=style,
            ),
        }
        if callable(getattr(self.render, "render_editor", None)):
            surfaces["Editor"] = self.editor("输入…", style=style)
        for label, text in surfaces.items():
            with self.subTest(label=label):
                self.assert_no_background(text, label)
        # 全屏背景令牌即便保留，也不得出现在任何渲染里。
        if "bg" in self.theme.TOKENS:
            with self.subTest(label="bg 令牌"):
                self.assertNotIn(self.bg("bg"), "".join(surfaces.values()))

    def test_user_message_uses_user_message_bg(self) -> None:
        """6.1：用户消息必须使用 ``user_message_bg`` 整行底色。"""
        text = self.render.render_user_message("你好", width=40, style=self.style(True))
        self.assertIn(self.bg("user_message_bg"), text, "用户消息缺少 #213b49 整行底色")

    def test_tool_lines_only_use_tool_backgrounds(self) -> None:
        """6.3：工具行若使用底色，只能是 pending/success/error 三种工具底色。"""
        style = self.style(True)
        outputs = {
            "调用": self.render.tool_call_line("add_todo", style),
            "成功": self.render.tool_result_line(
                "add_todo", {"ok": True, "data": {"id": "1", "text": "x", "status": "done"}}, style
            ),
            "失败": self.render.tool_result_line(
                "add_todo", {"ok": False, "message": "失败"}, style
            ),
        }
        allowed = {
            self.bg("tool_pending_bg"),
            self.bg("tool_success_bg"),
            self.bg("tool_error_bg"),
        }
        for label, text in outputs.items():
            with self.subTest(label=label):
                if "48;" in text:
                    self.assertTrue(
                        any(sgr in text for sgr in allowed),
                        f"工具行出现了非工具底色：{text!r}",
                    )
                if "bg" in self.theme.TOKENS:
                    self.assertNotIn(self.bg("bg"), text, f"工具行使用了全屏背景令牌：{text!r}")

    def test_no_color_renders_zero_ansi_everywhere(self) -> None:
        """3.4 / 10.3：``NO_COLOR=1`` 时全部渲染 0 个 ANSI，布局仍可读。"""
        style = self.style()  # 由环境变量决定：NO_COLOR=1 → 关闭
        self.assertFalse(style.enabled, "NO_COLOR=1 未关闭颜色")

        surfaces = {
            "Header": self.header(120, style=style),
            "分区": self.render.render_sections(
                [self.render.Section("Skills", ["demo", "swarm"])], width=120, style=style
            ),
            "警告树": self.render.render_warning_tree(
                [{"name": "demo", "entries": [{"path": "/p/SKILL.md", "selected": False}]}],
                width=120,
                style=style,
            ),
            "用户消息": self.render.render_user_message("你好", width=40, style=style),
            "助手消息": self.render.render_assistant_message("你好呀。", width=40, style=style),
            "性能条": self.render.render_perf_strip(
                {"ttft_s": 0.4, "tps": 20.0}, width=120, style=style
            ),
            "Footer": self.render.render_footer_bar(
                model="m", cwd="/a/b/c/d", branch="main", used_tokens=400, limit_tokens=1000,
                width=120, style=style,
            ),
        }
        if callable(getattr(self.render, "render_editor", None)):
            surfaces["Editor"] = self.editor("输入…", style=style)
        for label, text in surfaces.items():
            with self.subTest(label=label):
                self.assert_no_ansi(text, label)


class HeaderTests(UiV3Case):
    """第 4 节：Header 结构、列宽、Logo、Welcome 卡片与宽度降级。"""

    def test_header_is_twelve_lines_at_120(self) -> None:
        """4.1：``W=120`` 时 Header 总高 = 顶边框 1 + 内容 10 + 底边框 1。"""
        text = self.header(120)
        lines = strip_ansi(text).rstrip("\n").splitlines()

        self.assertEqual(len(lines), 12, f"Header 高度不是 12 行：{lines}")
        self.assertTrue(lines[0].startswith("╭"), f"顶边框不是圆角：{lines[0]!r}")
        self.assertTrue(lines[0].endswith("╮"), f"顶边框不是圆角：{lines[0]!r}")
        self.assertEqual(lines[-1], "╰" + "─" * 118 + "╯", f"底边框不符：{lines[-1]!r}")
        for index, line in enumerate(lines[1:-1], start=1):
            with self.subTest(row=index):
                self.assertTrue(line.startswith("│"), f"第 {index} 行缺少左边框：{line!r}")
                self.assertTrue(line.endswith("│"), f"第 {index} 行缺少右边框：{line!r}")
                self.assertEqual(self.render._text_width(line), 120, f"第 {index} 行未按宽度补齐")

    def test_title_slot_has_brand_and_version(self) -> None:
        """4.2：顶边框标题位为 ``╭─── <品牌名> v<版本号> ─────``。"""
        version = self.render.read_version()
        self.assertTrue(version, "read_version() 未取到版本号，无法验证标题位")

        top = strip_ansi(self.header(120)).splitlines()[0]
        self.assertIn(self.render.ASSISTANT_NAME, top, f"标题位缺少品牌名：{top!r}")
        self.assertIn(f"v{version}", top, f"标题位缺少版本号：{top!r}")

        interior = top[1:-1]
        allowed = set("─ ") | set(self.render.ASSISTANT_NAME) | set(f"v{version}")
        extra = set(interior) - allowed
        self.assertEqual(extra, set(), f"标题位除品牌/版本/横线外还有字符：{extra}")

    def test_column_widths_at_100(self) -> None:
        """4.3：参考值 ``W=100 → inner=98 → right=27, left=68``。"""
        left, right = self.column_widths(100)
        self.assertEqual(
            (left, right), (68, 27), f"W=100 列宽应为 left=68/right=27，实际 {left, right}"
        )

    def test_column_widths_at_120(self) -> None:
        """4.3：``W=120 → inner=118 → right=28, left=87``（上限 28 生效）。"""
        left, right = self.column_widths(120)
        self.assertEqual(
            (left, right), (87, 28), f"W=120 列宽应为 left=87/right=28，实际 {left, right}"
        )

    def test_logo_is_seven_rows_of_twelve_with_four_glyph_rows(self) -> None:
        """4.6：Logo 7 行 × 12 列，图形 4 行（第 3–6 行），颜色只走 accent。"""
        name, rows = self.logo_rows()
        self.assertEqual(len(rows), 7)
        for index, row in enumerate(rows):
            with self.subTest(row=index):
                self.assertEqual(
                    self.render._text_width(row), 12, f"{name} 第 {index} 行不是 12 列：{row!r}"
                )
        glyph_rows = [index for index, row in enumerate(rows) if row.strip()]
        self.assertEqual(glyph_rows, [2, 3, 4, 5], f"{name} 图形行应为第 3–6 行：{glyph_rows}")

        raw = self.header(120, style=self.style(True))
        plain = strip_ansi(raw)
        for index in glyph_rows:
            marker = rows[index].rstrip()
            self.assertIn(marker, plain, f"Header 未渲染 Logo 第 {index + 1} 行：{marker!r}")
            for line in raw.splitlines():
                if marker in strip_ansi(line):
                    self.assertIn(self.fg("accent"), line, f"Logo 第 {index + 1} 行未使用 accent")

    def test_welcome_card_lists_command_names_only(self) -> None:
        """4.5：Welcome 卡片最多 4 条命令，只显示名称，不显示描述。"""
        plain = strip_ansi(self.header(120))
        lines = plain.splitlines()

        self.assertIn("Welcome", plain, "Header 缺少 Welcome 标签")
        self.assertIn("Commands", plain, "Header 缺少 Commands 标签")
        self.assertTrue(
            any("Ask" in line and self.render.ASSISTANT_NAME in line for line in lines),
            f"Header 缺少 ``Ask <品牌名> anything`` 提示：{lines}",
        )

        known = {name for name, _ in self.commands.COMMAND_HELP}
        shown = set(re.findall(r"/([a-z]+)", plain)) & known
        self.assertTrue(shown, f"Welcome 卡片没有任何命令名：{lines}")
        self.assertLessEqual(len(shown), 4, f"Welcome 卡片超过 4 条命令：{sorted(shown)}")

        for name, description in self.commands.COMMAND_HELP:
            with self.subTest(command=name):
                self.assertNotIn(description, plain, f"Welcome 卡片展示了 /{name} 的描述")

    def test_header_omits_session_state(self) -> None:
        """4.4：待办数、轮次、会话状态移入 footer，不进 Header。"""
        plain = strip_ansi(self.header(120, session_line="待办 3 · 轮次 2"))
        self.assertNotIn("会话状态", plain)
        self.assertNotIn("轮次", plain)
        self.assertNotIn("待办", plain)

    def test_medium_header_stacks_card_under_logo(self) -> None:
        """10.2 / 4.1：``70–99`` 列时右列卡片堆叠到左列下方。"""
        raw = strip_ansi(self.header(90))
        lines = raw.splitlines()
        self.assertTrue(any("╭" in line for line in lines), "90 列仍应画边框")
        self.assertIn("Welcome", raw)

        logo_markers = [row.rstrip() for row in self.logo_rows()[1] if row.strip()]
        welcome_line = next(line for line in lines if "Welcome" in line)
        for marker in logo_markers:
            with self.subTest(marker=marker):
                self.assertNotIn(marker, welcome_line, "90 列 Welcome 卡片仍与 Logo 并排")

        logo_positions = [i for i, line in enumerate(lines) if any(m in line for m in logo_markers)]
        welcome_position = lines.index(welcome_line)
        self.assertTrue(logo_positions, "90 列 Header 未渲染 Logo")
        self.assertLess(max(logo_positions), welcome_position, "90 列 Welcome 卡片未堆叠在 Logo 下方")

    def test_narrow_header_is_plain_text(self) -> None:
        """10.2：``<70`` 列退化为纯文本行序列，不画边框。"""
        text = self.header(60)
        plain = strip_ansi(text)
        for char in BOX_CORNERS + ("│",):
            with self.subTest(char=char):
                self.assertNotIn(char, plain, f"60 列仍画线框 {char!r}：{plain!r}")
        self.assertIn(self.render.ASSISTANT_NAME, plain, "窄屏仍应保留品牌名")
        self.assertTrue(any(ch in plain for ch in "█▄"), f"窄屏应保留纯文本 Logo：{plain!r}")

    def test_header_renders_verticals_with_rounded_corners(self) -> None:
        """4.2：边框字符必须是 ``╭ ╮ ╰ ╯ ─ │``（圆角，不是 ``┌``）。"""
        plain = strip_ansi(self.header(120))
        for char in ("╭", "╮", "╰", "╯", "─", "│"):
            self.assertIn(char, plain, f"Header 缺少边框字符 {char!r}")
        for char in ("┌", "┐", "└", "┘"):
            self.assertNotIn(char, plain, f"Header 仍使用旧线框字符 {char!r}")


class SectionTests(UiV3Case):
    """第 5.1 节：资源分区渲染规则。"""

    def sections(self, items_by_label: dict[str, list[str]], width: int = 120) -> str:
        """按 ``{标签: 条目}`` 构造 ``Section`` 并渲染。"""
        payload = [self.render.Section(label, items) for label, items in items_by_label.items()]
        return self.render.render_sections(payload, width=width, style=self.style(False))

    def test_names_are_comma_separated_on_one_line(self) -> None:
        """5.1：名称逗号分隔、一行排布、标签加方括号。"""
        text = self.sections(
            {"Skills": ["demo", "swarm"], "Prompts": ["writing", "review"]}
        )
        lines = text.splitlines()

        self.assertTrue(lines[0].startswith("[Skills] "), f"标签格式不符：{lines[0]!r}")
        self.assertIn("demo, swarm", lines[0], f"名称未逗号分隔：{lines[0]!r}")
        self.assertTrue(any("[Prompts] writing, review" in line for line in lines), text)

    def test_empty_sections_are_hidden(self) -> None:
        """5.1：只有空注册表整区隐藏，不得输出空标题占位行。"""
        text = self.sections({"Skills": ["demo"], "Prompts": [], "Extensions": []})
        self.assertIn("[Skills]", text)
        self.assertNotIn("[Prompts]", text, f"空分区仍输出标题：{text!r}")
        self.assertNotIn("[Extensions]", text, f"空分区仍输出标题：{text!r}")

        self.assertEqual(self.sections({"Skills": [], "Prompts": []}), "")

    def test_overflow_shows_plus_count(self) -> None:
        """5.1：超宽换行续排，两行仍放不下时以 ``+N`` 提示。"""
        items = [
            "alpha-skill",
            "beta-skill",
            "gamma-skill",
            "delta-skill",
            "epsilon-skill",
            "zeta-skill",
            "eta-skill",
            "theta-skill",
        ]
        text = self.sections({"Skills": items}, width=40)
        match = re.search(r"\+(\d+)", text)
        self.assertIsNotNone(match, f"超宽分区缺少 +N 提示：{text!r}")
        assert match is not None  # 供类型检查器收窄
        self.assertGreater(int(match.group(1)), 0)
        self.assert_fits(text, 40, "分区")

    def test_label_is_dim_and_names_are_accent(self) -> None:
        """5.1：标签 dim、名称 accent（颜色只取主题令牌）。"""
        text = self.render.render_sections(
            [self.render.Section("Skills", ["demo"])], width=120, style=self.style(True)
        )
        line = text.splitlines()[0]
        self.assertIn(self.fg("dim"), line, f"分区标签未使用 dim 令牌：{line!r}")
        self.assertIn(self.fg("accent"), line, f"分区名称未使用 accent 令牌：{line!r}")


class WarningTreeTests(UiV3Case):
    """第 5.3 节：Skill warnings 汇总行与明细缩进。"""

    def warnings(self, style=None, width: int = 100) -> str:
        """渲染一组同名冲突警告（沿用 ``render_warning_tree`` 现有入参契约）。"""
        payload = [
            {
                "name": "demo",
                "entries": [
                    {"path": "C:/proj/skills/demo/SKILL.md", "selected": True, "note": "project"},
                    {"path": "C:/home/skills/demo/SKILL.md", "selected": False, "note": "user"},
                ],
            }
        ]
        return self.render.render_warning_tree(
            payload, width=width, style=style if style is not None else self.style(False)
        )

    def test_summary_line_and_detail_indentation(self) -> None:
        """5.3：``[Skill warnings]`` 标签、``⚠ N skill warning:`` 汇总、明细缩进 2 空格。"""
        text = self.warnings()
        lines = text.splitlines()

        self.assertIn("[Skill warnings]", text, f"缺少警告标签：{text!r}")
        summary = next((line for line in lines if "⚠" in line), None)
        self.assertIsNotNone(summary, f"缺少 ⚠ 汇总行：{text!r}")
        assert summary is not None  # 供类型检查器收窄
        match = re.search(r"⚠\s*(\d+)\s*skill warning", summary)
        self.assertIsNotNone(match, f"汇总行格式不符：{summary!r}")
        assert match is not None  # 供类型检查器收窄
        self.assertGreater(int(match.group(1)), 0, f"汇总数量应大于 0：{summary!r}")

        summary_index = lines.index(summary)
        details = lines[summary_index + 1 :]
        self.assertTrue(details, f"汇总行后缺少明细：{text!r}")
        for index, line in enumerate(details):
            with self.subTest(row=index):
                self.assertTrue(line.startswith("  "), f"明细行未缩进 2 空格：{line!r}")
                self.assertIn("×", line, f"明细行未以 × 开头：{line!r}")

    def test_skipped_entry_is_marked_dim(self) -> None:
        """5.3：跳过项附 ``(skipped)``，路径用 dim 令牌。"""
        text = self.warnings(style=self.style(True))
        skipped = [line for line in text.splitlines() if "(skipped)" in line]
        self.assertEqual(len(skipped), 1, f"跳过标记数量不符：{text!r}")
        self.assertIn("C:/home/skills/demo/SKILL.md", skipped[0])
        self.assertNotIn("(skipped)", "\n".join(
            line for line in text.splitlines() if "C:/proj/skills/demo/SKILL.md" in line
        ))
        self.assertIn(self.fg("dim"), skipped[0], f"跳过路径未使用 dim 令牌：{skipped[0]!r}")

    def test_summary_uses_warning_color(self) -> None:
        """5.3：``⚠ N skill warning:`` 汇总行使用 warning 色。"""
        text = self.warnings(style=self.style(True))
        summary = next((line for line in text.splitlines() if "⚠" in line), None)
        self.assertIsNotNone(summary, f"缺少 ⚠ 汇总行：{text!r}")
        assert summary is not None  # 供类型检查器收窄
        self.assertIn(self.fg("warning"), summary, f"汇总行未使用 warning 色：{summary!r}")

    def test_empty_warnings_are_hidden(self) -> None:
        """5.3：无冲突时整区隐藏。"""
        self.assertEqual(self.render.render_warning_tree([], style=self.style(False)), "")


class MessageTests(UiV3Case):
    """第 6 节：用户消息整行底色 + Copy，助手消息常规字重。"""

    def test_user_message_full_width_background_with_padding(self) -> None:
        """6.1：整行底色、左右各 1 空格、按显示宽度铺满。

        ``[Copy]`` 可能单独成行（6.1 节“最后一行下方”），该行不参与整行底色断言。
        """
        width = 40
        body_text = (
            "你好世界，这是一段需要折行的测试文本，用来验证整行底色与左右各一个空格的 "
            "padding 在四十列宽度下是否铺满。"
        )
        text = self.render.render_user_message(
            body_text, width=width, style=self.style(True)
        )
        lines = text.splitlines()
        body = [line for line in lines if "[Copy]" not in line]
        self.assertGreaterEqual(len(body), 2, f"长文本应折行：{text!r}")

        background = self.bg("user_message_bg")
        for line in body:
            plain = strip_ansi(line)
            with self.subTest(line=plain):
                self.assertIn(background, line, f"用户消息行缺少整行底色：{line!r}")
                self.assertRegex(
                    line[-10:], r"\x1b\[[0-9;]*m$", f"用户消息底色未收尾（复位缺失）：{line!r}"
                )
                self.assertEqual(
                    self.render._text_width(plain), width, f"用户消息未铺满整行：{plain!r}"
                )
                self.assertTrue(plain.startswith(" "), f"用户消息缺少左 padding：{plain!r}")
                self.assertTrue(plain.endswith(" "), f"用户消息缺少右 padding：{plain!r}")

    def test_user_message_copy_is_bottom_right(self) -> None:
        """6.1 / 6.4：``[Copy]`` 在消息块最后一行右对齐。"""
        text = self.render.render_user_message("你好", width=40, style=self.style(False))
        lines = text.splitlines()
        copies = [line for line in lines if "[Copy]" in line]
        self.assertEqual(len(copies), 1, f"[Copy] 数量不符：{text!r}")
        self.assertIn("[Copy]", lines[-1], "[Copy] 不在最后一行")
        self.assertTrue(lines[-1].rstrip().endswith("[Copy]"), f"[Copy] 未右对齐：{lines[-1]!r}")

    def test_assistant_message_has_no_bold_or_header(self) -> None:
        """6.2：助手消息无标题头、不整体 bold。"""
        text = self.render.render_assistant_message(
            "这是一段回答。\n第二行内容。", width=60, style=self.style(True)
        )
        self.assertNotIn("\x1b[1m", text, f"助手消息被整体加粗：{text!r}")
        self.assertNotIn("私人助理", text, f"助手消息出现标题头：{text!r}")
        self.assert_no_background(text, "助手消息")
        self.assertIn("这是一段回答。", text)
        self.assertIn("第二行内容。", text)
        self.assert_fits(text, 60, "助手消息")

    def test_assistant_message_dims_nothing_padded(self) -> None:
        """6.2：助手正文不得用 dim/muted 整体套色（正文应为常规前景）。"""
        text = self.render.render_assistant_message("回答正文", width=60, style=self.style(True))
        self.assertNotIn(self.fg("muted"), text, f"助手正文被套成 muted：{text!r}")
        self.assertNotIn(self.fg("dim"), text, f"助手正文被套成 dim：{text!r}")


class EditorTests(UiV3Case):
    """第 8.1 节：Editor 静态边框、提示符、左缩进与 working spinner。"""

    def test_editor_has_rounded_frame_prompt_and_inset(self) -> None:
        """8.1：圆角框、``>`` 提示符、左缩进 2 列。"""
        text = self.editor("你好", width=60)
        lines = text.splitlines()
        self.assertGreaterEqual(len(lines), 3, f"Editor 至少 3 行：{text!r}")
        self.assertTrue(lines[0].lstrip().startswith("╭"), f"上边框不是圆角：{lines[0]!r}")
        self.assertIn("╮", lines[0])
        self.assertIn("╰", lines[-1])
        self.assertIn("╯", lines[-1])

        for line in lines:
            with self.subTest(line=line):
                self.assertTrue(line.startswith("  "), f"Editor 未左缩进 2 列：{line!r}")
        self.assertTrue(
            any(line[2:].startswith("│ > ") for line in lines),
            f"Editor 缺少 ``│ > `` 提示符：{text!r}",
        )

        inset = getattr(self.render, "EDITOR_FRAME_LEFT_INSET", 2)
        self.assertEqual(inset, 2, "EDITOR_FRAME_LEFT_INSET 必须为 2（8.1 节）")
        self.assert_fits(text, 60, "Editor")

    def test_editor_working_state_shows_spinner_text(self) -> None:
        """8.1 / 15：``working=True`` 时上边框出现 working spinner 文案。"""
        text = self.editor("处理中", width=60, working=True)
        first = text.splitlines()[0]
        self.assertIn("working", first, f"working 态缺少 spinner 文案：{first!r}")
        self.assertRegex(first, r"╭─\s*\S+\s+working", "上边框缺少 ``╭─ <spinner> working`` 结构")


class MetricsTests(UiV3Case):
    """第 9 节：性能条字段与上下文上限。"""

    def test_perf_strip_shows_ttft_and_tps(self) -> None:
        """9.1 / 9.2 / 9.4：有 TTFT/TPS 数据时必须显示。"""
        text = self.render.render_perf_strip(
            {"ttft_s": 0.42, "tps": 37.5, "duration_s": 1.2, "input": 100, "output": 50},
            width=100,
            style=self.style(False),
        )
        self.assertIn("TTFT", text, f"性能条缺少 TTFT：{text!r}")
        self.assertIn("TPS", text, f"性能条缺少 TPS：{text!r}")
        self.assertRegex(text, r"TTFT\D*\d", "TTFT 未带数值")
        self.assertRegex(text, r"TPS\D*\d", "TPS 未带数值")
        self.assertIn("⬆", text)
        self.assertIn("⬇", text)

    def test_perf_strip_omits_missing_fields(self) -> None:
        """9.1 / 9.2 / 9.4：缺字段省略，不显示 0，也不伪造。

        9.2 规定 ``TPS = 输出 token / 生成耗时``，所以只要 output 与 duration 都在
        就应该算出 TPS；要验证“省略”必须真的去掉其中一个来源字段。
        """
        without_tps = self.render.render_perf_strip(
            {"input": 40, "output": 20}, width=100, style=self.style(False)
        )
        self.assertNotIn("TTFT", without_tps, f"无 TTFT 数据仍显示 TTFT：{without_tps!r}")
        self.assertNotIn("TPS", without_tps, f"无耗时数据仍显示 TPS：{without_tps!r}")
        self.assertNotIn("0.0", without_tps, f"缺字段时出现了伪造的 0：{without_tps!r}")

        # 有耗时但缺 output：无法按 9.2 计算 TPS，应省略。
        without_output = self.render.render_perf_strip(
            {"duration_s": 1.2, "input": 40}, width=100, style=self.style(False)
        )
        self.assertNotIn("TPS", without_output, f"缺 output 仍显示 TPS：{without_output!r}")
        self.assertIn("✓ 1.2s", without_output, f"耗时字段不应被连带省略：{without_output!r}")

        zero = self.render.render_perf_strip(
            {"ttft_s": 0, "tps": 0, "duration_s": 1.0}, width=100, style=self.style(False)
        )
        self.assertNotIn("TTFT", zero, f"TTFT=0 不应显示：{zero!r}")
        self.assertNotIn("TPS", zero, f"TPS=0 不应显示：{zero!r}")

        self.assertEqual(self.render.render_perf_strip({}, style=self.style(False)), "")

    def footer(self, *, used: int | None, limit: int | None, style=None) -> str:
        """渲染 footer 首行（上下文占用）。"""
        text = self.render.render_footer_bar(
            model="m",
            cwd="/a/b/c/d",
            pending_todos=0,
            branch="main",
            used_tokens=used,
            limit_tokens=limit,
            width=120,
            style=style if style is not None else self.style(True),
        )
        return text.splitlines()[0]

    def test_context_over_70_percent_uses_warning_color(self) -> None:
        """7.3：上下文占用 >70% 用 warning 色。"""
        line = self.footer(used=750, limit=1000)
        self.assertIn("75.0%", line, f"footer 未显示占用百分比：{line!r}")
        self.assertIn(self.fg("warning"), line, f"75% 未使用 warning 色：{line!r}")
        self.assertNotIn(self.fg("error"), line, f"75% 不应使用 error 色：{line!r}")

    def test_context_over_90_percent_uses_error_color(self) -> None:
        """7.3：上下文占用 >90% 用 error 色。"""
        line = self.footer(used=950, limit=1000)
        self.assertIn("95.0%", line, f"footer 未显示占用百分比：{line!r}")
        self.assertIn(self.fg("error"), line, f"95% 未使用 error 色：{line!r}")

    def test_context_normal_range_has_no_warning(self) -> None:
        """7.3：占用正常时百分比不着 warning/error 色。"""
        line = self.footer(used=500, limit=1000)
        self.assertIn("50.0%", line)
        self.assertNotIn(self.fg("warning"), line, f"50% 不应使用 warning 色：{line!r}")
        self.assertNotIn(self.fg("error"), line, f"50% 不应使用 error 色：{line!r}")

    def test_unknown_context_limit_hides_percentage(self) -> None:
        """9.3：上限未知时只显示已用 token，不显示百分比和 ``/limit``。"""
        line = self.footer(used=5000, limit=None)
        self.assertNotIn("%", line, f"未知上限仍显示百分比：{line!r}")
        self.assertIn("≡", line, f"未知上限仍应显示已用 token：{line!r}")
        self.assertRegex(line, r"5(?:\.0k|k|000)", f"未知上限未显示已用 token：{line!r}")


class WidthTests(UiV3Case):
    """第 10.1 节：显示宽度、截断与折行。"""

    def test_text_width_counts_cjk_as_two_columns(self) -> None:
        """10.1：中文/全角符号按 2 列，ASCII 按 1 列。"""
        cases = {
            "abc": 3,
            "中文": 4,
            "，。": 4,
            "a中b": 4,
            "😀": 2,
            "中😀a": 5,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(
                    self.render._text_width(text), expected, f"{text!r} 显示宽度不符"
                )

    def test_text_width_ignores_ansi(self) -> None:
        """10.1：宽高计算忽略 ANSI 转义。"""
        colored = f"{self.theme.ansi('accent')}中文{self.theme.ANSI_RESET}"
        self.assertEqual(self.render._text_width(colored), 4)

    def test_truncate_never_splits_cjk(self) -> None:
        """10.1：截断按显示宽度进行，不产生半个字符。"""
        text = "中文测试内容"
        for limit in (2, 3, 4, 5, 7):
            with self.subTest(limit=limit):
                result = self.render._truncate(text, limit)
                self.assertLessEqual(self.render._text_width(result), limit)
                if self.render._text_width(text) > limit:
                    self.assertTrue(result.endswith("…"), f"截断缺少省略号：{result!r}")
                self.assertEqual(result, result.encode("utf-8").decode("utf-8"), "出现半个字符")
                # 不允许出现截断后才发现字符被拆（宽度仍是 2 的倍数时不应多出半个）
                for char in strip_ansi(result):
                    self.assertNotEqual(ord(char), 0xFFFD, f"截断产生替换字符：{result!r}")

        self.assertEqual(self.render._truncate(text, 20), text, "未超宽不应截断")
        self.assertEqual(self.render._text_width(self.render._truncate("中文", 3)), 3)

    def test_wrap_text_keeps_cjk_whole(self) -> None:
        """10.1：折行按显示宽度，中文不在字中间断开。"""
        self.assertEqual(
            self.render._wrap_text("你好世界", 4), ["你好", "世界"], "中文折行不对"
        )
        self.assertEqual(self.render._wrap_text("中文abc", 4), ["中文", "abc"])

        long_text = "这是一段没有空格的中文文本"
        lines = self.render._wrap_text(long_text, 10)
        self.assertEqual("".join(lines), long_text, "折行后内容丢失")
        for line in lines:
            with self.subTest(line=line):
                self.assertLessEqual(self.render._text_width(line), 10, f"折行超宽：{line!r}")

    def test_pad_uses_display_width(self) -> None:
        """10.1：``_pad`` 按显示宽度补齐，中文不按字符数算。"""
        self.assertEqual(self.render._pad("中文", 6), "中文  ")
        self.assertEqual(self.render._pad("中文", 6, "right"), "  中文")
        self.assertEqual(self.render._text_width(self.render._pad("中文", 6)), 6)


class FooterDedupTests(UiV3Case):
    """7.1 / 7.3（L1）：环境不变时整块 footer 只打印一次，状态变化时刷新状态行。"""

    def run_repl(self, inputs: list[str], *, reply: str = "收到。") -> list[str]:
        """驱动 ``cli.app._run_repl``，返回每次 ``print()`` 的文本。"""
        cli_app = importlib.import_module("cli.app")
        calls: list[str] = []

        def fake_print(*args: object, **kwargs: object) -> None:
            del kwargs  # 只关心打印内容
            if args:
                calls.append(str(args[0]))

        with patch.object(cli_app, "_is_configured", return_value=True), patch.object(
            cli_app, "_online_state", return_value=None
        ), patch.object(cli_app, "_startup_notice", return_value=None), patch.object(
            cli_app, "_pending_todo_count", return_value=0
        ), patch.object(
            cli_app, "run_agent", return_value=reply
        ), patch.object(
            cli_app, "_usage_snapshot", return_value={}
        ), patch.object(
            self.render, "terminal_width", return_value=120
        ), patch(
            "builtins.print", side_effect=fake_print
        ), patch(
            "builtins.input", side_effect=list(inputs)
        ):
            exit_code = cli_app._run_repl(self.render.Style(enabled=False))

        self.assertEqual(exit_code, 0, f"REPL 未正常退出：{calls!r}")
        return calls

    def status_calls(self, calls: list[str]) -> list[str]:
        """footer 首行（状态行）打印记录：每轮输入前一行，共 N 次。"""
        return [
            text
            for text in calls
            if any(line.startswith("🤖") for line in text.splitlines())
        ]

    def block_calls(self, calls: list[str]) -> list[str]:
        """整块 footer：状态行 + cwd / 模型行 / 环境行（多行，规格 7.1）。"""
        return [text for text in self.status_calls(calls) if len(text.splitlines()) > 1]

    def test_identical_state_prints_footer_once(self) -> None:
        """7.1：连续两轮相同状态时整块 footer 只打印一次，其余轮次只刷新状态行。"""
        calls = self.run_repl(["/help", "/help", "/exit"])

        blocks = self.block_calls(calls)
        self.assertEqual(
            len(blocks), 1, f"相同状态重复打印整块 footer（{len(blocks)} 次）：{blocks!r}"
        )
        statuses = self.status_calls(calls)
        self.assertEqual(
            len(statuses), 3, f"每轮应打印一次状态行（{len(statuses)} 次）：{statuses!r}"
        )
        # 整块之外的状态行必须只有单行（不得重复 cwd / 模型 / 环境行）。
        for text in statuses:
            if text != blocks[0]:
                self.assertEqual(
                    len(text.splitlines()), 1, f"重复打印了整块 footer：{text!r}"
                )

    def test_state_change_refreshes_footer(self) -> None:
        """7.1：本轮结束后状态变化（``✓ done``），状态行必须刷新。"""
        calls = self.run_repl(["你好", "/exit"], reply="收到。")

        blocks = self.block_calls(calls)
        statuses = self.status_calls(calls)
        self.assertEqual(len(blocks), 1, f"整块 footer 不应重复：{blocks!r}")
        self.assertEqual(len(statuses), 2, f"每轮应打印一次状态行：{statuses!r}")
        self.assertNotIn("✓ done", statuses[0], f"首轮状态行不应包含完成态：{statuses[0]!r}")
        self.assertIn(
            "✓ done", statuses[-1], f"状态变化后状态行未刷新：{statuses[-1]!r}"
        )
        self.assertIn("收到。", "\n".join(calls), "回复未输出")


if __name__ == "__main__":
    unittest.main()
