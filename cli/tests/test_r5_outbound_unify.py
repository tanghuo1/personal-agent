"""R5：剩余 urllib 出站统一到 outbound_policy。

先红后绿：这些测试在 R5 改动前的代码上必须失败。
覆盖三处出站入口（日历 ICS 订阅、daemon 外部推送、watch URL 监控）：
- 请求走显式 ``OUTBOUND_PROXY``，环境 ``HTTP_PROXY`` 等不生效；
- 未配置 ``OUTBOUND_PROXY`` 时直连，环境 ``HTTP_PROXY`` 不生效；
- ICS 订阅与 watch 的 URL 在发请求前拒绝回环/内网地址。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx

try:
    from tests.test_outbound_proxy import _FakeProxyServer, _clear_proxy_env
except ImportError:  # unittest discover -s tests
    from test_outbound_proxy import _FakeProxyServer, _clear_proxy_env  # type: ignore

from daemon import pushers
from tools import calendar_tools, outbound_policy, watch_tools, web_tools

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
)


def _set_env_proxy(url: str) -> None:
    for name in PROXY_ENV_KEYS:
        os.environ[name] = url
        os.environ[name.lower()] = url


class R5OutboundUnifyTests(unittest.TestCase):
    HOST_IPS = {
        "proxy-target.test": "93.184.216.34",
    }

    def setUp(self) -> None:
        self.servers: list[_FakeProxyServer] = []
        self.server = self._start_proxy()
        self.trap_server = self._start_proxy()
        host, port = self.server.server_address[:2]
        self.proxy_url = f"http://{host}:{port}"
        trap_host, trap_port = self.trap_server.server_address[:2]
        self.trap_url = f"http://{trap_host}:{trap_port}"

        resolver_patch = mock.patch.object(
            web_tools, "_resolve_host", side_effect=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)

    def _start_proxy(self) -> _FakeProxyServer:
        server = _FakeProxyServer(("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.servers.append(server)
        return server

    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        try:
            return (self.HOST_IPS[host],)
        except KeyError:
            raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}") from None

    def _mock_transport(self, seen: list[httpx.Request], body: bytes):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=body)

        return mock.patch.object(
            outbound_policy,
            "make_transport",
            return_value=httpx.MockTransport(handler),
        )

    # -- 显式 OUTBOUND_PROXY：三处都必须经过代理，环境代理无效 ------------
    def test_calendar_ics_uses_outbound_proxy_and_ignores_env_proxy(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["OUTBOUND_PROXY"] = self.proxy_url
            _set_env_proxy(self.trap_url)
            text = calendar_tools._fetch_ics_url(
                "http://proxy-target.test/cal.ics"
            )

        self.assertTrue(
            any("/cal.ics" in line for line in self.server.request_lines),
            self.server.request_lines,
        )
        self.assertEqual(self.trap_server.request_lines, [])
        self.assertIn("经过代理返回的内容", text)

    def test_watch_url_uses_outbound_proxy_and_ignores_env_proxy(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["OUTBOUND_PROXY"] = self.proxy_url
            _set_env_proxy(self.trap_url)
            state = watch_tools._url_state("http://proxy-target.test/feed")

        self.assertTrue(
            any("/feed" in line for line in self.server.request_lines),
            self.server.request_lines,
        )
        self.assertEqual(self.trap_server.request_lines, [])
        self.assertNotEqual(state, "error")
        self.assertEqual(len(state), 64)
        self.assertEqual(state, hashlib.sha256(actual_body()).hexdigest())

    def test_pusher_uses_outbound_proxy_and_ignores_env_proxy(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["OUTBOUND_PROXY"] = self.proxy_url
            _set_env_proxy(self.trap_url)
            ok = pushers.FeishuWebhookPusher(
                "http://proxy-target.test/hook"
            ).send("标题", "正文")

        self.assertTrue(ok)
        self.assertTrue(
            any(
                line.startswith("POST ") and "/hook" in line
                for line in self.server.request_lines
            ),
            self.server.request_lines,
        )
        self.assertEqual(self.trap_server.request_lines, [])

    # -- 未配置 OUTBOUND_PROXY：直连，环境 HTTP_PROXY 不影响结果 ----------
    def test_calendar_and_watch_ignore_env_proxy_when_direct(self) -> None:
        seen: list[httpx.Request] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            _set_env_proxy(self.proxy_url)
            with self._mock_transport(seen, b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"):
                text = calendar_tools._fetch_ics_url(
                    "http://proxy-target.test/cal.ics"
                )
                state = watch_tools._url_state("http://proxy-target.test/feed")

        self.assertEqual(self.server.request_lines, [])
        self.assertEqual(len(seen), 2)
        self.assertEqual([request.headers.get("host") for request in seen],
                         ["proxy-target.test", "proxy-target.test"])
        self.assertIn("BEGIN:VCALENDAR", text)
        self.assertEqual(
            state, hashlib.sha256(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n").hexdigest()
        )

    def test_pusher_ignores_env_proxy_when_direct(self) -> None:
        seen: list[httpx.Request] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            _set_env_proxy(self.proxy_url)
            with self._mock_transport(seen, b"{}"):
                ok = pushers.FeishuWebhookPusher(
                    "http://proxy-target.test/hook"
                ).send("标题", "正文")

        self.assertTrue(ok)
        self.assertEqual(self.server.request_lines, [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "POST")
        self.assertEqual(str(seen[0].url), "http://proxy-target.test/hook")

    # -- ICS 订阅与 watch：发请求前拒绝回环/内网 --------------------------- #
    def test_ics_subscription_rejects_loopback(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            with self.assertRaises(outbound_policy.OutboundPolicyError) as ctx:
                calendar_tools._fetch_ics_url("http://127.0.0.1/x.ics")
            self.assertEqual(ctx.exception.error_code, "blocked_private_target")

            with tempfile.TemporaryDirectory(prefix="r5-calendar-") as tmp:
                result = calendar_tools.calendar_sync_external(
                    urls=["http://127.0.0.1/x.ics"], data_dir=Path(tmp)
                )
        self.assertFalse(result["ok"], result)
        self.assertIn("拒绝", result["message"])
        self.assertEqual(self.server.request_lines, [])
        self.assertEqual(self.trap_server.request_lines, [])

    def test_watch_url_rejects_loopback_before_request(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            with self.assertLogs("tools.watch_tools", level="WARNING") as logs:
                state = watch_tools._url_state("http://127.0.0.1:9/x")
        self.assertEqual(state, "error")
        self.assertIn("非公网地址", "\n".join(logs.output))


# 与 tests/test_outbound_proxy.py 的假代理响应体保持一致。
def actual_body() -> bytes:
    return (
        "<!DOCTYPE html><html><head><title>代理页面</title></head>"
        "<body><p>经过代理返回的内容</p></body></html>"
    ).encode("utf-8")


if __name__ == "__main__":
    unittest.main()
