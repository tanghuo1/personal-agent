"""B4：发信撤回窗口偏好可清除（null 回到环境变量），上限 600 秒。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from agent import config, memory as agent_memory  # noqa: E402
from daemon.server import create_app  # noqa: E402


class MailDelayPreferenceBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b4-mail-delay-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = {
            "DATA_DIR": str(self.data_dir),
            "MAIL_SEND_DELAY_SECONDS": "",
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "NO_COLOR": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _client_with_headers(self):
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        daemon = app.state.daemon
        headers = {"X-PA-Token": daemon.token}
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.addCleanup(daemon.close)
        return client, headers

    def test_null_clears_preference_and_falls_back_to_env(self) -> None:
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "10"
        agent_memory.save_preferences({"mailSendDelaySeconds": 30})
        self.assertEqual(config.get_mail_send_delay_seconds(), 30.0)

        client, headers = self._client_with_headers()
        response = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": None},
        )
        self.assertEqual(response.status_code, 200, response.text)
        prefs = response.json()["preferences"]
        self.assertIsNone(prefs.get("mailSendDelaySeconds"))
        self.assertNotIn("mailSendDelaySeconds", agent_memory.load_preferences())
        self.assertEqual(config.get_mail_send_delay_seconds(), 10.0)

    def test_null_without_env_falls_back_to_zero(self) -> None:
        agent_memory.save_preferences({"mailSendDelaySeconds": 30})
        client, headers = self._client_with_headers()
        response = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": None},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)

    def test_delay_over_600_is_rejected(self) -> None:
        client, headers = self._client_with_headers()
        too_big = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": 601},
        )
        self.assertEqual(too_big.status_code, 400, too_big.text)
        self.assertNotIn("mailSendDelaySeconds", agent_memory.load_preferences())

        at_limit = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": 600},
        )
        self.assertEqual(at_limit.status_code, 200, at_limit.text)
        self.assertEqual(
            at_limit.json()["preferences"].get("mailSendDelaySeconds"), 600
        )
        self.assertEqual(config.get_mail_send_delay_seconds(), 600.0)


if __name__ == "__main__":
    unittest.main()
