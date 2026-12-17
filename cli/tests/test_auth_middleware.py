"""Daemon HTTP 鉴权中间件验收测试。

验证 TokenAuthMiddleware 统一拦截所有原有受保护接口：无 token 一律 401，
公开白名单路径（显式列出）仍可匿名访问。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from daemon.server import create_app


# 原有受保护 HTTP 接口清单（方法, 路径占位值）；每个接口都要求 x-pa-token。
PROTECTED_ENDPOINTS = [
    ("GET", "/api/health"),
    ("POST", "/api/command"),
    ("GET", "/api/today"),
    ("GET", "/api/inbox"),
    ("GET", "/api/mail/read?uid=1"),
    ("POST", "/api/mail/test"),
    ("GET", "/api/calendar"),
    ("GET", "/api/watches"),
    ("GET", "/api/mobile/pair"),
    ("GET", "/api/sessions"),
    ("GET", "/api/models"),
    ("GET", "/api/tasks"),
    ("GET", "/api/runs?sessionId=s1"),
    ("GET", "/api/schedules"),
    ("POST", "/api/schedules"),
    ("PATCH", "/api/schedules/s1"),
    ("DELETE", "/api/schedules/s1"),
    ("POST", "/api/transcribe"),
    ("GET", "/api/tools"),
    ("GET", "/api/diagnostics"),
    ("GET", "/api/memory"),
    ("POST", "/api/memory/fact_001/confirm"),
    ("DELETE", "/api/memory/fact_001"),
    ("PATCH", "/api/preferences"),
    ("GET", "/api/project-rules"),
    ("GET", "/api/mcp"),
    ("POST", "/api/mcp/reload"),
    ("GET", "/api/mcp/servers"),
    ("POST", "/api/mcp/servers"),
    ("PUT", "/api/mcp/servers/demo"),
    ("DELETE", "/api/mcp/servers/demo"),
    ("POST", "/api/mcp/servers/demo/test"),
    ("GET", "/api/logs?name=shell"),
    ("GET", "/api/sessions/s1/checkpoints"),
    ("POST", "/api/sessions/s1/checkpoints"),
    ("POST", "/api/sessions/s1/checkpoints/cp1/restore"),
    ("PATCH", "/api/sessions/s1"),
    ("DELETE", "/api/sessions/s1"),
    ("GET", "/api/notifications"),
    ("POST", "/api/notifications/n1/read"),
    ("POST", "/api/notifications/read-all"),
    ("GET", "/api/actions"),
    ("POST", "/api/actions/clear"),
    ("GET", "/api/usage"),
    ("POST", "/api/mail/queue/q1/withdraw"),
]


class AuthMiddlewareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="auth-middleware-")
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token

    def test_every_protected_endpoint_requires_token(self) -> None:
        for method, path in PROTECTED_ENDPOINTS:
            with self.subTest(method=method, path=path):
                response = self.client.request(method, path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})

    def test_wrong_token_is_rejected_for_protected_endpoints(self) -> None:
        for method, path in PROTECTED_ENDPOINTS:
            with self.subTest(method=method, path=path):
                response = self.client.request(
                    method, path, headers={"x-pa-token": "not-the-token"}
                )
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})

    def test_valid_token_passes_through(self) -> None:
        response = self.client.get(
            "/api/health", headers={"x-pa-token": self.token}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["ok"], True)

    def test_public_whitelist_paths_need_no_token(self) -> None:
        for path in ("/", "/api/commands", "/api/mail/presets"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)

    def test_middleware_rejects_before_body_parsing(self) -> None:
        response = self.client.post(
            "/api/command",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthorized"})


if __name__ == "__main__":
    unittest.main()
