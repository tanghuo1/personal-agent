"""B2：撤回窗口旧偏好夹到上限，/clear 归档最多保留最近 20 个。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from agent import config, config_prefs  # noqa: E402
from agent import memory as agent_memory  # noqa: E402
from agent.memory import history as history_module  # noqa: E402
from daemon.server import create_app  # noqa: E402


class MailDelayPreferenceClampTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b2-mail-delay-")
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

    def test_preference_over_600_clamps_to_600_and_warns_once(self) -> None:
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "10"
        agent_memory.save_preferences({"mailSendDelaySeconds": 900})
        with mock.patch.object(config_prefs, "_mail_send_delay_clamp_warned", False):
            with self.assertLogs("agent.config", level="WARNING") as logs:
                self.assertEqual(config.get_mail_send_delay_seconds(), 600.0)
                self.assertEqual(config.get_mail_send_delay_seconds(), 600.0)
        warnings = [
            line for line in logs.output if "mailSendDelaySeconds" in line
        ]
        self.assertEqual(len(warnings), 1, logs.output)


class ClearArchiveRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b2-clear-archive-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "MAIL_ACCOUNTS": ""},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.addCleanup(self.daemon.close)
        self.token = self.daemon.token

    def post_command(self, text: str, session_id: str | None = None):
        body: dict[str, str] = {"text": text}
        if session_id is not None:
            body["sessionId"] = session_id
        return self.client.post(
            "/api/command",
            json=body,
            headers={"x-pa-token": self.token},
        )

    def test_21st_clear_keeps_only_20_newest_archives(self) -> None:
        session_id = "sess-a"
        self.daemon.store.upsert_session(
            session_id,
            model="default-model",
            permission_mode="ask",
            mode="normal",
        )
        session_dir = self.data_dir / "sessions" / session_id
        history_path = session_dir / "history.json"
        with mock.patch(
            "daemon.command_session._cleared_stamp", return_value="20261220-120000"
        ):
            for index in range(21):
                history_module.write_history(
                    [{"role": "user", "content": f"clear-{index}"}],
                    path=history_path,
                )
                response = self.post_command("/clear", session_id)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("已清空", response.json()["output"])

        archives = sorted(session_dir.glob("history.cleared-*.json"))
        self.assertEqual(len(archives), 20)
        oldest = session_dir / "history.cleared-20261220-120000.json"
        second_oldest = session_dir / "history.cleared-20261220-120000-1.json"
        newest = session_dir / "history.cleared-20261220-120000-20.json"
        self.assertFalse(oldest.exists())
        self.assertTrue(second_oldest.is_file())
        self.assertEqual(
            [item["content"] for item in history_module.read_history(second_oldest)],
            ["clear-1"],
        )
        self.assertTrue(newest.is_file())
        self.assertEqual(
            [item["content"] for item in history_module.read_history(newest)],
            ["clear-20"],
        )


if __name__ == "__main__":
    unittest.main()
