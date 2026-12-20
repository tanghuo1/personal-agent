"""B5：夹具生成脚本访问本机 daemon 健康检查时绕过代理。

``scripts/make_datadir_fixture.py`` 轮询 ``http://127.0.0.1:<port>/api/health``。
若进程环境里设置了 ``HTTP_PROXY``，默认 opener 会把本机请求交给代理导致超时。
这里用本地假服务验证：代理指向不可达地址时，健康检查仍能连上本机。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import make_datadir_fixture  # noqa: E402

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


class _HealthHandler(BaseHTTPRequestHandler):
    token = "fixture-token"
    seen_tokens: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).seen_tokens.append(self.headers.get("x-pa-token", ""))
        if self.path != "/api/health":
            self.send_response(404)
            self.end_headers()
            return
        payload = json.dumps({"ok": True, "version": "test"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class FixtureHealthProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        _HealthHandler.seen_tokens = []
        self.server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _with_unreachable_proxy(self):
        env = {key: "" for key in PROXY_ENV_KEYS}
        env.update(
            {
                "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9",
                "http_proxy": "http://127.0.0.1:9",
                "https_proxy": "http://127.0.0.1:9",
                "all_proxy": "http://127.0.0.1:9",
            }
        )
        return mock.patch.dict(os.environ, env, clear=False)

    def test_health_check_bypasses_http_proxy(self) -> None:
        port = self.server.server_port
        with self._with_unreachable_proxy():
            payload = make_datadir_fixture._fetch_health(port, "fixture-token")
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload.get("version"), "test")
        self.assertEqual(_HealthHandler.seen_tokens, ["fixture-token"])


if __name__ == "__main__":
    unittest.main()
