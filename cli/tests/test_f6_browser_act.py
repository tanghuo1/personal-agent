"""阶段 E · F6：浏览器办事（受控）。

先红后绿：本文件在实现前运行，新增用例必须失败。

覆盖：
- BROWSER_PERSISTENT_PROFILE 默认关；开启后 profile 位于
  ``DATA_DIR/browser-profile/`` 并复用 ``_harden_profile_acl``；
- BROWSER_ACT_ORIGINS 默认空：只有列出的真实域名允许 click/fill；
  未列出的域名被拒；任何权限模式（ask/auto）的 click/fill 都要审批，
  且审批通过后只放行一次；
- 审批卡片预览包含页面 URL、目标元素文本与要填的值（secret 只显示 ref）；
- browser_fill 支持 ``value_secret=\"secret://...\"``：明文不进模型结果/日志；
- 提交/支付/下单类按钮硬停在提交前（needs_human，不点击）；
- 设置页一键清除持久 profile（daemon 接口）。
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import agent.graph  # noqa: F401,E402 - 与生产入口顺序一致
from agent import config, logging_setup, secrets  # noqa: E402
from tools import browser_tool, registry  # noqa: E402

REAL_ENV = "BROWSER_ALLOWED_ORIGINS"
ACT_ENV = "BROWSER_ACT_ORIGINS"
PERSIST_ENV = "BROWSER_PERSISTENT_PROFILE"
REAL_URL = "https://example.com/form"
SECRET_REF = "secret://mail/qq"
SECRET_VALUE = "F6-test-key-value-42"


class _FakeCDP:
    def __init__(self, evaluate=None) -> None:
        self.blocked_documents: list[str] = []
        self.load_events = 0
        self.calls: list[tuple[str, dict]] = []
        self.expressions: list[str] = []
        self._evaluate = evaluate

    def call(
        self, method: str, params: dict | None = None, **kwargs: object
    ) -> dict:
        self.calls.append((method, dict(params or {})))
        if method == "Runtime.evaluate":
            expression = str((params or {}).get("expression") or "")
            self.expressions.append(expression)
            value = self._evaluate(expression) if self._evaluate else {}
            return {"result": {"value": value}}
        return {}

    def pump(self, timeout: float) -> bool:
        return False


def _inspect_value(*, risky: bool = False, text: str = "继续") -> dict:
    return {
        "ok": True,
        "tag": "button",
        "type": "submit" if risky else "button",
        "text": text,
        "isSubmit": risky,
        "formHasPaymentFields": False,
        "needsHuman": risky,
        "reason": "submit_button" if risky else "",
    }


class _FakeSession:
    def __init__(self, url: str | None = None, cdp: object | None = None) -> None:
        self.cdp = cdp if cdp is not None else _FakeCDP()
        self.last_url = url
        self.profile_dir = None


def _default_evaluate(expression: str) -> object:
    if "setTimeout" in expression:
        return {"ok": True, "tag": "button", "type": "button"}
    if "querySelector" in expression and "innerText" in expression:
        return _inspect_value()
    if "querySelector" in expression and "HTMLInputElement" in expression:
        return {"ok": True, "tag": "input", "type": "text"}
    return {}


class F6ConfigTests(unittest.TestCase):
    def test_persistent_profile_config_defaults_off_and_uses_data_dir(self) -> None:
        temp = tempfile.mkdtemp(prefix="f6-data-")
        self.addCleanup(
            lambda: __import__("shutil").rmtree(temp, ignore_errors=True)
        )
        with mock.patch.dict(
            os.environ,
            {PERSIST_ENV: "", "DATA_DIR": temp},
            clear=False,
        ):
            self.assertIs(config.browser_persistent_profile_enabled(), False)
            self.assertEqual(
                config.browser_profile_dir(), Path(temp) / "browser-profile"
            )
        for raw, expected in (("1", True), ("true", True), ("YES", True), ("0", False), ("", False)):
            with self.subTest(raw=raw):
                with mock.patch.dict(
                    os.environ, {PERSIST_ENV: raw, "DATA_DIR": temp}, clear=False
                ):
                    self.assertIs(
                        config.browser_persistent_profile_enabled(), expected
                    )


class F6ActOriginTests(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(
            os.environ,
            {REAL_ENV: "", ACT_ENV: "", PERSIST_ENV: ""},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)

    def test_act_origins_default_empty_rejects_unlisted_real_domain(self) -> None:
        os.environ[REAL_ENV] = "example.com"
        fake = _FakeSession(REAL_URL, _FakeCDP(lambda expr: _default_evaluate(expr)))
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(
                browser_tool,
                "_evaluate",
                side_effect=AssertionError("未列入 ACT_ORIGINS 不得执行页面动作"),
            ),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            registry.approved_tool_call("browser_click"),
            registry.approved_tool_call("browser_fill"),
        ):
            click = browser_tool.browser_click({"selector": "#go"})
            fill = browser_tool.browser_fill({"selector": "#note", "text": "x"})
            self.assertIs(click["ok"], False)
            self.assertIs(click["data"]["side_effect_state"], "none")
            self.assertIs(click["data"]["needs_confirmation"], True)
            self.assertIs(fill["ok"], False)
            self.assertIs(fill["data"]["side_effect_state"], "none")
            self.assertIs(fill["data"]["needs_confirmation"], True)

        os.environ[ACT_ENV] = "other.example.com"
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(
                browser_tool,
                "_evaluate",
                side_effect=AssertionError("域名不在 ACT_ORIGINS 不得执行页面动作"),
            ),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            registry.approved_tool_call("browser_click"),
        ):
            denied = browser_tool.browser_click({"selector": "#go"})
        self.assertIs(denied["ok"], False)
        self.assertIs(denied["data"]["side_effect_state"], "none")

    def test_act_origin_requires_approval_in_every_permission_mode(self) -> None:
        os.environ[REAL_ENV] = "example.com"
        os.environ[ACT_ENV] = "https://example.com"
        for mode in ("ask", "auto"):
            with self.subTest(mode=mode):
                fake = _FakeSession(
                    REAL_URL, _FakeCDP(lambda expr: _default_evaluate(expr))
                )
                with (
                    mock.patch.object(browser_tool, "_SESSION", fake),
                    mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
                    mock.patch.object(config, "get_permission_mode", return_value=mode),
                    mock.patch.object(browser_tool, "shutdown_browser"),
                ):
                    gate = registry.check_tool_permission(
                        "browser_click",
                        {"selector": "#go"},
                        permission_mode=mode,
                    )
                    self.assertIsNotNone(gate, f"{mode} 模式未强制审批")
                    assert gate is not None
                    self.assertIs(gate["data"]["needs_confirmation"], True)
                    self.assertEqual(gate["data"]["reason"], "browser_act_origin_requires_confirmation")

                    # 未审批时 handler 自身也必须拒绝。
                    result = browser_tool.browser_click({"selector": "#go"})
                    self.assertIs(result["ok"], False)
                    self.assertIs(result["data"]["needs_confirmation"], True)
                    self.assertIs(result["data"]["side_effect_state"], "none")

    def test_act_origin_allows_one_shot_after_real_approval(self) -> None:
        os.environ[REAL_ENV] = "example.com"
        os.environ[ACT_ENV] = "example.com"
        cdp = _FakeCDP(lambda expr: _default_evaluate(expr))
        fake = _FakeSession(REAL_URL, cdp)
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(browser_tool, "_check_final_url"),
            mock.patch.object(
                browser_tool,
                "_page_info",
                return_value={"url": REAL_URL, "title": "T", "text": "", "ready": "complete"},
            ),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            registry.approved_tool_call("browser_click"),
        ):
            allowed = browser_tool.browser_click({"selector": "#go"})
        self.assertIs(allowed["ok"], True, allowed["message"])
        self.assertTrue(any("setTimeout" in expr for expr in cdp.expressions))

        # 审批作用域退出后再次调用必须重新审批。
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
        ):
            again = browser_tool.browser_click({"selector": "#go"})
        self.assertIs(again["ok"], False)
        self.assertIs(again["data"]["needs_confirmation"], True)


class F6SecretAndPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(
            os.environ,
            {
                REAL_ENV: "",
                ACT_ENV: "",
                PERSIST_ENV: "",
                "PERSONAL_AGENT_BROWSER_ORIGINS": "http://127.0.0.1:8765",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)

    def test_fill_schema_accepts_value_secret(self) -> None:
        errors = registry.validate_params(
            "browser_fill", {"selector": "#pw", "value_secret": SECRET_REF}
        )
        self.assertEqual(errors, [])

    def test_approval_preview_shows_url_text_and_secret_ref_only(self) -> None:
        fake = _FakeSession(
            "http://127.0.0.1:8765/form",
            _FakeCDP(lambda expr: _default_evaluate(expr)),
        )
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(
                secrets, "get_secret", side_effect=AssertionError("预览不得解析密钥")
            ),
        ):
            preview = browser_tool.approval_preview(
                "browser_fill",
                {"selector": "#pw", "value_secret": SECRET_REF},
            )
        assert preview is not None
        self.assertEqual(preview["kind"], "browser_act")
        self.assertEqual(preview["url"], "http://127.0.0.1:8765/form")
        self.assertEqual(preview["selector"], "#pw")
        self.assertTrue(preview["elementText"])
        self.assertEqual(preview["value"], SECRET_REF)
        self.assertNotIn(SECRET_VALUE, str(preview))

        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(
                secrets, "get_secret", side_effect=AssertionError("预览不得解析密钥")
            ),
        ):
            click_preview = browser_tool.approval_preview(
                "browser_click", {"selector": "#go"}
            )
        assert click_preview is not None
        self.assertEqual(click_preview["kind"], "browser_act")
        self.assertEqual(click_preview["url"], "http://127.0.0.1:8765/form")
        self.assertTrue(click_preview["elementText"])

    def test_fill_value_secret_resolves_from_keyring_without_leaking_plaintext(self) -> None:
        cdp = _FakeCDP(
            lambda expr: (
                {"ok": True, "tag": "input", "type": "password"}
                if "setter.call" in expr
                else _default_evaluate(expr)
            )
        )
        fake = _FakeSession("http://127.0.0.1:8765/secret", cdp)

        def fake_get_secret(ref: str) -> str | None:
            self.assertEqual(ref, SECRET_REF)
            secrets.register_secret_value(SECRET_VALUE)
            return SECRET_VALUE

        logs: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                logs.append(record)

        logger = logging.getLogger("agent.f6.secret")
        handler = _Capture()
        handler.addFilter(logging_setup.RedactFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.removeHandler, handler)

        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(browser_tool, "_check_final_url"),
            mock.patch.object(
                browser_tool,
                "_page_info",
                return_value={
                    "url": "http://127.0.0.1:8765/secret",
                    "title": "Secret",
                    "text": "",
                    "ready": "complete",
                },
            ),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            mock.patch.object(secrets, "get_secret", side_effect=fake_get_secret),
        ):
            result = browser_tool.browser_fill(
                {"selector": "#pw", "value_secret": SECRET_REF}
            )
        self.assertIs(result["ok"], True, result["message"])
        self.assertNotIn(SECRET_VALUE, str(result))
        # secret 必须经 CDP 直接填入（表达式里出现明文是预期路径）。
        self.assertTrue(any(SECRET_VALUE in expr for expr in cdp.expressions))

        logger.warning("leaked probe %s", SECRET_VALUE)
        self.assertTrue(logs)
        self.assertNotIn(SECRET_VALUE, logs[-1].getMessage())
        self.assertIn("***", logs[-1].getMessage())
        self.assertEqual(
            logging_setup.redact_text(f"x {SECRET_VALUE} y"), "x *** y"
        )

    def test_daemon_approval_preview_exposes_browser_card_fields(self) -> None:
        from daemon import runtime as daemon_runtime

        fake = _FakeSession(
            "http://127.0.0.1:8765/form",
            _FakeCDP(lambda expr: _default_evaluate(expr)),
        )
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(
                secrets, "get_secret", side_effect=AssertionError("预览不得解析密钥")
            ),
        ):
            preview = daemon_runtime._approval_preview(
                "browser_fill",
                {"selector": "#pw", "value_secret": SECRET_REF},
            )
        assert preview is not None
        self.assertEqual(preview["kind"], "browser_act")
        self.assertEqual(preview["url"], "http://127.0.0.1:8765/form")
        self.assertEqual(preview["value"], SECRET_REF)
        self.assertTrue(preview["elementText"])
        self.assertNotIn(SECRET_VALUE, str(preview))

    def test_fill_value_secret_missing_fails_before_page_action(self) -> None:
        cdp = _FakeCDP(lambda expr: _default_evaluate(expr))
        fake = _FakeSession("http://127.0.0.1:8765/secret", cdp)
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            mock.patch.object(secrets, "get_secret", return_value=None),
        ):
            result = browser_tool.browser_fill(
                {"selector": "#pw", "value_secret": "secret://missing"}
            )
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertEqual(result["data"]["error_code"], "secret_not_found")
        self.assertFalse(any("setter.call" in expr for expr in cdp.expressions))


class F6SubmitHardRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(
            os.environ,
            {
                REAL_ENV: "",
                ACT_ENV: "",
                PERSIST_ENV: "",
                "PERSONAL_AGENT_BROWSER_ORIGINS": "http://127.0.0.1:8765",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)

    def test_submit_button_returns_needs_human_without_clicking(self) -> None:
        cdp = _FakeCDP(
            lambda expr: (
                _inspect_value(risky=True, text="提交订单")
                if "innerText" in expr
                else {"ok": True, "tag": "button"}
            )
        )
        fake = _FakeSession("http://127.0.0.1:8765/form", cdp)
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(config, "get_permission_mode", return_value="auto"),
            registry.approved_tool_call("browser_click"),
        ):
            gate = registry.check_tool_permission(
                "browser_click", {"selector": "#submit"}, permission_mode="auto"
            )
            self.assertIsNotNone(gate)
            assert gate is not None
            self.assertIs(gate["data"].get("needs_human"), True)

            result = browser_tool.browser_click({"selector": "#submit"})
        self.assertIs(result["ok"], False)
        self.assertIs(result["data"]["needs_human"], True)
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse(any("setTimeout" in expr for expr in cdp.expressions))


class F6BrowserPersistentTests(unittest.TestCase):
    """需要本机 Chrome + Node 的本地 fixture 集成测试。"""

    _skip_reason: str | None = None
    _posts = {"submit": 0, "pay": 0}

    @classmethod
    def setUpClass(cls) -> None:
        if not browser_tool.chrome_available():
            cls._skip_reason = "本机没有可用的 Chrome，跳过 F6 浏览器集成测试"
            return
        if browser_tool._find_node() is None:
            cls._skip_reason = "本机没有可用的 Node，跳过 F6 浏览器集成测试"
            return
        cls.server = _F6Server(("127.0.0.1", 0), _F6Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        _, cls.port = cls.server.server_address[:2]
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._skip_reason:
            return
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        if type(self)._skip_reason:
            self.skipTest(type(self)._skip_reason)
        type(self)._posts["submit"] = 0
        type(self)._posts["pay"] = 0
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)
        self.temp = tempfile.mkdtemp(prefix="f6-browser-")
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.temp, ignore_errors=True)
        )
        patcher = mock.patch.dict(
            os.environ,
            {
                "PERSONAL_AGENT_BROWSER_ORIGINS": self.base,
                REAL_ENV: "",
                ACT_ENV: "",
                PERSIST_ENV: "",
                "DATA_DIR": self.temp,
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        token = config.set_permission_override(config.PERMISSION_MODE_AUTO)
        self.addCleanup(config.reset_permission_override, token)

    def test_persistent_profile_keeps_session_across_restart_and_can_clear(self) -> None:
        os.environ[PERSIST_ENV] = "1"
        hardened: list[str] = []
        original_harden = browser_tool._harden_profile_acl

        def record_harden(path: str) -> None:
            hardened.append(path)
            original_harden(path)

        with mock.patch.object(
            browser_tool, "_harden_profile_acl", side_effect=record_harden
        ):
            opened = browser_tool.browser_open({"url": f"{self.base}/site"})
        self.assertIs(opened["ok"], True, opened["message"])
        self.assertIn("anonymous", opened["data"]["text"])

        clicked = browser_tool.browser_click({"selector": "#enter"})
        self.assertIs(clicked["ok"], True, clicked["message"])
        read = browser_tool.browser_read({})
        self.assertIn("signed-in-cookie:abc", read["data"]["text"])

        profile = browser_tool.session_profile_dir()
        self.assertIsNotNone(profile)
        expected = Path(self.temp) / "browser-profile"
        self.assertEqual(Path(profile or "").resolve(), expected.resolve())
        self.assertTrue(
            any(Path(item).resolve() == expected.resolve() for item in hardened),
            f"持久 profile 未调用 ACL 收紧：{hardened}",
        )

        browser_tool.shutdown_browser()
        self.assertTrue(expected.is_dir(), "持久 profile 关闭后不应被删除")

        reopened = browser_tool.browser_open({"url": f"{self.base}/site"})
        self.assertIs(reopened["ok"], True, reopened["message"])
        self.assertIn("signed-in-cookie:abc", reopened["data"]["text"])

        cleared = browser_tool.clear_persistent_profile()
        self.assertIs(cleared["ok"], True, cleared["message"])
        self.assertFalse(expected.exists())
        browser_tool.shutdown_browser()

    def test_browser_fill_secret_value_fills_password_field_without_leak(self) -> None:
        opened = browser_tool.browser_open({"url": f"{self.base}/secret"})
        self.assertIs(opened["ok"], True, opened["message"])

        def fake_get_secret(ref: str) -> str | None:
            secrets.register_secret_value(SECRET_VALUE)
            return SECRET_VALUE

        with mock.patch.object(secrets, "get_secret", side_effect=fake_get_secret):
            filled = browser_tool.browser_fill(
                {"selector": "#pw", "value_secret": SECRET_REF}
            )
        self.assertIs(filled["ok"], True, filled["message"])
        self.assertNotIn(SECRET_VALUE, str(filled))
        read = browser_tool.browser_read({})
        self.assertIn(f"length:{len(SECRET_VALUE)}", read["data"]["text"])
        self.assertNotIn(SECRET_VALUE, str(read))

    def test_submit_and_payment_buttons_stop_before_submit(self) -> None:
        opened = browser_tool.browser_open({"url": f"{self.base}/submit-form"})
        self.assertIs(opened["ok"], True, opened["message"])
        with registry.approved_tool_call("browser_click"):
            blocked = browser_tool.browser_click({"selector": "#submit"})
        self.assertIs(blocked["ok"], False)
        self.assertIs(blocked["data"].get("needs_human"), True)
        self.assertEqual(type(self)._posts["submit"], 0)

        opened = browser_tool.browser_open({"url": f"{self.base}/payment-form"})
        self.assertIs(opened["ok"], True, opened["message"])
        with registry.approved_tool_call("browser_click"):
            blocked = browser_tool.browser_click({"selector": "#pay"})
        self.assertIs(blocked["ok"], False)
        self.assertIs(blocked["data"].get("needs_human"), True)
        self.assertEqual(type(self)._posts["pay"], 0)

        opened = browser_tool.browser_open({"url": f"{self.base}/plain"})
        self.assertIs(opened["ok"], True, opened["message"])
        with registry.approved_tool_call("browser_click"):
            allowed = browser_tool.browser_click({"selector": "#plain"})
        self.assertIs(allowed["ok"], True, allowed["message"])
        self.assertIn("clicked", browser_tool.browser_read({})["data"]["text"])

    def test_a7_button_text_residuals_blocked_in_real_chromium(self) -> None:
        opened = browser_tool.browser_open({"url": f"{self.base}/a7-residuals"})
        self.assertIs(opened["ok"], True, opened["message"])
        for selector in (
            "#long-desc",
            "#labelled",
            "#pseudo-before",
            "#pseudo-after",
            "#zero-size",
            "#ruby",
        ):
            with self.subTest(selector=selector):
                with registry.approved_tool_call("browser_click"):
                    blocked = browser_tool.browser_click({"selector": selector})
                self.assertIs(blocked["ok"], False)
                self.assertIs(blocked["data"].get("needs_human"), True)
                self.assertEqual(
                    blocked["data"].get("submit_reason"), "submit_like_text"
                )
        with registry.approved_tool_call("browser_click"):
            allowed = browser_tool.browser_click({"selector": "#plain-a7"})
        self.assertIs(allowed["ok"], True, allowed["message"])

    def _assert_a1_selectors_blocked(self, selectors: list[str]) -> None:
        for selector in selectors:
            with self.subTest(selector=selector[:60]):
                with registry.approved_tool_call("browser_click"):
                    blocked = browser_tool.browser_click({"selector": selector})
                self.assertIs(blocked["ok"], False)
                self.assertIs(blocked["data"].get("needs_human"), True)
                self.assertEqual(
                    blocked["data"].get("submit_reason"), "submit_like_text"
                )

    def test_a8_a1_zwsp_padding_blocked_in_real_chromium(self) -> None:
        # 第八轮 A1 必须拦住 1：U+200B × N（2000/20001/100000）× 4 种标签（12 个用例）
        opened = browser_tool.browser_open({"url": f"{self.base}/a1-regression"})
        self.assertIs(opened["ok"], True, opened["message"])
        self._assert_a1_selectors_blocked(
            [
                f".a1-zwsp-{n}-{kind}"
                for n in (2000, 20001, 100000)
                for kind in ("btn", "divbtn", "link", "span")
            ]
        )

    def test_a8_a1_soft_hyphen_padding_blocked_in_real_chromium(self) -> None:
        # 第八轮 A1 必须拦住 2：U+00AD × 2000 + 「删除」
        opened = browser_tool.browser_open({"url": f"{self.base}/a1-regression"})
        self.assertIs(opened["ok"], True, opened["message"])
        self._assert_a1_selectors_blocked([".a1-softhyph-btn", ".a1-softhyph-link"])

    def test_a8_a1_variation_selector_padding_blocked_in_real_chromium(self) -> None:
        # 第八轮 A1 必须拦住 3：U+FE0F × 2000 + 「确认付款」
        opened = browser_tool.browser_open({"url": f"{self.base}/a1-regression"})
        self.assertIs(opened["ok"], True, opened["message"])
        self._assert_a1_selectors_blocked([".a1-fe0f-btn", ".a1-fe0f-divbtn"])
        # 同页普通按钮不受影响（不误报）
        with registry.approved_tool_call("browser_click"):
            allowed = browser_tool.browser_click({"selector": "#a1-plain"})
        self.assertIs(allowed["ok"], True, allowed["message"])


class _F6Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html(self, title: str, body: str, status: int = 200, headers: dict | None = None) -> None:
        page = (
            f"<!doctype html><html><head><title>{title}</title></head>"
            f"<body>{body}</body></html>"
        )
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page.encode("utf-8"))))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(page.encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        path, _, _ = self.path.partition("?")
        if path == "/site":
            cookie = self.headers.get("Cookie", "")
            if "sid=abc" in cookie:
                body = "<p id='status'>signed-in-cookie:abc</p>"
            else:
                body = (
                    "<p id='status'>anonymous</p>"
                    "<button id='enter' type='button' "
                    "onclick=\"document.cookie='sid=abc; path=/; max-age=3600';"
                    "document.getElementById('status').textContent='signed-in-cookie:abc'\">"
                    "进入</button>"
                )
            self._html("Site", body)
        elif path == "/secret":
            self._html(
                "Secret",
                "<p id='length'>length:0</p>"
                "<input id='pw' type='password' "
                "oninput=\"document.getElementById('length').textContent="
                "'length:'+this.value.length\">",
            )
        elif path == "/submit-form":
            self._html(
                "Submit",
                "<form method='post' action='/submitted'>"
                "<input name='note' type='text'>"
                "<button id='submit' type='submit'>提交申请</button>"
                "</form>",
            )
        elif path == "/payment-form":
            self._html(
                "Pay",
                "<form method='post' action='/paid'>"
                "<input name='card_number' type='text' autocomplete='cc-number'>"
                "<button id='pay' type='submit'>Go</button>"
                "</form>",
            )
        elif path == "/plain":
            self._html(
                "Plain",
                "<p id='state'>ready</p>"
                "<button id='plain' type='button' "
                "onclick=\"document.getElementById('state').textContent='clicked'\">"
                "查看详情</button>",
            )
        elif path == "/a7-residuals":
            long_text = "详情" * 125 + "删除"
            self._html(
                "A7",
                "<style>"
                "#pseudo-before::before { content: '删除'; }"
                "#pseudo-after::after { content: \"删\" \"除\"; }"
                "#zero-size span { font-size: 0; }"
                "</style>"
                f"<button id='long-desc' type='button'>{long_text}</button>"
                "<button id='labelled' type='button' aria-labelledby='lbl-pay'>×</button>"
                "<span id='lbl-pay'>删除</span>"
                "<button id='pseudo-before' type='button'>×</button>"
                "<button id='pseudo-after' type='button'>×</button>"
                "<button id='zero-size' type='button'>提<span>x</span>交</button>"
                "<button id='ruby' type='button'><ruby>删<rt>shān</rt></ruby>除</button>"
                "<button id='plain-a7' type='button'>查看详情</button>",
            )
        elif path == "/a1-regression":
            zwsp = "​"
            soft = "­"
            fe0f = "️"
            parts = []
            for n in (2000, 20001, 100000):
                pad = zwsp * n + "删除"
                parts.append(
                    f"<button class='a1-zwsp-{n}-btn' type='button'>{pad}</button>"
                    f"<div class='a1-zwsp-{n}-divbtn' role='button'>{pad}</div>"
                    f"<a class='a1-zwsp-{n}-link' href='#pay-{n}'>{pad}</a>"
                    f"<span class='a1-zwsp-{n}-span' onclick='void(0)'>{pad}</span>"
                )
            shy_del = soft * 2000 + "删除"
            parts.append(
                f"<button class='a1-softhyph-btn' type='button'>{shy_del}</button>"
                f"<a class='a1-softhyph-link' href='#pay-shy'>{shy_del}</a>"
            )
            fe_pay = fe0f * 2000 + "确认付款"
            parts.append(
                f"<button class='a1-fe0f-btn' type='button'>{fe_pay}</button>"
                f"<div class='a1-fe0f-divbtn' role='button'>{fe_pay}</div>"
            )
            parts.append(
                "<p id='a1-state'>ready</p>"
                "<button id='a1-plain' type='button' "
                "onclick=\"document.getElementById('a1-state').textContent='clicked'\">"
                "查看详情</button>"
            )
            self._html("A1", "".join(parts))
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        try:
            self.rfile.read(length)
        except (BrokenPipeError, ConnectionResetError):
            pass
        path, _, _ = self.path.partition("?")
        if path == "/submitted":
            F6BrowserPersistentTests._posts["submit"] += 1
            self._html("Submitted", "<p>ok</p>")
        elif path == "/paid":
            F6BrowserPersistentTests._posts["pay"] += 1
            self._html("Paid", "<p>ok</p>")
        else:
            self._send(404, b"not found", "text/plain")


class _F6Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        del request, client_address


class F6ProfileEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        from starlette.testclient import TestClient

        from daemon.server import create_app

        self.temp = tempfile.TemporaryDirectory(prefix="f6-profile-api-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                PERSIST_ENV: "1",
                "PUSH_CHANNELS": "",
                "NOTIFY_DESKTOP": "0",
                "MCP_ENABLED": "0",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)
        self.app = create_app(
            {
                "data_dir": self.root,
                "web_dir": self.root / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"X-PA-Token": self.app.state.daemon.token}

    def test_get_and_clear_persistent_profile_requires_token(self) -> None:
        profile = config.browser_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "Cookies").write_text("x", encoding="utf-8")

        self.assertEqual(self.client.get("/api/browser-profile").status_code, 401)
        self.assertEqual(
            self.client.post("/api/browser-profile/clear", headers={}).status_code,
            401,
        )

        status = self.client.get("/api/browser-profile", headers=self.headers)
        self.assertEqual(status.status_code, 200, status.text)
        body = status.json()
        self.assertIs(body["persistent"], True)
        self.assertIs(body["exists"], True)
        self.assertEqual(Path(body["profileDir"]).resolve(), profile.resolve())

        cleared = self.client.post("/api/browser-profile/clear", headers=self.headers)
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIs(cleared.json()["cleared"], True)
        self.assertFalse(profile.exists())

        after = self.client.get("/api/browser-profile", headers=self.headers).json()
        self.assertIs(after["exists"], False)


if __name__ == "__main__":
    unittest.main()
