"""CLI-P0-02: ``GET /api/health`` 的鉴权、响应形状与轻量性。

只验证 HTTP 层：不启动真实 uvicorn，不访问模型网关或网络。
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import DAEMON_VERSION, create_app


class DaemonHealthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": data_dir,
                # 避免测试意外挂载仓库里的前端资源。
                "web_dir": data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token

    def get_health(self, token: str | None):
        headers = {} if token is None else {"x-pa-token": token}
        return self.client.get("/api/health", headers=headers)

    def test_missing_or_wrong_token_is_unauthorized(self) -> None:
        missing = self.get_health(None)
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.json(), {"error": "unauthorized"})

        wrong = self.get_health("not-the-token")
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.json(), {"error": "unauthorized"})

    def test_health_returns_expected_shape_without_secrets(self) -> None:
        response = self.get_health(self.token)
        self.assertEqual(response.status_code, 200)
        payload = response.json()

        self.assertEqual(
            set(payload),
            {"ok", "pid", "version", "protocol"},
        )
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["protocol"], protocol.PROTOCOL_VERSION)
        self.assertIsInstance(payload["version"], str)
        self.assertTrue(payload["version"])

        # 响应绝不能回显 token 或附带其他凭据字段。
        self.assertEqual(payload["version"], DAEMON_VERSION)
        self.assertNotIn("token", payload)
        self.assertNotIn(self.token, response.text)

    def test_health_is_fast_and_does_not_touch_model_or_network(self) -> None:
        with mock.patch.object(
            self.app.state.daemon,
            "model_catalog",
            side_effect=AssertionError("health must not read the model catalog"),
        ):
            started = time.monotonic()
            response = self.get_health(self.token)
            elapsed = time.monotonic() - started

        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["ok"], True)
        # 本机内存常量响应；1 秒是很宽松的上限，只用于拦住联网/读模型的回归。
        self.assertLess(elapsed, 1.0)

    def test_health_rejects_non_get_methods(self) -> None:
        response = self.client.post(
            "/api/health", headers={"x-pa-token": self.token}
        )
        self.assertEqual(response.status_code, 405)


if __name__ == "__main__":
    unittest.main()
