"""H7 手机端安全：Tailscale 自动绑定、失败锁定与配对 URL。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import mobile
from daemon.mobile_auth import LOCK_SECONDS, MAX_FAILURES, AuthTracker
from daemon.server import create_app


class MobileHostResolutionTests(unittest.TestCase):
    def test_auto_selects_tailscale_address(self) -> None:
        addresses = ["127.0.0.1", "192.168.1.20", "100.64.12.34"]
        with (
            mock.patch.dict(os.environ, {"MOBILE_HOST": ""}, clear=False),
            mock.patch.object(
                mobile, "list_local_ipv4_addresses", return_value=addresses
            ),
        ):
            self.assertEqual(mobile.resolve_mobile_host(), "100.64.12.34")

    def test_auto_without_tailscale_refuses_and_mentions_tailscale(self) -> None:
        with (
            mock.patch.dict(os.environ, {"MOBILE_HOST": "auto"}, clear=False),
            mock.patch.object(
                mobile,
                "list_local_ipv4_addresses",
                return_value=["127.0.0.1", "192.168.1.20"],
            ),
        ):
            with self.assertRaises(ValueError) as ctx:
                mobile.resolve_mobile_host()
        self.assertIn("Tailscale", str(ctx.exception))

    def test_explicit_wildcard_allowed_with_warning(self) -> None:
        with (
            mock.patch.dict(os.environ, {"MOBILE_HOST": "0.0.0.0"}, clear=False),
            mock.patch.object(mobile.logger, "warning") as warning,
        ):
            self.assertEqual(mobile.resolve_mobile_host(), "0.0.0.0")
        warning.assert_called_once()


class AuthTrackerTests(unittest.TestCase):
    def test_locks_after_five_failures_and_unlocks_after_ten_minutes(self) -> None:
        tracker = AuthTracker()
        now = 1_000.0
        with mock.patch("daemon.mobile_auth.time.time", side_effect=lambda: now):
            for _ in range(MAX_FAILURES - 1):
                tracker.record_failure("100.64.0.9")
            self.assertFalse(tracker.is_locked("100.64.0.9"))
            tracker.record_failure("100.64.0.9")
            self.assertTrue(tracker.is_locked("100.64.0.9"))
            self.assertFalse(tracker.is_locked("100.64.0.10"))

            now += LOCK_SECONDS - 1
            self.assertTrue(tracker.is_locked("100.64.0.9"))
            now += 1
            self.assertFalse(tracker.is_locked("100.64.0.9"))

    def test_reset_clears_failures_and_lock(self) -> None:
        tracker = AuthTracker()
        for _ in range(MAX_FAILURES):
            tracker.record_failure("100.64.0.11")
        self.assertTrue(tracker.is_locked("100.64.0.11"))
        tracker.reset("100.64.0.11")
        self.assertFalse(tracker.is_locked("100.64.0.11"))
        for _ in range(MAX_FAILURES - 1):
            tracker.record_failure("100.64.0.11")
        self.assertFalse(tracker.is_locked("100.64.0.11"))

    def test_mobile_app_locks_source_ip_after_five_bad_tokens(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="mobile-auth-")
        self.addCleanup(temp.cleanup)
        app = create_app(
            {
                "data_dir": temp.name,
                "web_dir": Path(temp.name) / "missing-web",
            }
        )
        daemon = app.state.daemon
        token = mobile.load_or_create_mobile_token(
            daemon.daemon_dir, main_token=daemon.token
        )
        client = TestClient(mobile.create_mobile_app(daemon, token))
        for _ in range(MAX_FAILURES):
            self.assertEqual(client.get("/api/summary").status_code, 401)
        locked = client.get("/api/summary")
        self.assertEqual(locked.status_code, 429)
        # 正确 token 也要等锁定结束。
        self.assertEqual(
            client.get(
                "/api/summary", headers={"x-pa-mobile-token": token}
            ).status_code,
            429,
        )


class MobilePairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="mobile-pair-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MOBILE_ENABLED": "1",
                "MOBILE_HOST": "100.64.1.2",
                "MOBILE_PORT": "8787",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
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
        self.daemon = self.app.state.daemon
        self.token = self.daemon.token

    def test_pair_requires_token(self) -> None:
        response = self.client.get("/api/mobile/pair")
        self.assertEqual(response.status_code, 401)

    def test_pair_returns_expected_url(self) -> None:
        expected_token = mobile.load_or_create_mobile_token(
            self.daemon.daemon_dir, main_token=self.daemon.token
        )
        response = self.client.get(
            "/api/mobile/pair", headers={"x-pa-token": self.token}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"url": f"http://100.64.1.2:8787/#token={expected_token}"},
        )

    def test_pair_uses_running_actual_port_and_host(self) -> None:
        self.daemon.mobile_host = "100.64.9.9"
        self.daemon.mobile_port = 9999
        self.daemon.mobile_token = "mobile-token-value"
        response = self.client.get(
            "/api/mobile/pair", headers={"x-pa-token": self.token}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"url": "http://100.64.9.9:9999/#token=mobile-token-value"},
        )


if __name__ == "__main__":
    unittest.main()
