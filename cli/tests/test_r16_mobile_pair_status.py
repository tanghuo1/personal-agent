"""R16 手机端配对状态：MOBILE_ENABLED 关闭 / 缺少 Tailscale / 已启用。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import mobile
from daemon.server import create_app


class MobilePairStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r16-mobile-pair-")
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MOBILE_ENABLED": "",
                "MOBILE_HOST": "100.64.1.2",
                "MOBILE_PORT": "8787",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"x-pa-token": self.daemon.token}

    def test_disabled_by_default_reports_mobile_enabled_hint(self) -> None:
        response = self.client.get("/api/mobile/pair", headers=self.headers)
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertFalse(body.get("enabled"))
        self.assertIn("MOBILE_ENABLED", body.get("error", ""))

    def test_enabled_without_tailscale_reports_tailscale_hint(self) -> None:
        with (
            mock.patch.dict(
                os.environ,
                {"MOBILE_ENABLED": "1", "MOBILE_HOST": "auto"},
                clear=False,
            ),
            mock.patch.object(
                mobile,
                "list_local_ipv4_addresses",
                return_value=["127.0.0.1", "192.168.1.50"],
            ),
        ):
            response = self.client.get("/api/mobile/pair", headers=self.headers)
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertTrue(body.get("enabled"))
        self.assertIn("Tailscale", body.get("error", ""))
        self.assertIn("MOBILE_HOST", body.get("error", ""))

    def test_enabled_with_explicit_host_returns_pair_url(self) -> None:
        expected_token = mobile.load_or_create_mobile_token(
            self.daemon.daemon_dir, main_token=self.daemon.token
        )
        with mock.patch.dict(
            os.environ, {"MOBILE_ENABLED": "1"}, clear=False
        ):
            response = self.client.get("/api/mobile/pair", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"url": f"http://100.64.1.2:8787/#token={expected_token}"},
        )

    def test_running_mobile_server_returns_url_even_if_env_flag_missing(self) -> None:
        self.daemon.mobile_host = "100.64.9.9"
        self.daemon.mobile_port = 9999
        self.daemon.mobile_token = "mobile-token-running"
        with mock.patch.dict(
            os.environ, {"MOBILE_ENABLED": ""}, clear=False
        ):
            response = self.client.get("/api/mobile/pair", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"url": "http://100.64.9.9:9999/#token=mobile-token-running"},
        )

    def test_startup_failure_is_surfaced(self) -> None:
        self.daemon.mobile_error = "手机端端口 8787 已被占用"
        response = self.client.get("/api/mobile/pair", headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertIn("已被占用", response.json().get("error", ""))


if __name__ == "__main__":
    unittest.main()
