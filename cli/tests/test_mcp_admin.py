"""P4-4：MCP 安装向导（mcp.json 管理 + 单 server 连接测试 + daemon 路由）。"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient

from daemon import mcp_admin
from daemon.server import create_app


class McpAdminFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agent-mcp-admin-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.path = self.data_dir / "mcp.json"

    def test_add_list_update_delete_roundtrip(self) -> None:
        entry = mcp_admin.add_server(
            {
                "name": "files",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "server-filesystem", "D:/tmp"],
                "env": {"TOKEN": "secret"},
            },
            self.data_dir,
        )
        self.assertEqual(entry["name"], "files")
        self.assertEqual(entry["transport"], "stdio")
        self.assertEqual(entry["command"], "npx")
        self.assertEqual(entry["args"], ["-y", "server-filesystem", "D:/tmp"])
        self.assertNotIn("env", entry, "列表/返回值不应泄露 env")

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["servers"][0]["env"], {"TOKEN": "secret"})

        listed = mcp_admin.list_servers(self.data_dir)
        self.assertEqual([item["name"] for item in listed], ["files"])
        self.assertEqual(listed[0]["transport"], "stdio")

        updated = mcp_admin.update_server(
            "files",
            {"transport": "http", "url": "https://example.com/mcp"},
            self.data_dir,
        )
        self.assertEqual(updated["transport"], "http")
        self.assertEqual(updated["url"], "https://example.com/mcp")
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("command", raw["servers"][0])
        self.assertNotIn("env", raw["servers"][0])

        removed = mcp_admin.delete_server("files", self.data_dir)
        self.assertEqual(removed["name"], "files")
        self.assertEqual(mcp_admin.list_servers(self.data_dir), [])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["servers"], [])

    def test_name_validation_and_case_insensitive_uniqueness(self) -> None:
        mcp_admin.add_server({"name": "server_1", "command": "echo"}, self.data_dir)
        with self.assertRaises(mcp_admin.McpAdminError) as caught:
            mcp_admin.add_server(
                {"name": "SERVER_1", "command": "echo"}, self.data_dir
            )
        self.assertIn("已存在", str(caught.exception))
        self.assertEqual(len(mcp_admin.list_servers(self.data_dir)), 1)

        for name in ("bad name", "a/b", "", "x" * 65, "中文"):
            with self.subTest(name=name):
                with self.assertRaises(mcp_admin.McpAdminError):
                    mcp_admin.add_server({"name": name, "command": "echo"}, self.data_dir)

    def test_atomic_write_preserves_unknown_keys(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "version": 7,
                    "servers": [
                        {
                            "name": "old",
                            "command": "echo",
                            "args": [],
                            "customFlag": {"keep": True},
                        }
                    ],
                    "extra": "keep",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mcp_admin.add_server({"name": "new", "url": "https://example.com/mcp"}, self.data_dir)
        mcp_admin.update_server("old", {"command": "echo2"}, self.data_dir)

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 7)
        self.assertEqual(raw["extra"], "keep")
        old = next(item for item in raw["servers"] if item["name"] == "old")
        self.assertEqual(old["command"], "echo2")
        self.assertEqual(old["customFlag"], {"keep": True})

    def test_bad_json_write_operations_never_touch_file(self) -> None:
        broken = '{"servers": [ this is not json'
        self.path.write_text(broken, encoding="utf-8")
        before = self.path.read_bytes()

        operations = (
            lambda: mcp_admin.add_server({"name": "x", "command": "echo"}, self.data_dir),
            lambda: mcp_admin.update_server("x", {"command": "echo"}, self.data_dir),
            lambda: mcp_admin.delete_server("x", self.data_dir),
        )
        for operation in operations:
            with self.assertRaises(mcp_admin.McpAdminError) as caught:
                operation()
            self.assertEqual(caught.exception.status, 400)
            self.assertIn("不是合法 JSON", str(caught.exception))
            self.assertEqual(self.path.read_bytes(), before, "坏 JSON 原文件被覆盖")

    def test_delete_and_update_unknown_name_report_404(self) -> None:
        mcp_admin.add_server({"name": "known", "command": "echo"}, self.data_dir)
        with self.assertRaises(mcp_admin.McpAdminError) as caught:
            mcp_admin.delete_server("missing", self.data_dir)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(mcp_admin.McpAdminError) as caught:
            mcp_admin.update_server("missing", {"command": "echo"}, self.data_dir)
        self.assertEqual(caught.exception.status, 404)

    def test_transport_validation(self) -> None:
        for payload in (
            {"name": "bad-url", "transport": "http", "url": "ftp://example.com"},
            {"name": "both", "command": "echo", "url": "https://example.com"},
            {"name": "neither"},
            {"name": "bad-args", "command": "echo", "args": "not-a-list"},
            {"name": "bad-env", "command": "echo", "env": ["x"]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(mcp_admin.McpAdminError):
                    mcp_admin.add_server(payload, self.data_dir)
        self.assertFalse(self.path.exists())

    def test_test_server_online_and_degraded(self) -> None:
        mcp_admin.add_server({"name": "probe", "command": "echo"}, self.data_dir)

        class FakeConnection:
            def __init__(self, name, spec, timeout):
                self.name = name
                self.timeout = timeout
                self.error = ""
                self.status = "pending"

            def request(self, factory, timeout=None):
                return SimpleNamespace(
                    tools=[SimpleNamespace(name="echo"), SimpleNamespace(name="ping")]
                )

            def mark_failed(self, error):
                self.status = "degraded"
                self.error = error

            def close(self):
                pass

        bridge = importlib.import_module("agent.mcp_bridge")
        with (
            mock.patch.object(bridge, "_ServerConnection", FakeConnection),
            mock.patch.object(bridge, "_connect", lambda connection: True),
        ):
            online = mcp_admin.test_server("probe", self.data_dir, timeout=0.5)
        self.assertEqual(online["status"], "online")
        self.assertEqual(online["tools"], ["echo", "ping"])
        self.assertEqual(online["toolCount"], 2)

        def timeout_connect(connection):
            connection.error = "连接超时（5 秒）"
            connection.status = "degraded"
            return False

        with (
            mock.patch.object(bridge, "_ServerConnection", FakeConnection),
            mock.patch.object(bridge, "_connect", timeout_connect),
        ):
            degraded = mcp_admin.test_server("probe", self.data_dir, timeout=0.5)
        self.assertEqual(degraded["status"], "degraded")
        self.assertIn("超时", degraded["error"])

        with self.assertRaises(mcp_admin.McpAdminError) as caught:
            mcp_admin.test_server("missing", self.data_dir)
        self.assertEqual(caught.exception.status, 404)


ECHO_SCRIPT = '''from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo")


@mcp.tool()
def echo(text: str) -> str:
    """回显文本"""
    return text


if __name__ == "__main__":
    mcp.run()
'''


class McpAdminDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agent-mcp-admin-daemon-")
        self.addCleanup(self.temp.cleanup)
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
        self.headers = {"X-PA-Token": self.app.state.daemon.token}
        self.config_path = self.data_dir / "mcp.json"

    def test_routes_require_token(self) -> None:
        self.assertEqual(self.client.get("/api/mcp/servers").status_code, 401)
        self.assertEqual(
            self.client.post("/api/mcp/servers", json={}).status_code, 401
        )

    def test_wizard_flow_and_bad_json_guard(self) -> None:
        script = self.data_dir / "echo_mcp.py"
        script.write_text(ECHO_SCRIPT, encoding="utf-8")

        payload = {
            "name": "echo",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(script)],
        }
        created = self.client.post(
            "/api/mcp/servers", json=payload, headers=self.headers
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["server"]["name"], "echo")

        listed = self.client.get("/api/mcp/servers", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(
            [item["name"] for item in listed.json()["servers"]], ["echo"]
        )
        self.assertEqual(listed.json()["servers"][0]["transport"], "stdio")

        duplicate = self.client.post(
            "/api/mcp/servers", json=payload, headers=self.headers
        )
        self.assertEqual(duplicate.status_code, 400)

        updated = self.client.put(
            "/api/mcp/servers/echo",
            json={**payload, "args": [str(script)]},
            headers=self.headers,
        )
        self.assertEqual(updated.status_code, 200, updated.text)

        missing = self.client.put(
            "/api/mcp/servers/missing",
            json={"command": "echo"},
            headers=self.headers,
        )
        self.assertEqual(missing.status_code, 404)

        if importlib.util.find_spec("mcp") is None:
            self.skipTest("mcp SDK 未安装，跳过真实连接测试")
        tested = self.client.post(
            "/api/mcp/servers/echo/test", headers=self.headers
        )
        self.assertEqual(tested.status_code, 200, tested.text)
        result = tested.json()
        self.assertEqual(result["status"], "online", result)
        self.assertIn("echo", result["tools"])

        deleted = self.client.delete(
            "/api/mcp/servers/echo", headers=self.headers
        )
        self.assertEqual(deleted.status_code, 200)
        after = self.client.get("/api/mcp/servers", headers=self.headers)
        self.assertEqual(after.json()["servers"], [])
        self.assertEqual(
            json.loads(self.config_path.read_text(encoding="utf-8"))["servers"], []
        )

        unknown_delete = self.client.delete(
            "/api/mcp/servers/nope", headers=self.headers
        )
        self.assertEqual(unknown_delete.status_code, 404)

        self.config_path.write_text('{"servers": [broken', encoding="utf-8")
        before = self.config_path.read_bytes()
        bad = self.client.post(
            "/api/mcp/servers",
            json={"name": "again", "command": "echo"},
            headers=self.headers,
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不是合法 JSON", bad.json()["error"])
        self.assertEqual(self.config_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()