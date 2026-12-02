"""W5：模型元数据 UI 接线验收（上下文上限 / 费用估算 / ``/config`` 增补）。

说明：
- 全部离线：模型元数据通过 mock ``agent.provider.get_model_info`` 注入，
  不访问真实网关；
- 覆盖点：
  1. 上下文上限优先级：模型元数据 → ``CONTEXT_WINDOW`` 配置 → None；
  2. 上限未知时只显示已用 token（不显示 ``%`` 与 ``/limit``）；
  3. 费用：按网关价目估算本轮费用并累计会话费用；价格缺失时整段省略
     （不写 ``$0.00``）；显示口径为 ``$0.0012``（4–6 位小数）；
  4. ``/config`` 增补：当前模型上下文窗口与单价（有则显示，无则「未知」）。
"""

from __future__ import annotations

import importlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cli import fragments, render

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
    "REQUEST_TIMEOUT",
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
    "APPDATA",
    "CONTEXT_WINDOW",
)

TEST_MODEL = "dsh/deepseek-v4-pro"

# 含完整元数据的形状（字段名同网关 ``GET /v1/models``）。
META = {
    "id": TEST_MODEL,
    "display_name": "DeepSeek V4 Pro",
    "context_window": 262144,
    "max_input": 262144,
    "max_output": 32768,
    "prompt_price": 1.5e-07,
    "completion_price": 6.0e-07,
    "provider": "dsh",
}


def _plain(text: str) -> str:
    return fragments.strip_ansi(text)


