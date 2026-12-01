"""L2.5 验收：Footer 真实数据 + 去重迁移（SPEC-L2-v1.3 5.3 / v3 7.2–7.3）。

覆盖：

- 固定 Footer 三行：状态行（版本/分支/待办/状态耗时/上下文/token）、模型行
  （provider · model）、环境行（权限/MCP 在线数/网关/skills·prompts/打包态）；
- 缺数据一律省略、不填假数据：上限 ``None`` 不显示 ``%`` 与 ``/limit``、
  无 cost 不写 ``$``、idle 不显示耗时、未跑过不显示 token；
- 进程内 token 累计来自 ``llm.get_session_usage()`` 增量快照（不与 ``/usage``
  30 天汇总混用），数值由 ``_ScreenRepl`` 状态快照提供；
- ``_footer_env_signature`` 去重迁入固定 Footer：环境不变时只重算状态行，
  环境行（第 2–3 行）走缓存；模型/宽度变化后重算；
- 环境数据采集（skills/prompts 扫描、MCP、网关探测）只在 ``_refresh_footer_env``
  里做，渲染帧只读快照，不在主线程做 IO。
"""

from __future__ import annotations

import importlib
import threading
import unittest
import unittest.mock
from typing import Any

from cli import fragments, render


def _plain(text: str) -> str:
    return fragments.strip_ansi(text)


