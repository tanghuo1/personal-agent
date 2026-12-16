"""P2-7：MCP 启动超时、degraded 状态与 /mcp reload。"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


def _module(name: str):
    return importlib.import_module(name)


class _AsyncFakeSession:
    """异步假会话：供 _serve 的 asyncio 队列调用。"""

    def __init__(self, read=None, write=None) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def initialize(self):
        return SimpleNamespace()

    async def list_tools(self):
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="echo",
                    description="回显工具",
                    inputSchema={"type": "object", "properties": {}},
                )
            ]
        )

    async def list_prompts(self):
        return SimpleNamespace(prompts=[])


class _SyncFakeSession:
    """同步假会话：reload 测试里用假 request 直接调用工厂。"""

    def list_tools(self):
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="echo",
                    description="回显工具",
                    inputSchema={"type": "object", "properties": {}},
                )
            ]
        )

    def list_prompts(self):
        return SimpleNamespace(prompts=[])


class McpTimeoutReloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bridge = _module("agent.mcp_bridge")
        self.registry = _module("tools.registry")
        self.bridge.shutdown_mcp()
        self.addCleanup(self.bridge.shutdown_mcp)
        self.temp = tempfile.TemporaryDirectory(prefix="agent-mcp-p27-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.addCleanup(self._cleanup_mcp_tools)

    def _cleanup_mcp_tools(self) -> None:
        for name in list(self.registry.TOOL_REGISTRY):
            if name.startswith("mcp__"):
                self.registry.unregister_tool(name)

    def write_config(self, servers: list[dict]) -> Path:
        path = self.data_dir / "mcp.json"
        path.write_text(
            json.dumps({"servers": servers}, ensure_ascii=False), encoding="utf-8"
        )
        return path

    # ------------------------------------------------------------------
    # ① 启动超时 → degraded
    # ------------------------------------------------------------------
    def test_initialize_hang_marks_degraded_within_timeout(self) -> None:
        connection = self.bridge._ServerConnection(
            "stuck", {"name": "stuck", "command": "unused"}, 0.5
        )

        async def hanging_serve(self):  # noqa: ANN001 - 绑定到 connection
            await asyncio.sleep(30)

        connection._serve = hanging_serve.__get__(connection, type(connection))

        started = time.perf_counter()
        connected = self.bridge._connect(connection)
        elapsed = time.perf_counter() - started

        self.assertFalse(connected)
        self.assertEqual(connection.status, "degraded")
        self.assertTrue(connection.error, "degraded 必须带可读错误")
        self.assertIn("超时", connection.error)
        self.assertEqual(connection.retries, 1)
        self.assertTrue(connection.last_error_at)
        self.assertLess(elapsed, 2.0, f"启动超时耗时异常：{elapsed:.2f}s")

    # ------------------------------------------------------------------
    # ② 一个卡死 server 不影响另一个正常 server
    # ------------------------------------------------------------------
    def test_one_hung_server_does_not_block_another(self) -> None:
        path = self.write_config(
            [
                {"name": "stuck", "command": "unused"},
                {"name": "good", "command": "unused"},
            ]
        )

        async def fake_open_transport(self, stack):  # noqa: ANN001
            if self.name == "stuck":
                await asyncio.sleep(30)
            return object(), object()

        fake_sdk = SimpleNamespace(ClientSession=_AsyncFakeSession)
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "MCP_CONNECT_TIMEOUT": "1", "MCP_ENABLED": ""},
        ):
            with (
                mock.patch.object(
                    self.bridge._ServerConnection,
                    "_open_transport",
                    fake_open_transport,
                ),
                mock.patch.object(self.bridge, "_mcp_sdk", lambda: fake_sdk),
            ):
                started = time.perf_counter()
                summary = self.bridge._init_mcp(path)
                elapsed = time.perf_counter() - started

        statuses = {item["name"]: item["status"] for item in summary["servers"]}
        self.assertEqual(statuses, {"stuck": "degraded", "good": "online"})
        self.assertLess(elapsed, 3.0, f"并行初始化耗时异常：{elapsed:.2f}s")
        good_tool = self.bridge.tool_full_name("good", "echo")
        self.assertIn(good_tool, self.registry.TOOL_REGISTRY)
        self.assertNotIn(self.bridge.tool_full_name("stuck", "echo"), self.registry.TOOL_REGISTRY)

    # ------------------------------------------------------------------
    # ③ reload：degraded → online，工具重新注册且不重复
    # ------------------------------------------------------------------
    def _reload_setup(self):
        connection = self.bridge._ServerConnection("srv", {"name": "srv"}, 1.0)
        connection.status = "degraded"
        connection.error = "连接超时"
        connection.retries = 2
        connection.last_error_at = "2026-12-12T10:00:00"
        connection.tools = [SimpleNamespace(name="echo")]

        self.registry.register_tool(
            self.registry.ToolSpec(
                name=self.bridge.tool_full_name("srv", "echo"),
                description="旧工具",
                parameters={"type": "object", "properties": {}},
                handler=lambda params: {"ok": True, "data": {}, "message": ""},
                mutating=True,
                confirm_required=True,
                capabilities=frozenset({"execute", "send_external", "read_external"}),
            ),
            overwrite=True,
        )

        session = _SyncFakeSession()

        def fake_connect(connection) -> bool:
            connection.mark_online()
            connection.request = lambda factory, timeout=None: factory(session)
            return True

        return connection, fake_connect

    def test_reload_degrades_to_online_and_does_not_duplicate_tools(self) -> None:
        connection, fake_connect = self._reload_setup()
        tool_name = self.bridge.tool_full_name("srv", "echo")
        with (
            mock.patch.object(self.bridge, "_CONNECTIONS", {"srv": connection}),
            mock.patch.object(self.bridge, "_connect", fake_connect),
        ):
            first = self.bridge.reload_mcp("srv")
            second = self.bridge.reload_mcp("srv")

        self.assertEqual(first[0]["before"], "degraded")
        self.assertEqual(first[0]["after"], "online")
        self.assertEqual(first[0]["tool_count"], 1)
        self.assertEqual(second[0]["before"], "online")
        self.assertEqual(second[0]["after"], "online")
        self.assertEqual(
            sum(1 for name in self.registry.TOOL_REGISTRY if name == tool_name),
            1,
            "重复 reload 不应产生重复工具",
        )
        self.assertEqual(connection.retries, 2, "retries 应跨 reload 保留")
        self.assertEqual(connection.last_error_at, "2026-12-12T10:00:00")

    def test_reload_command_reports_before_after(self) -> None:
        commands = _module("cli.commands")
        connection, fake_connect = self._reload_setup()
        with (
            mock.patch.object(self.bridge, "_CONNECTIONS", {"srv": connection}),
            mock.patch.object(self.bridge, "_connect", fake_connect),
        ):
            outcome = commands.cmd_mcp(commands.CommandContext(), "reload srv")

        self.assertIn("srv: degraded → online", outcome.output)
        self.assertIn("（1 工具）", outcome.output)

    # ------------------------------------------------------------------
    # ④ 并行连接：3 个各卡 0.3s，总耗时 < 0.6s
    # ------------------------------------------------------------------
    def test_parallel_connect_total_time(self) -> None:
        path = self.write_config(
            [
                {"name": "s1", "command": "unused"},
                {"name": "s2", "command": "unused"},
                {"name": "s3", "command": "unused"},
            ]
        )

        def fake_connect(connection) -> bool:
            time.sleep(0.3)
            connection.mark_failed("卡死（模拟）")
            return False

        with mock.patch.object(self.bridge, "_mcp_sdk", lambda: SimpleNamespace()), \
             mock.patch.object(self.bridge, "_connect", fake_connect):
            started = time.perf_counter()
            summary = self.bridge._init_mcp(path)
            elapsed = time.perf_counter() - started

        self.assertEqual(len(summary["servers"]), 3)
        self.assertTrue(all(item["status"] == "degraded" for item in summary["servers"]))
        print(f"[P2-7] 并行连接 3×0.3s 总耗时 {elapsed:.3f}s")
        self.assertLess(elapsed, 0.6, f"并行连接未生效：{elapsed:.2f}s")

    # ------------------------------------------------------------------
    # ⑤ /mcp 面板显示 degraded 与 retries
    # ------------------------------------------------------------------
    def test_panel_shows_degraded_and_retries(self) -> None:
        commands = _module("cli.commands")
        status = {
            "enabled": True,
            "servers": [
                {
                    "name": "tiksave",
                    "status": "degraded",
                    "error": "连接超时（20 秒）",
                    "last_error_at": "2026-12-12T10:00:00",
                    "retries": 3,
                    "tools": [],
                    "prompts": [],
                    "prompt_count": 0,
                }
            ],
            "tool_count": 0,
            "prompt_count": 0,
            "errors": ["tiksave: 连接超时（20 秒）"],
        }
        with mock.patch.object(self.bridge, "get_mcp_status", return_value=status):
            outcome = commands.cmd_mcp(commands.CommandContext(), "")

        self.assertIn("degraded", outcome.output)
        self.assertIn("retries=3", outcome.output)
        self.assertIn("2026-12-12T10:00:00", outcome.output)
        self.assertIn("连接超时", outcome.output)


if __name__ == "__main__":
    unittest.main()