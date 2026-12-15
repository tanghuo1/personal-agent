"""M15 真实网页（只读第一步）回归测试：不需要 Chrome/Node，不访问网络。"""

from __future__ import annotations

import base64
import os
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest import mock

from agent import config
from tools import browser_tool, registry

REAL_ENV = browser_tool.REAL_ORIGINS_ENV
FIXTURE_ENV = browser_tool.ORIGINS_ENV
REAL_URL = "https://example.com/article"


class _FakeCDP:
    def __init__(self) -> None:
        self.blocked_documents: list[str] = []
        self.load_events = 0
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict | None = None, **kwargs: object) -> dict:
        self.calls.append((method, dict(params or {})))
        return {}

    def pump(self, timeout: float) -> bool:
        return False


class _FakeSession:
    def __init__(self, url: str | None = None, cdp: object | None = None) -> None:
        self.cdp = cdp if cdp is not None else _FakeCDP()
        self.last_url = url
        self.profile_dir = None


class _OriginEnvCase(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(
            os.environ, {REAL_ENV: "", FIXTURE_ENV: ""}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)


class RealOriginPolicyTests(_OriginEnvCase):
    def test_real_domain_rejected_when_allowed_origins_empty(self) -> None:
        result = browser_tool.check_url_policy(REAL_URL)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "url_not_allowed")
        self.assertIs(browser_tool._allowed_network_url(REAL_URL), False)

        opened = browser_tool.browser_open({"url": REAL_URL})
        self.assertIs(opened["ok"], False)
        self.assertEqual(opened["data"]["error_code"], "url_not_allowed")

    def test_configured_real_domain_allows_open_read_and_screenshot(self) -> None:
        os.environ[REAL_ENV] = "example.com, https://api.example.org:8443"
        for url in (
            REAL_URL,
            "http://example.com/",
            "https://api.example.org:8443/v1",
        ):
            with self.subTest(url=url):
                self.assertIsNone(browser_tool.check_url_policy(url), url)
                self.assertTrue(browser_tool._allowed_network_url(url), url)

        for rejected in (
            "https://evil.example/",
            "https://sub.example.com/",
            "http://example.com:8080/",
            "https://api.example.org/",
            "https://user:pass@example.com/",
        ):
            with self.subTest(rejected=rejected):
                self.assertIsNotNone(browser_tool.check_url_policy(rejected))
                self.assertFalse(browser_tool._allowed_network_url(rejected))

        fake = _FakeSession(REAL_URL)
        info = {
            "title": "Example",
            "url": REAL_URL,
            "text": "plain real page text",
            "ready": "complete",
        }
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_page_info", return_value=info),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
        ):
            read = browser_tool.browser_read({})
            self.assertIs(read["ok"], True, read["message"])
            self.assertEqual(read["data"]["final_url"], REAL_URL)
            self.assertIn("plain real page text", read["data"]["text"])
            self.assertIs(read["data"]["untrusted_content"], True)
            self.assertIs(read["data"]["real_page"], True)

        temp_ws = Path(tempfile.mkdtemp(prefix="m15-ws-"))
        self.addCleanup(shutil.rmtree, str(temp_ws), True)
        screenshot_cdp = _FakeCDP()
        png = b"\x89PNG\r\n\x1a\nfake-image-bytes"
        screenshot_cdp.call = mock.Mock(  # type: ignore[method-assign]
            return_value={"data": base64.b64encode(png).decode("ascii")}
        )
        shot_session = _FakeSession(REAL_URL, cdp=screenshot_cdp)
        with (
            mock.patch.object(browser_tool, "_SESSION", shot_session),
            mock.patch.object(browser_tool, "_page_info", return_value=info),
            mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
            mock.patch.object(config, "get_permission_mode", return_value="ask"),
            mock.patch.object(config, "workspace_root", return_value=temp_ws),
        ):
            shot = browser_tool.browser_screenshot({"filename": "page"})
        self.assertIs(shot["ok"], True, shot["message"])
        target = temp_ws / shot["data"]["path"]
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), png)
        self.assertEqual(shot["data"]["bytes"], len(png))

    def test_invalid_real_origin_config_fails_closed(self) -> None:
        for invalid in (
            "https://127.0.0.1",
            "http://localhost",
            "*.example.com",
            "https://example.com/path",
            "https://user:pass@example.com",
        ):
            with self.subTest(invalid=invalid):
                os.environ[REAL_ENV] = invalid
                result = browser_tool.check_url_policy(REAL_URL)
                assert result is not None
                self.assertEqual(
                    result["data"]["error_code"],
                    "browser_allowed_origins_invalid",
                )

    def test_host_resolver_excludes_only_configured_real_domains(self) -> None:
        default_rules = browser_tool._host_resolver_rules()
        self.assertEqual(
            default_rules,
            "MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
        )
        os.environ[REAL_ENV] = "example.com"
        rules = browser_tool._host_resolver_rules()
        self.assertIn("EXCLUDE example.com", rules)
        self.assertIn("EXCLUDE 127.0.0.1", rules)