class FooterCase(unittest.TestCase):
    """公共装置：显式宽度渲染 Footer，数据源全部 mock（离线、不联网）。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )
        self._patches = [
            unittest.mock.patch.object(self.app_module, "read_version", return_value="0.1.0"),
            unittest.mock.patch.object(
                self.app_module,
                "_current_model",
                return_value="opencode-zen/deepseek-v4.1-flash-free",
            ),
            unittest.mock.patch.object(
                self.app_module, "_scan_skills", return_value=(["s1", "s2", "s3"], [])
            ),
            unittest.mock.patch.object(
                self.app_module, "_scan_prompts", return_value=(["p1"], [])
            ),
            unittest.mock.patch.object(
                self.app_module,
                "_mcp_extensions",
                return_value=["a (online)", "b (offline)", "c (online)"],
            ),
            unittest.mock.patch.object(self.app_module, "_online_state", return_value=True),
            unittest.mock.patch.object(
                self.app_module, "_context_limit", return_value=1_000_000
            ),
            unittest.mock.patch.object(self.app_module, "_git_branch", return_value="main"),
        ]
        for patcher in self._patches:
            patcher.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()

    def driver(self, **state: Any) -> Any:
        driver = self.app_module._ScreenRepl(self.style, self.session, self.ctx)
        for key, value in state.items():
            setattr(driver, key, value)
        return driver

    def footer_lines(self, driver: Any, width: int = 120) -> list[str]:
        return [_plain(line) for line in driver.footer(width).splitlines()]


class FooterRealDataTests(FooterCase):
    """SPEC 5.3 / v3 7.2：三行真实数据。"""

    def test_three_lines_with_version_model_and_env(self) -> None:
        """正常宽度：状态行 + 模型行 + 环境行，正好 3 行。"""
        driver = self.driver(state="✓ done", elapsed_s=1.2, session_total=9200)
        lines = self.footer_lines(driver)

        self.assertEqual(len(lines), 3, lines)
        self.assertIn("v0.1.0", lines[0], "状态行缺版本号")
        self.assertIn("main", lines[0], "状态行缺分支")
        self.assertIn("1s", lines[0], "状态行缺本轮耗时")
        self.assertIn("9.2k", lines[0], "状态行缺上下文已用 token")
        self.assertIn("opencode-zen", lines[1], lines[1])
        self.assertIn("deepseek-v4.1-flash-free", lines[1], lines[1])
        self.assertIn("skills 3", lines[2], lines[2])
        self.assertIn("prompts 1", lines[2], lines[2])
        self.assertIn("MCP 2 online", lines[2], lines[2])
        self.assertIn("网关 online", lines[2], lines[2])

    def test_context_percent_only_when_limit_known(self) -> None:
        """上限存在：显示百分比与 used/limit；上限 None：只显示 used。"""
        with_limit = self.footer_lines(self.driver(session_total=9200))
        self.assertIn("%", with_limit[0])
        self.assertIn("9.2k/1M", with_limit[0])

        with unittest.mock.patch.object(self.app_module, "_context_limit", return_value=None):
            without_limit = self.footer_lines(self.driver(session_total=4200))
        self.assertIn("4.2k", without_limit[0])
        self.assertNotIn("%", without_limit[0])
        self.assertNotIn("/", without_limit[0])
        self.assertNotIn("None", without_limit[0])

    def test_idle_omits_elapsed_and_tokens(self) -> None:
        """未跑过一轮：不显示耗时与 token（不填 0）。"""
        lines = self.footer_lines(self.driver())
        self.assertNotIn("0.0s", lines[0])
        self.assertNotIn("⬆", lines[0])
        self.assertNotIn("⬇", lines[0])

    def test_tokens_show_only_when_present(self) -> None:
        """本轮 token 有值才显示 ⬆/⬇。"""
        lines = self.footer_lines(
            self.driver(input_tokens=8000, output_tokens=1200, session_total=9200)
        )
        self.assertIn("⬆8k", lines[0])
        self.assertIn("⬇1.2k", lines[0])

    def test_cost_and_effort_stay_hidden(self) -> None:
        """无数据源：不写 ``$``（不填 $0.00），也不出现 effort。"""
        lines = self.footer_lines(
            self.driver(state="✓ done", elapsed_s=1.0, session_total=100)
        )
        joined = "\n".join(lines)
        self.assertNotIn("$", joined)
        self.assertNotIn("effort", joined.lower())

    def test_gateway_offline_and_unknown(self) -> None:
        """网关离线显示 offline；未知（None）整段省略，不臆断。"""
        with unittest.mock.patch.object(self.app_module, "_online_state", return_value=False):
            offline = self.footer_lines(self.driver())
        self.assertTrue(any("网关 offline" in line for line in offline), offline)

        with unittest.mock.patch.object(self.app_module, "_online_state", return_value=None):
            unknown = self.footer_lines(self.driver())
        self.assertFalse(any("网关" in line for line in unknown), unknown)

    def test_narrow_width_keeps_single_status_line(self) -> None:
        """窄屏（< 70 列）：模型行/环境行隐藏，只剩状态行（由布局层补齐 3 行）。"""
        lines = self.footer_lines(self.driver(state="✓ done", session_total=9200), width=60)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("9.2k", lines[0])

    def test_line_width_never_exceeds_terminal(self) -> None:
        """三行都不超过给定宽度（中文按 2 列算）。"""
        driver = self.driver(
            state="✓ done",
            elapsed_s=12.0,
            session_total=920000,
            input_tokens=900000,
            output_tokens=20000,
        )
        for width in (60, 90, 120, 200):
            for line in driver.footer(width).splitlines():
                self.assertLessEqual(
                    render._text_width(line), width, f"{width} 列超宽：{_plain(line)!r}"
                )


class FooterDedupTests(FooterCase):
    """SPEC 5.3 / 7.1：``_footer_env_signature`` 去重迁入固定 Footer。"""

    def test_env_lines_are_cached_between_frames(self) -> None:
        """环境不变：第 2–3 行命中缓存，只有状态行重算。"""
        driver = self.driver(state="✓ done", elapsed_s=1.0)
        first = self.footer_lines(driver)
        second = self.footer_lines(driver)
        self.assertEqual(first, second)
        self.assertEqual(len(driver._footer_cache), 1, driver._footer_cache)

        # 状态行变化不影响环境行缓存。
        driver.state = "⠋ working"
        third = self.footer_lines(driver)
        self.assertIn("working", third[0])
        self.assertEqual(third[1:], first[1:])
        self.assertEqual(len(driver._footer_cache), 1)

    def test_model_change_invalidates_env_lines(self) -> None:
        """模型变化（签名变化）后模型行重算。"""
        driver = self.driver()
        before = self.footer_lines(driver)
        with unittest.mock.patch.object(
            self.app_module, "_current_model", return_value="other-gw/model-x"
        ):
            driver._refresh_footer_env(force=True)
            after = self.footer_lines(driver)
        self.assertIn("other-gw", after[1], after[1])
        self.assertNotEqual(before[1], after[1])

    def test_width_change_recomputes_env_lines(self) -> None:
        """宽度纳入签名：宽度变化后环境行不能复用旧宽度缓存。"""
        driver = self.driver()
        self.footer_lines(driver, 120)
        self.footer_lines(driver, 90)
        # 缓存在刷新时整体替换，键始终只有一个；断言换宽后内容自洽即可。
        lines = self.footer_lines(driver, 90)
        for line in lines:
            self.assertLessEqual(render._text_width(line), 90)

    def test_env_refresh_is_ttl_throttled(self) -> None:
        """TTL 内重复调用不重新扫描；force 时强制重算。"""
        driver = self.driver()
        calls: list[str] = []

        def counting_skills() -> tuple[list[str], list[str]]:
            calls.append("scan")
            return (["a"], [])

        with unittest.mock.patch.object(self.app_module, "_scan_skills", counting_skills):
            driver._refresh_footer_env()  # TTL 内：不扫
            self.assertEqual(calls, [])
            driver._refresh_footer_env(force=True)  # 强制：扫一次
            self.assertEqual(calls, ["scan"])

    def test_footer_is_safe_under_concurrent_state_updates(self) -> None:
        """工作线程改状态、主线程渲染 Footer：不抛异常、行数稳定。"""
        driver = self.driver()
        errors: list[BaseException] = []
        stop = threading.Event()

        def writer() -> None:
            try:
                for index in range(300):
                    driver.state = "⠋ working" if index % 2 else "✓ done"
                    driver.session_total = index * 100
                    driver.elapsed_s = index / 10.0
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        frames = 0
        while True:
            driver.footer(120)
            frames += 1
            if not thread.is_alive():
                break
            if frames > 5_000:  # pragma: no cover - 防御性上限
                break
        thread.join(10)

        self.assertEqual(errors, [])
        self.assertGreater(frames, 0)
        self.assertEqual(len(driver.footer(120).splitlines()), 3)


class FooterSourceTests(FooterCase):
    """数据来源与省略口径（进程内 usage、不做主线程 IO）。"""

    def test_session_total_comes_from_process_snapshot(self) -> None:
        """上下文已用 token 取进程内累计快照（``_session_total``），不读 /usage 汇总。"""
        after = {"total": 4200, "input": 4000, "output": 200, "days": 30}
        self.assertEqual(self.app_module._session_total(after), 4200)
        self.assertIsNone(self.app_module._session_total({}))
        self.assertIsNone(self.app_module._session_total({"total": 0}))

    def test_env_scan_does_not_happen_during_render(self) -> None:
        """渲染 Footer 不触发技能扫描/网关探测（只在 _refresh_footer_env 里做）。"""
        driver = self.driver()
        with unittest.mock.patch.object(
            self.app_module, "_scan_skills", side_effect=AssertionError("渲染帧不应扫描")
        ), unittest.mock.patch.object(
            self.app_module, "_online_state", side_effect=AssertionError("渲染帧不应探测")
        ):
            lines = driver.footer(120)
        self.assertEqual(len(lines.splitlines()), 3)
