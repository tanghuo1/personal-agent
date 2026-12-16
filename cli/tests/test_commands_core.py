"""斜杠命令注册表与 daemon 命令接口契约测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent.commands_core import COMMANDS, CommandDef
from cli import commands
from daemon.server import create_app


class CommandsCoreTests(unittest.TestCase):
    def test_commands_table_is_single_source_for_handlers(self) -> None:
        names = [command.name for command in COMMANDS]
        self.assertEqual(len(names), len(set(names)))
        for command in COMMANDS:
            self.assertIsInstance(command, CommandDef)
            self.assertTrue(command.name)
            self.assertTrue(command.description)
            self.assertTrue(command.usage)
            self.assertIn(command.handler_name, commands.__dict__)
        # 注册表覆盖 _HANDLERS 的全部命令，且不多不少。
        self.assertEqual(set(names), set(commands._HANDLERS))
        for command in COMMANDS:
            self.assertIs(
                commands._HANDLERS[command.name],
                commands.__dict__[command.handler_name],
            )
        self.assertEqual(
            commands.COMMAND_HELP,
            [(command.name, command.description) for command in COMMANDS],
        )


class CommandsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="commands-core-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "MAIL_ACCOUNTS": ""},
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
        self.token = self.app.state.daemon.token

    def test_get_commands_returns_all_handler_names_without_token(self) -> None:
        response = self.client.get("/api/commands")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIsInstance(payload, list)
        desktop_names = {
            command.name for command in COMMANDS if "desktop" in command.surfaces
        }
        self.assertEqual({item["name"] for item in payload}, desktop_names)
        self.assertNotIn("exit", {item["name"] for item in payload})
        for item in payload:
            self.assertEqual(set(item), {"name", "description", "usage"})
            self.assertTrue(item["description"])
            self.assertTrue(item["usage"])

    def test_post_command_requires_token(self) -> None:
        response = self.client.post("/api/command", json={"text": "/briefing"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthorized"})

        wrong = self.client.post(
            "/api/command",
            json={"text": "/briefing"},
            headers={"x-pa-token": "not-the-token"},
        )
        self.assertEqual(wrong.status_code, 401)

    def test_post_command_briefing_returns_output(self) -> None:
        response = self.client.post(
            "/api/command",
            json={"text": "/briefing"},
            headers={"x-pa-token": self.token},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"output"})
        self.assertIsInstance(payload["output"], str)
        self.assertIn("今天是", payload["output"])


if __name__ == "__main__":
    unittest.main()