class RealOriginInteractionTests(_OriginEnvCase):
    def test_click_and_fill_always_need_confirmation_on_real_domain(self) -> None:
        os.environ[REAL_ENV] = "example.com"
        fake = _FakeSession(REAL_URL)
        for mode in ("ask", "auto", "readonly"):
            with (
                self.subTest(mode=mode),
                mock.patch.object(browser_tool, "_SESSION", fake),
                mock.patch.object(browser_tool, "_detect_markers", return_value=[]),
                mock.patch.object(
                    browser_tool,
                    "_evaluate",
                    side_effect=AssertionError("真实域名 click/fill 不得执行页面脚本"),
                ),
                mock.patch.object(config, "get_permission_mode", return_value=mode),
                registry.approved_tool_call("browser_click"),
                registry.approved_tool_call("browser_fill"),
            ):
                click = browser_tool.browser_click({"selector": "#submit"})
                self.assertIs(click["ok"], False)
                self.assertIs(click["data"]["needs_confirmation"], True)
                self.assertEqual(click["data"]["error_code"], "needs_confirmation")
                self.assertEqual(click["data"]["side_effect_state"], "none")

                fill = browser_tool.browser_fill(
                    {"selector": "#note", "text": "hello"}
                )
                self.assertIs(fill["ok"], False)
                self.assertIs(fill["data"]["needs_confirmation"], True)
                self.assertEqual(fill["data"]["error_code"], "needs_confirmation")
                self.assertEqual(fill["data"]["side_effect_state"], "none")

    def test_login_captcha_payment_markers_need_human_and_stop(self) -> None:
        os.environ[REAL_ENV] = "example.com"
        samples = {
            "login": "欢迎，请先登录后继续",
            "captcha": "请输入验证码完成人机验证",
            "payment": "订单已生成，请完成支付",
        }
        for group, text in samples.items():
            with self.subTest(group=group):
                hits = browser_tool._marker_hits(text)
                self.assertTrue(
                    any(hit.startswith(f"{group}:") for hit in hits), hits
                )

        fake = _FakeSession(REAL_URL)
        marker_info = {
            "title": "Login",
            "url": REAL_URL,
            "text": "请登录您的账号以继续",
            "ready": "complete",
        }
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(browser_tool, "_page_info", return_value=marker_info),
            mock.patch.object(
                browser_tool,
                "_detect_markers",
                return_value=["login:登录"],
            ),
        ):
            read = browser_tool.browser_read({})
        self.assertIs(read["ok"], False)
        self.assertIs(read["data"]["needs_human"], True)
        self.assertEqual(read["data"]["error_code"], "needs_human")
        self.assertNotIn("text", read["data"])

        # browser_open 在真实页面上检测到标记也返回 needs_human 并停止。
        open_cdp = _FakeCDP()
        open_cdp.call = mock.Mock(  # type: ignore[method-assign]
            return_value={"errorText": ""}
        )
        open_session = _FakeSession(cdp=open_cdp)
        with (
            mock.patch.object(browser_tool, "_ensure_session", return_value=open_session),
            mock.patch.object(browser_tool, "_wait_navigation"),
            mock.patch.object(browser_tool, "_page_info", return_value=marker_info),
            mock.patch.object(
                browser_tool,
                "_detect_markers",
                return_value=["captcha:验证码"],
            ),
            mock.patch.object(config, "get_permission_mode", return_value="ask"),
        ):
            opened = browser_tool.browser_open({"url": REAL_URL})
        self.assertIs(opened["ok"], False)
        self.assertIs(opened["data"]["needs_human"], True)
        self.assertEqual(opened["data"]["error_code"], "needs_human")
        self.assertNotIn("text", opened["data"])

        click_info = {"url": REAL_URL, "title": "Login", "text": "", "ready": "complete"}
        with (
            mock.patch.object(browser_tool, "_SESSION", fake),
            mock.patch.object(
                browser_tool, "_detect_markers", return_value=["payment:支付"]
            ),
            mock.patch.object(browser_tool, "_page_info", return_value=click_info),
        ):
            click = browser_tool.browser_click({"selector": "#submit"})
        self.assertIs(click["ok"], False)
        self.assertIs(click["data"]["needs_human"], True)
        self.assertEqual(click["data"]["error_code"], "needs_human")


if __name__ == "__main__":
    unittest.main()
