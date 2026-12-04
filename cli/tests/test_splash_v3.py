"""F2/F3/F4 验收：启动页、欢迎面板与底部状态栏的纯文本降级。

说明（依据 ``SPEC-CLI-v3.md`` 4.2 / 4.3 / 4.4 与 4.1 验收）：
- ``NO_COLOR=1`` 时三处展示都不得出现 ANSI 转义；
- 一次性模式（``personal-agent "..."``）不打印 splash，也不打印 footer；
- 终端过窄时 splash 自动精简为两行；
- splash 的 logo 与文案不含网关 Key / 鉴权信息；
- 面板命令表与 ``/help`` 同源，网关/模型异常只以可读提示出现。

全部用例走临时 ``DATA_DIR``，且把网关指向 ``127.0.0.1:1``（无服务监听、立即拒绝），
不在测试里访问真实网络。
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

GATEWAY_URL = "http://127.0.0.1:1/v1"
GATEWAY_KEY = "{{SECRET_su8l9tw5}}"
MODEL_NAME = "splash-test-model"

_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MAGPIE_BASE_URL",
    "MAGPIE_API_KEY",
    "MAGPIE_CALLER_ID",
    "DEFAULT_MODEL",
    "AGENT_MODEL",
    "DATA_DIR",
    "LOG_LEVEL",
    "HISTORY_LIMIT",
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
    "COLOR",
)

ANSI_PATTERN = re.compile(r"\x1b\[")
# Rich 面板的边框字符：纯文本降级时不允许出现。
BOX_CHARS = ("╭", "╮", "╰", "╯", "│", "─", "┌", "┐", "└", "┘")


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


def isolate_env(test_case: unittest.TestCase, **overrides: str) -> None:
    """清空相关环境变量后再写入本次用例需要的值。"""
    env = patch.dict(os.environ, {}, clear=False)
    env.start()
    test_case.addCleanup(env.stop)
    for name in _ENV_KEYS:
        os.environ.pop(name, None)
    for key, value in overrides.items():
        if value is not None:
            os.environ[key] = value


class _FakeTty(io.StringIO):
    """伪装成终端的输出流：让 ``use_rich`` 的 isatty 分支可达。"""

    def isatty(self) -> bool:  # noqa: D102 - 仅为测试提供最小实现
        return True


class _RenderCase(unittest.TestCase):
    """公共装置：临时 DATA_DIR、NO_COLOR 与网关地址。"""

    def setUp(self) -> None:
        self.render = require_module(self, "cli.render")
        self.commands = require_module(self, "cli.commands")

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-f2-splash-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        isolate_env(
            self,
            DATA_DIR=str(self.tmp_dir),
            NO_COLOR="1",
            LOG_LEVEL="WARNING",
            MAGPIE_BASE_URL=GATEWAY_URL,
            MAGPIE_API_KEY=GATEWAY_KEY,
            MAGPIE_CALLER_ID="splash-test-caller",
            DEFAULT_MODEL=MODEL_NAME,
        )
        self.style = self.render.Style(enabled=False)
        self.command_names = [name for name, _ in self.commands.COMMAND_HELP]

    def assert_no_ansi(self, text: str, label: str) -> None:
        match = ANSI_PATTERN.search(text)
        self.assertIsNone(
            match, f"{label} 在 NO_COLOR 下仍含 ANSI 转义：{text!r}"
        )


class NoColorTests(_RenderCase):
    """规格 4.2 / 4.4：``NO_COLOR`` 关闭全部颜色，三处展示都退化为纯文本。"""

    def setUp(self) -> None:
        super().setUp()
        # 不显式传 enabled：颜色开关必须由 NO_COLOR 环境变量决定。
        self.env_style = self.render.Style()
        self.assertIs(self.env_style.enabled, False, "NO_COLOR=1 未关闭颜色")

    def test_splash_has_no_ansi_when_no_color(self) -> None:
        text = self.render.render_splash(
            MODEL_NAME, "/tmp/splash-project", 3, self.command_names, self.env_style
        )
        self.assert_no_ansi(text, "启动页")

    def test_welcome_panel_has_no_ansi_when_no_color(self) -> None:
        text = self.render.render_welcome_panel(
            MODEL_NAME,
            "/tmp/splash-project",
            3,
            2,
            self.commands.COMMAND_HELP,
            "网关未连接",
            self.env_style,
        )
        self.assert_no_ansi(text, "欢迎面板")

    def test_footer_has_no_ansi_when_no_color(self) -> None:
        text = self.render.render_status_bar(
            MODEL_NAME,
            "/tmp/splash-project",
            3,
            self.env_style,
            git_branch="main",
            tokens=88,
        )
        self.assert_no_ansi(text, "底部状态栏")

    def test_use_rich_disabled_by_no_color_even_on_tty(self) -> None:
        """NO_COLOR 优先于 TTY：即便输出是终端也不走富文本。"""
        with patch.object(self.render, "_RICH_AVAILABLE", True), patch(
            "sys.stdout", new=_FakeTty()
        ):
            with patch.dict(os.environ, {"NO_COLOR": "1"}):
                self.assertIs(self.render.use_rich(), False, "NO_COLOR 下仍启用了 Rich")
            os.environ.pop("NO_COLOR", None)
            os.environ.pop("COLOR", None)
            self.assertIs(
                self.render.use_rich(), True, "允许颜色 + TTY 时应可走 Rich（否则降级测试无意义）"
            )


class SplashTests(_RenderCase):
    """规格 4.2：启动品牌页内容、窄终端精简与脱敏。"""

    def splash(self, *, width: int = 100, pending: int = 3, names=None, cwd="/tmp/splash-project") -> str:
        with patch.object(self.render, "terminal_width", return_value=width):
            return self.render.render_splash(
                MODEL_NAME,
                cwd,
                pending,
                self.command_names if names is None else names,
                self.style,
            )

    def test_splash_contains_tagline_key_info_and_command_preview(self) -> None:
        """4.2：标语、模型/目录/待办信息行与命令速览齐全。"""
        text = self.splash()

        self.assertIn(self.render.SPLASH_TAGLINE, text, f"启动页缺少标语：{text!r}")
        self.assertIn(MODEL_NAME, text, f"启动页缺少当前模型：{text!r}")
        self.assertIn("/tmp/splash-project", text, f"启动页缺少工作目录：{text!r}")
        self.assertIn("3", text, f"启动页缺少待办数：{text!r}")
        # 规格 4.2 列出的命令速览必须全部出现（与 /help 同源）。
        for name in ("help", "models", "model", "usage", "todos", "memory", "clear", "exit"):
            with self.subTest(command=name):
                self.assertRegex(
                    text, rf"(?<!/){re.escape('/' + name)}(?![\w])", f"启动页缺少 /{name} 速览"
                )
        self.assertGreaterEqual(
            len(text.splitlines()), 5, f"宽终端启动页应含 logo 多行：{text!r}"
        )

    def test_narrow_terminal_collapses_splash_to_two_lines(self) -> None:
        """4.2：终端过窄时启动页精简为两行，且仍保留模型与待办。"""
        text = self.splash(width=40)
        lines = [line for line in text.splitlines() if line.strip()]

        self.assertEqual(len(lines), 2, f"窄终端启动页未精简为两行：{text!r}")
        self.assertIn(MODEL_NAME, text, f"窄终端启动页缺少模型：{text!r}")
        self.assertIn("待办", text, f"窄终端启动页缺少待办信息：{text!r}")
        # 窄终端不画 logo 图形。
        for fragment in ("o   o", "\\___/", "-\"\"\"\"-"):
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, text, f"窄终端仍在画 logo：{text!r}")

    def test_splash_without_command_names_omits_preview(self) -> None:
        """4.2：未提供命令名时不硬编码命令速览（避免与 /help 分叉）。"""
        text = self.splash(names=[])

        self.assertNotIn("命令速览", text, f"未给命令名仍输出速览：{text!r}")
        self.assertIn(self.render.SPLASH_TAGLINE, text)

    def test_splash_does_not_leak_gateway_secrets(self) -> None:
        """4.2：logo 与文案不写入任何 Key / 网关鉴权信息。"""
        text = self.splash()

        self.assertNotIn(GATEWAY_KEY, text, "启动页泄漏了完整 Key")
        self.assertNotIn("Bearer", text, "启动页出现了鉴权头字样")
        self.assertNotIn("Authorization", text, "启动页出现了鉴权头字样")

    def test_splash_uses_assistant_brand_name(self) -> None:
        """4.2：启动页给出助理标识（占位名称也可，需稳定可断言）。"""
        text = self.splash()
        self.assertIn(self.render.ASSISTANT_NAME, text, f"启动页缺少助理标识：{text!r}")


class WelcomePanelTests(_RenderCase):
    """规格 4.3：会话状态 + 命令面板，命令与 /help 同源，异常以提示展示。"""

    def panel(self, *, notice=None, turns: int = 2, rich: bool = False, width: int = 100) -> str:
        with patch.object(self.render, "_RICH_AVAILABLE", rich), patch.object(
            self.render, "terminal_width", return_value=width
        ):
            return self.render.render_welcome_panel(
                MODEL_NAME,
                "/tmp/splash-project",
                3,
                turns,
                self.commands.COMMAND_HELP,
                notice,
                self.style,
            )

    def test_panel_shows_session_state(self) -> None:
        """4.3：面板展示模型、目录、待办数与本轮轮次。"""
        text = self.panel(turns=2)

        for expected in (MODEL_NAME, "/tmp/splash-project", "待办", "轮次", "2"):
            with self.subTest(expected=expected):
                self.assertIn(expected, text, f"面板缺少会话状态字段 {expected}：{text!r}")

    def test_panel_commands_match_help_source(self) -> None:
        """4.3：面板命令集合与 ``/help`` 完全一致，避免两处文案分叉。"""
        panel = self.panel()
        help_output = self.commands.dispatch_command("/help")

        expected = {name for name, _ in self.commands.COMMAND_HELP}
        panel_commands = set(re.findall(r"/([a-z]+)", panel))
        help_commands = set(re.findall(r"/([a-z]+)", help_output))

        self.assertEqual(
            panel_commands & expected, expected, f"面板缺少命令：{expected - panel_commands}"
        )
        self.assertEqual(
            help_commands & expected, expected, f"/help 缺少命令：{expected - help_commands}"
        )
        self.assertEqual(
            panel_commands & expected, help_commands & expected, "面板与 /help 命令集合不一致"
        )

    def test_panel_shows_notice_without_stack(self) -> None:
        """4.3：网关未连接/模型未解析时以可读提示展示，不抛堆栈。"""
        notice = f"网关 {GATEWAY_URL} 未连接，请先启动 Magpie"
        text = self.panel(notice=notice)

        self.assertIn("未连接", text, f"面板未展示提示：{text!r}")
        self.assertIn("网关", text, f"提示应为可读中文：{text!r}")
        self.assertNotIn("Traceback", text)
        self.assertNotIn(GATEWAY_KEY, text, "面板泄漏了完整 Key")

    def test_plain_text_fallback_has_no_box_drawing(self) -> None:
        """4.3/4.1：Rich 不可用时退化为纯文本，不出现虚线框字符。"""
        text = self.panel(rich=False)

        self.assert_no_ansi(text, "纯文本面板")
        for char in BOX_CHARS:
            with self.subTest(char=char):
                self.assertNotIn(char, text, f"纯文本面板出现 Rich 边框字符 {char!r}：{text!r}")

    def test_rich_panel_path_does_not_raise(self) -> None:
        """4.3：Rich 可用时面板正常渲染（不依赖 TTY，便于回归）。"""
        text = self.panel(rich=True)

        self.assertIn(MODEL_NAME, text, f"Rich 面板缺少模型：{text!r}")
        self.assertIn("/help", text, f"Rich 面板缺少命令提示：{text!r}")


class FooterTests(_RenderCase):
    """规格 4.4：底部状态栏字段顺序、token 与 git 分支降级。"""

    def footer(self, *, model=MODEL_NAME, cwd="/tmp/splash-project", pending=3, branch=None, tokens=None) -> str:
        return self.render.render_status_bar(
            model, cwd, pending, self.style, git_branch=branch, tokens=tokens
        )

    def test_footer_field_order_matches_spec(self) -> None:
        """4.4：助理标识 → 模型 → 目录 → 待办 → token 顺序固定。"""
        text = self.footer(branch="main", tokens=1234)

        positions = [
            text.index(self.render.ASSISTANT_NAME),
            text.index(MODEL_NAME),
            text.index("/tmp/splash-project"),
            text.index("3"),
            text.index("1234"),
        ]
        self.assertEqual(positions, sorted(positions), f"状态栏字段顺序不符：{text!r}")
        self.assertIn("模型", text)
        self.assertIn("目录", text)
        self.assertIn("待办", text)

    def test_footer_omits_tokens_when_no_usage(self) -> None:
        """4.4：网关未返回 usage 时省略 token 字段，不伪造数字。"""
        text = self.footer(tokens=None)

        self.assertNotIn("token", text.lower(), f"无用量数据时仍显示 token：{text!r}")
        for marker in ("费用", "成本", "¥", "$"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text, f"状态栏不应默认展示成本：{text!r}")

    def test_footer_shows_token_count_when_provided(self) -> None:
        """4.4：有网关 usage 时只展示用量数字。"""
        text = self.footer(tokens=1234)

        self.assertIn("1234", text, f"状态栏未展示 token 数字：{text!r}")
        self.assertNotIn("None", text, f"状态栏出现 None：{text!r}")

    def test_footer_git_branch_optional(self) -> None:
        """4.4：git 可用时附分支名，不可用时省略且不报错。"""
        with_branch = self.footer(branch="main")
        self.assertIn("(main)", with_branch, f"状态栏未附带 git 分支：{with_branch!r}")

        missing = "/nonexistent/splash-check-dir"
        self.assertIsNone(
            self.render.detect_git_branch(missing), "非仓库目录不应探测出分支"
        )
        without_branch = self.footer(cwd=missing)
        self.assertNotIn("(", without_branch, f"无 git 时仍输出分支括号：{without_branch!r}")
        self.assertIn(missing, without_branch, f"状态栏未展示工作目录：{without_branch!r}")


class OneShotModeTests(_RenderCase):
    """规格 4.2 / 4.4：一次性模式只处理输入，不打印 splash / footer。"""

    def setUp(self) -> None:
        super().setUp()
        self.cli_app = require_module(self, "cli.app")

    def test_one_shot_mode_has_no_splash_and_no_footer(self) -> None:
        """4.2/4.4：``personal-agent "..."`` 只输出回复正文。"""
        buffer = io.StringIO()
        with patch.object(self.cli_app, "_is_configured", return_value=True), patch.object(
            self.cli_app, "run_agent", return_value="你好，我在。"
        ), patch.object(self.render, "terminal_width", return_value=100), contextlib.redirect_stdout(
            buffer
        ):
            exit_code = self.cli_app._run_once("你好", self.render.Style())

        output = buffer.getvalue()
        self.assertEqual(exit_code, 0, f"一次性模式退出码异常：{output!r}")
        self.assertIn("你好，我在。", output, f"回复未输出：{output!r}")
        self.assertNotIn(
            self.render.SPLASH_TAGLINE, output, f"一次性模式打印了启动页标语：{output!r}"
        )
        self.assertNotIn("🤖", output, f"一次性模式打印了底部状态栏：{output!r}")
        self.assertNotIn("命令速览", output, f"一次性模式打印了命令速览：{output!r}")
        self.assertNotIn("会话状态", output, f"一次性模式打印了欢迎面板：{output!r}")
        self.assert_no_ansi(output, "一次性模式输出")

    def test_repl_prints_splash_once_and_footer_per_round(self) -> None:
        """4.2/4.4 + SPEC-UI-replica-v3 7.1：启动页只打印一次；状态变化时 footer 刷新。"""
        buffer = io.StringIO()
        with patch.object(self.cli_app, "_is_configured", return_value=True), patch.object(
            self.cli_app, "_startup_notice", return_value=None
        ), patch.object(self.cli_app, "_online_state", return_value=None), patch.object(
            self.cli_app, "_pending_todo_count", return_value=0
        ), patch.object(
            self.render, "terminal_width", return_value=100
        ), patch.object(
            self.cli_app, "run_agent", return_value="收到。"
        ), patch(
            "builtins.input", side_effect=["你好", "/exit"]
        ), contextlib.redirect_stdout(buffer):
            exit_code = self.cli_app._run_repl(self.render.Style())

        output = buffer.getvalue()
        self.assertEqual(exit_code, 0, f"REPL 未正常退出：{output!r}")
        self.assertEqual(
            output.count(self.render.SPLASH_TAGLINE), 1, f"启动页打印次数不为 1：{output!r}"
        )
        # v3 7.1：相同状态只打印一次 footer；本轮对话后状态变为 ✓ done，故共 2 次。
        self.assertEqual(
            output.count("🤖"), 2, f"每轮状态变化后应各有一行 footer：{output!r}"
        )
        self.assertEqual(
            output.count("Welcome"), 1, f"Header 的 Welcome 卡片应只打印一次：{output!r}"
        )
        self.assertIn("收到。", output, f"回复未输出：{output!r}")
        self.assert_no_ansi(output, "交互模式输出")


if __name__ == "__main__":
    unittest.main()