class UiMetaTestCase(unittest.TestCase):
    """公共装置：隔离环境变量 + 注入模型元数据。"""

    def setUp(self) -> None:
        self.app = importlib.import_module("cli.app")
        self.provider = importlib.import_module("agent.provider")
        self.style = render.Style(enabled=False)

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-w5-ui-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ["DATA_DIR"] = str(self.tmp_dir)
        os.environ["APPDATA"] = str(self.tmp_dir / "appdata")
        os.environ["NO_COLOR"] = "1"

        patcher = patch.object(
            self.app, "_current_model", return_value=TEST_MODEL
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def with_meta(self, meta: dict | None) -> Any:
        """注入模型元数据（None 表示网关没有该模型）。"""
        return patch.object(
            self.provider, "get_model_info", return_value=meta
        )

    def footer_line(self, **kwargs: object) -> str:
        """渲染 Footer 状态行（显式宽度、纯文本）。"""
        payload = {
            "model": TEST_MODEL,
            "cwd": "/tmp/project",
            "pending_todos": 0,
            "branch": "main",
            "width": 120,
            "style": self.style,
        }
        payload.update(kwargs)
        return _plain(render.render_footer_bar(**payload).splitlines()[0])


class ContextLimitPriorityTests(UiMetaTestCase):
    """1：上下文上限优先级（元数据 → 配置 → 未知）。"""

    def test_metadata_wins_over_config(self) -> None:
        """元数据有 context_window 时优先于 ``CONTEXT_WINDOW`` 配置。"""
        os.environ["CONTEXT_WINDOW"] = "100000"
        with self.with_meta(META):
            self.assertEqual(self.app._context_limit(), 262144)

    def test_falls_back_to_config_when_metadata_has_no_window(self) -> None:
        """元数据缺 context_window 时回落到配置。"""
        os.environ["CONTEXT_WINDOW"] = "100000"
        partial = dict(META)
        partial["context_window"] = None
        with self.with_meta(partial):
            self.assertEqual(self.app._context_limit(), 100000)

    def test_falls_back_to_config_when_model_unknown(self) -> None:
        """网关没有该模型时回落到配置。"""
        os.environ["CONTEXT_WINDOW"] = "100000"
        with self.with_meta(None):
            self.assertEqual(self.app._context_limit(), 100000)

    def test_unknown_when_no_metadata_and_no_config(self) -> None:
        """两边都没有：上限未知（None）。"""
        with self.with_meta(None):
            self.assertIsNone(self.app._context_limit())

    def test_footer_shows_metadata_limit(self) -> None:
        """上限来自元数据时，状态行显示百分比与 used/limit。"""
        os.environ["CONTEXT_WINDOW"] = "100000"
        with self.with_meta(META):
            limit = self.app._context_limit()
        line = self.footer_line(used_tokens=131072, limit_tokens=limit)

        self.assertIn("%", line)
        self.assertIn("262.1k", line)


class UnknownLimitFooterTests(UiMetaTestCase):
    """2：上限未知时只显示已用 token。"""

    def test_unknown_limit_shows_only_used(self) -> None:
        """上限未知：不显示 ``%`` 与 ``/limit``，只显示已用 token。"""
        with self.with_meta(None):
            limit = self.app._context_limit()
        self.assertIsNone(limit)

        line = self.footer_line(used_tokens=4200, limit_tokens=limit)
        self.assertIn("4.2k", line)
        self.assertNotIn("%", line)
        self.assertNotIn("/", line)
        self.assertNotIn("None", line)

    def test_app_footer_bar_hides_percent_when_limit_unknown(self) -> None:
        """``_footer_bar`` 在上限未知时同样只显示已用 token。"""
        with self.with_meta(None):
            text = _plain(
                self.app._footer_bar(
                    self.style,
                    pending=0,
                    used_tokens=4200,
                    branch="main",
                    with_context=False,
                    width=120,
                )
            )
        self.assertIn("4.2k", text)
        self.assertNotIn("%", text)
        self.assertNotIn("/", text)


class CostEstimateTests(UiMetaTestCase):
    """3：费用估算、累计与显示口径。"""

    def test_estimate_uses_prices(self) -> None:
        """本轮费用 = 输入 token×输入价 + 输出 token×输出价。"""
        with self.with_meta(META):
            cost = self.app._estimate_round_cost(1000, 500)

        self.assertIsNotNone(cost)
        self.assertAlmostEqual(cost, 1000 * 1.5e-07 + 500 * 6.0e-07)

    def test_estimate_is_none_without_prices(self) -> None:
        """网关没给单价：不估算（不写 $0.00）。"""
        partial = dict(META)
        partial["prompt_price"] = None
        partial["completion_price"] = None
        with self.with_meta(partial):
            self.assertIsNone(self.app._estimate_round_cost(1000, 500))

    def test_estimate_is_none_without_metadata(self) -> None:
        """网关没有该模型：不估算。"""
        with self.with_meta(None):
            self.assertIsNone(self.app._estimate_round_cost(1000, 500))

    def test_session_cost_accumulates(self) -> None:
        """会话费用逐轮累计。"""
        total = self.app._add_cost(None, 0.0004)
        total = self.app._add_cost(total, 0.0008)
        self.assertAlmostEqual(total, 0.0012)

        # 本轮没有费用数据时保持原值（不写 0 顶替）。
        self.assertAlmostEqual(self.app._add_cost(total, None), 0.0012)
        self.assertIsNone(self.app._add_cost(None, None))

    def test_footer_shows_cost_with_four_to_six_decimals(self) -> None:
        """费用显示为 ``$0.0012``（4–6 位小数）。"""
        line = self.footer_line(
            used_tokens=4200, limit_tokens=100000, cost_usd=0.0012
        )
        self.assertIn("$0.0012", line)

    def test_footer_zero_cost_shows_four_decimals(self) -> None:
        """费用为 0 时显示 ``$0.0000``。"""
        line = self.footer_line(
            used_tokens=4200, limit_tokens=100000, cost_usd=0.0
        )
        self.assertIn("$0.0000", line)

    def test_footer_omits_cost_when_price_missing(self) -> None:
        """价格缺失（费用为 None）：整段省略，不写 ``$``。"""
        partial = dict(META)
        partial["prompt_price"] = None
        partial["completion_price"] = None
        with self.with_meta(partial):
            cost = self.app._estimate_round_cost(1000, 500)
        self.assertIsNone(cost)

        line = self.footer_line(
            used_tokens=4200, limit_tokens=100000, cost_usd=cost
        )
        self.assertNotIn("$", line)

    def test_footer_omits_cost_when_usage_unknown(self) -> None:
        """网关没给本轮 usage：费用未知（不写 $0.0000 顶替）。"""
        with self.with_meta(META):
            cost = self.app._estimate_round_cost(None, None)
        self.assertIsNone(cost)

        line = self.footer_line(
            used_tokens=4200, limit_tokens=100000, cost_usd=cost
        )
        self.assertNotIn("$", line)

    def test_small_cost_keeps_precision(self) -> None:
        """极小费用不会被四舍五入成 $0.0000。"""
        line = self.footer_line(
            used_tokens=4200, limit_tokens=100000, cost_usd=0.0000006
        )
        self.assertIn("$0.000001", line)


class ConfigPanelTests(UiMetaTestCase):
    """4：``/config`` 增补上下文窗口与单价。"""

    def setUp(self) -> None:
        super().setUp()
        os.environ["DEFAULT_MODEL"] = TEST_MODEL

    def config_output(self) -> str:
        """``cli.commands.dispatch_command("/config")`` 的输出。"""
        commands = importlib.import_module("cli.commands")
        return commands.dispatch_command("/config")

    def test_config_output_contains_window_and_prices(self) -> None:
        """有元数据时显示上下文窗口与单价。"""
        with self.with_meta(META):
            text = self.config_output()

        self.assertIn("模型上下文窗口：262,144 tokens", text)
        self.assertIn("模型单价：", text)
        self.assertIn("输入 $0.15 / 1M tokens（$0.00000015 / token）", text)
        self.assertIn("输出 $0.60 / 1M tokens（$0.0000006 / token）", text)

    def test_config_output_unknown_without_metadata(self) -> None:
        """没有元数据时显示「未知」（不编造数字）。"""
        with self.with_meta(None):
            text = self.config_output()

        self.assertIn("模型上下文窗口：未知", text)
        self.assertIn("模型单价：未知", text)
        self.assertNotIn("$", text)

    def test_config_output_survives_gateway_failure(self) -> None:
        """网关不可用（抛异常）时只降级这两行，不影响命令本身。"""
        with patch.object(
            self.provider, "get_model_info", side_effect=RuntimeError("网关不可用")
        ):
            text = self.config_output()

        self.assertIn("模型上下文窗口：未知", text)
        self.assertIn("模型单价：未知", text)
        self.assertIn("运行配置：", text)

    def test_repl_path_shows_same_lines(self) -> None:
        """REPL 里执行 ``/config`` 时输出带上新增行（与 dispatch 路径一致）。"""
        session = self.app.Session(10)
        ctx = self.app.command_module.CommandContext(
            session=session, style=self.style
        )
        driver = self.app._ScreenRepl(self.style, session, ctx)
        with self.with_meta(META):
            driver.run_command("config", "")

        texts = [
            getattr(message, "text", "")
            for message in driver.transcript.snapshot()
            if getattr(message, "role", "") == "system"
        ]
        joined = "\n".join(texts)
        self.assertIn("模型上下文窗口：262,144 tokens", joined)
        self.assertIn("模型单价：", joined)


if __name__ == "__main__":
    unittest.main()
