"""S5：联网工具显式代理（OUTBOUND_PROXY）验收测试。"""

from __future__ import annotations

import json
import os
import shutil
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx

from agent import config, diagnostics
from tools import web_tools

PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def _clear_proxy_env() -> None:
    for name in PROXY_ENV_KEYS:
        for candidate in (name, name.lower()):
            os.environ.pop(candidate, None)


class _FakeProxyHandler(socketserver.StreamRequestHandler):
    """最小 HTTP 代理：记录请求行并返回一个 HTML 200 响应。"""

    def handle(self) -> None:
        line = self.rfile.readline()
        if not line:
            return
        self.server.request_lines.append(line.decode("latin-1").strip())
        # 读完请求头并排空请求体（POST 必须先读 body，否则服务端关闭连接时
        # Windows 会向仍在写请求体的客户端发 RST，造成偶发 WinError 10053）。
        content_length = 0
        while True:
            header = self.rfile.readline()
            if header in (b"\r\n", b"\n", b""):
                break
            name, _, value = header.decode("latin-1").partition(":")
            if name.strip().lower() == "content-length":
                try:
                    content_length = int(value.strip())
                except ValueError:
                    content_length = 0
        if content_length > 0:
            self.rfile.read(content_length)
        body = (
            "<!DOCTYPE html><html><head><title>代理页面</title></head>"
            "<body><p>经过代理返回的内容</p></body></html>"
        ).encode("utf-8")
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + body
        )
        self.wfile.write(response)
        self.wfile.flush()


class _FakeProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _FakeProxyHandler)
        self.request_lines: list[str] = []


class OutboundProxyTest(unittest.TestCase):
    HOST_IPS = {
        "proxy-target.test": "93.184.216.34",
        "public.test": "8.8.8.8",
    }

    def setUp(self) -> None:
        self.server = _FakeProxyServer(("127.0.0.1", 0))
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address[:2]
        self.proxy_url = f"http://{host}:{port}"

        resolver_patch = mock.patch.object(
            web_tools, "_resolve_host", side_effect=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)

    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        try:
            return (self.HOST_IPS[host],)
        except KeyError:
            raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}") from None

    def test_fetch_url_uses_configured_proxy(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["OUTBOUND_PROXY"] = self.proxy_url
            result = web_tools.fetch_url({"url": "http://proxy-target.test/page"})

        self.assertTrue(result["ok"], result["message"])
        self.assertTrue(self.server.request_lines, "代理应收到请求")
        self.assertTrue(
            any(
                line.startswith("GET ") and "/page" in line
                for line in self.server.request_lines
            ),
            self.server.request_lines,
        )
        self.assertIn("经过代理返回的内容", result["data"]["content"])

    def test_fetch_url_direct_when_proxy_not_configured(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text="<html><head><title>直连</title></head><body>直连内容</body></html>",
            )

        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            with mock.patch.object(
                web_tools,
                "_make_transport",
                return_value=httpx.MockTransport(handler),
            ):
                result = web_tools.fetch_url(
                    {"url": "http://proxy-target.test/direct"}
                )

        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.server.request_lines, [], "直连时代理不应收到请求")
        self.assertIn("直连内容", result["data"]["content"])

    def test_fetch_url_blocks_loopback_in_both_modes(self) -> None:
        for proxy_value in (None, self.proxy_url):
            with self.subTest(proxy=proxy_value):
                with mock.patch.dict(os.environ, {}, clear=False):
                    _clear_proxy_env()
                    if proxy_value is None:
                        os.environ.pop("OUTBOUND_PROXY", None)
                    else:
                        os.environ["OUTBOUND_PROXY"] = proxy_value
                    result = web_tools.fetch_url({"url": "http://127.0.0.1/"})

                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["data"].get("error_code"), "blocked_private_target"
                )
        self.assertEqual(self.server.request_lines, [])

    def test_diagnostics_reports_outbound_mode_and_masks(self) -> None:
        secret = "proxy-" + "secret-value"
        proxy = f"http://alice:{secret}@proxy.example:3128"
        data_dir = Path(tempfile.mkdtemp(prefix="s5-diagnostics-"))
        self.addCleanup(shutil.rmtree, str(data_dir), True)
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["OUTBOUND_PROXY"] = proxy
            report = diagnostics.collect_diagnostics(
                data_dir=data_dir, gateway_timeout=0.1
            )

        outbound = next(c for c in report["checks"] if c["id"] == "outbound")
        rendered = json.dumps(report, ensure_ascii=False)
        self.assertIn("出站方式", rendered)
        self.assertIn("出站方式 = 代理（http://alice:***@proxy.example:3128）", rendered)
        self.assertNotIn(secret, rendered)
        self.assertEqual(outbound["status"], "ok")
        self.assertEqual(outbound["detail"]["mode"], "proxy")

        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ.pop("OUTBOUND_PROXY", None)
            direct = config.get_outbound_proxy()
            report_direct = diagnostics.collect_diagnostics(
                data_dir=data_dir, gateway_timeout=0.1
            )
        self.assertEqual(direct, "")
        direct_outbound = next(
            c for c in report_direct["checks"] if c["id"] == "outbound"
        )
        self.assertIn("出站方式 = 直连", json.dumps(direct_outbound, ensure_ascii=False))
        self.assertEqual(direct_outbound["detail"]["mode"], "direct-only")


if __name__ == "__main__":
    unittest.main()
