"""W1-B：MCP prompts 与 ``/mcp`` 面板的验收测试。

依据 ``MASTER-PLAN-2026-12-01.md`` 4.3（``list_prompts`` / ``get_prompt``）与
6.3（MCP prompts → ``/mcp__<server>__<prompt>`` 命令）：

- :func:`agent.mcp_bridge.list_prompts` 聚合各 **在线** server 的 prompt，
  字段为 ``{server, name, title, description, arguments}``，离线 server 跳过；
- :func:`agent.mcp_bridge.get_prompt` 把 ``get_prompt`` 的 messages 拼成纯文本，
  失败返回可读错误（以 ``PROMPT_ERROR_PREFIX`` 开头）；
- ``get_mcp_status`` 补上 prompts 计数；
- ``/mcp`` 列出 server 状态、工具数与 prompts 数，``/mcp tools``、``/mcp prompts``
  细分；没有 ``mcp.json`` 时提示如何配置；
- ``/mcp__<server>__<prompt>`` 把 prompt 结果作为本轮用户输入送内核，
  补全表通过 ``register_commands`` 注入；命令名大小写与非法参数给可读提示。

隔离要求：不启动真实 MCP 子进程、不联网。桥接层用 ``FakeSession`` 替换连接上
的 ``request``；CLI 层 monkeypatch ``agent.mcp_bridge`` 的公开函数与
``cli.commands._run_kernel_turn``（不触发真实内核与模型调用）。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """模块缺失时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class _FakeSession:
    """替身 SDK 会话：list_prompts / get_prompt 返回内存结果。"""

    def __init__(self, prompts: list[Any], messages: list[Any]) -> None:
        self.prompts = prompts
        self.messages = messages
        self.calls: list[tuple[str, dict]] = []

    def list_prompts(self) -> object:
        """返回预置的 prompt 清单。"""
        return SimpleNamespace(prompts=self.prompts)

    def get_prompt(self, name: str, arguments: dict) -> object:
        """记录调用参数并返回预置的 messages。"""
        self.calls.append((name, arguments))
        return SimpleNamespace(description="ok", messages=self.messages)


def _fake_prompt(
    name: str = "greet",
    title: str = "",
    description: str = "打招呼",
    arguments: list[Any] | None = None,
) -> SimpleNamespace:
    """构造一份 MCP ``list_prompts`` 条目。"""
    return SimpleNamespace(
        name=name,
        title=title,
        description=description,
        arguments=list(arguments or []),
    )


def _fake_message(role: str, text: str) -> SimpleNamespace:
    """构造一条 MCP prompt 消息。"""
    return SimpleNamespace(role=role, content=SimpleNamespace(type="text", text=text))


class McpPromptBridgeTests(unittest.TestCase):
    """桥接层：list_prompts / get_prompt / 状态计数。"""

    def setUp(self) -> None:
        self.bridge = require_module(self, "agent.mcp_bridge")

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-mcp-prompts-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
                "MCP_ENABLED": "",
                "MCP_CONNECT_TIMEOUT": "2",
                "MCP_CALL_TIMEOUT": "2",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        self.addCleanup(self._reset_state)
        self._reset_state()

    def _reset_state(self) -> None:
        """清空连接表与初始化标记。"""
        try:
            self.bridge.shutdown_mcp()
        except Exception:  # noqa: BLE001 - 清理失败不掩盖真实断言
            pass
        self.bridge._CONNECTIONS.clear()
        setattr(self.bridge, "_INITIALIZED", False)

    def _add_connection(
        self,
        name: str,
        *,
        status: str = "online",
        session: Any = None,
        error: str = "",
    ):
        """往连接表里塞一个可控状态的连接。"""
        connection = self.bridge._ServerConnection(name, {"name": name}, 2.0)
        connection.status = status
        connection.error = error
        if session is not None:
            connection.request = lambda factory, timeout=None: factory(session)
        self.bridge._CONNECTIONS[name] = connection
        return connection

    # -- list_prompts --------------------------------------------------
    def test_list_prompts_aggregates_online_and_skips_offline(self) -> None:
        """在线 server 的 prompt 进清单，离线 server 直接跳过。"""
        online = _FakeSession(
            [_fake_prompt("greet"), _fake_prompt("review", description="代码评审")],
            [],
        )
        offline = _FakeSession([_fake_prompt("hidden")], [])
        self._add_connection("fs", session=online)
        self._add_connection("dead", status="offline", session=offline, error="连接失败")

        prompts = self.bridge.list_prompts()

        self.assertEqual([item["server"] for item in prompts], ["fs", "fs"])
        self.assertEqual([item["name"] for item in prompts], ["greet", "review"])
        self.assertNotIn("dead", [item["server"] for item in prompts])

    def test_prompt_entries_are_normalized(self) -> None:
        """prompt 条目字段统一为 server/name/title/description/arguments。"""
        session = _FakeSession(
            [
                _fake_prompt(
                    "greet",
                    title="Greeting",
                    description="打招呼",
                    arguments=[
                        SimpleNamespace(
                            name="who", description="对象", required=True
                        ),
                        SimpleNamespace(name="lang", description="语言", required=False),
                    ],
                )
            ],
            [],
        )
        self._add_connection("fs", session=session)

        item = self.bridge.list_prompts()[0]

        self.assertEqual(
            set(item), {"server", "name", "title", "description", "arguments"}
        )
        self.assertEqual(item["server"], "fs")
        self.assertEqual(item["title"], "Greeting")
        self.assertEqual(item["description"], "打招呼")
        self.assertEqual(
            item["arguments"],
            [
                {"name": "who", "description": "对象", "required": True},
                {"name": "lang", "description": "语言", "required": False},
            ],
        )

    def test_server_without_prompt_support_is_not_marked_offline(self) -> None:
        """server 不支持 prompts 时按空清单处理，不影响其在线状态。"""
        class _NoPromptSession:
            def list_tools(self) -> object:
                return SimpleNamespace(tools=[])

            def list_prompts(self) -> object:
                raise RuntimeError("Method not found")

        connection = self._add_connection("old", session=_NoPromptSession())

        prompts = self.bridge.list_prompts()

        self.assertEqual(prompts, [])
        self.assertEqual(connection.status, "online")

    # -- get_prompt ----------------------------------------------------
    def test_get_prompt_concatenates_messages(self) -> None:
        """messages 拼成纯文本；非 user 角色加 ``[role]`` 前缀。"""
        session = _FakeSession(
            [_fake_prompt("greet")],
            [
                _fake_message("user", "请生成一段问候"),
                _fake_message("assistant", "你好呀"),
            ],
        )
        self._add_connection("fs", session=session)

        text = self.bridge.get_prompt("fs", "greet", {"who": "张三"})

        self.assertEqual(text, "请生成一段问候\n\n[assistant]\n你好呀")
        self.assertEqual(session.calls, [("greet", {"who": "张三"})])

    def test_get_prompt_unknown_server_returns_readable_error(self) -> None:
        """server 不存在 → 返回可读错误，不抛异常。"""
        text = self.bridge.get_prompt("nope", "greet", {})

        self.assertTrue(text.startswith(self.bridge.PROMPT_ERROR_PREFIX))
        self.assertIn("nope", text)

    def test_get_prompt_offline_server_returns_readable_error(self) -> None:
        """server 离线 → 返回可读错误（含离线原因）。"""
        self._add_connection("dead", status="offline", error="连接超时")

        text = self.bridge.get_prompt("dead", "greet", {})

        self.assertTrue(text.startswith(self.bridge.PROMPT_ERROR_PREFIX))
        self.assertIn("dead", text)
        self.assertIn("连接超时", text)

    def test_get_prompt_failure_returns_readable_error(self) -> None:
        """远端抛错 → 返回可读错误（含异常文本）。"""
        class _BoomSession:
            def list_prompts(self) -> object:
                return SimpleNamespace(prompts=[])

            def get_prompt(self, name: str, arguments: dict) -> object:
                raise RuntimeError("远端炸了")

        self._add_connection("fs", session=_BoomSession())

        text = self.bridge.get_prompt("fs", "greet", {})

        self.assertTrue(text.startswith(self.bridge.PROMPT_ERROR_PREFIX))
        self.assertIn("远端炸了", text)

    def test_get_prompt_empty_content_returns_readable_error(self) -> None:
        """远端返回空 messages → 返回可读错误，不静默送空文本给模型。"""
        self._add_connection("fs", session=_FakeSession([_fake_prompt()], []))

        text = self.bridge.get_prompt("fs", "greet", {})

        self.assertTrue(text.startswith(self.bridge.PROMPT_ERROR_PREFIX))
        self.assertIn("空内容", text)

    # -- 状态与命令名 --------------------------------------------------
    def test_status_includes_prompt_counts(self) -> None:
        """``get_mcp_status`` 补上 prompts 清单与计数。"""
        session = _FakeSession(
            [_fake_prompt("greet"), _fake_prompt("review")],
            [],
        )
        connection = self._add_connection("fs", session=session)
        self.bridge._load_server_prompts(connection)

        status = self.bridge.get_mcp_status()

        self.assertEqual(status["prompt_count"], 2)
        self.assertEqual(status["servers"][0]["prompts"], ["greet", "review"])
        self.assertEqual(status["servers"][0]["prompt_count"], 2)

    def test_prompt_command_name_and_entries(self) -> None:
        """命令名为 ``mcp__<server>__<prompt>``；候选项可直接注入补全表。"""
        session = _FakeSession([_fake_prompt("greet", description="打招呼")], [])
        self._add_connection("fs", session=session)

        self.assertEqual(
            self.bridge.prompt_command_name("fs", "greet"), "mcp__fs__greet"
        )
        entries = self.bridge.prompt_command_entries()
        self.assertEqual(entries, [("mcp__fs__greet", "打招呼", "mcp")])


class McpPanelCommandTests(unittest.TestCase):
    """CLI：``/mcp`` 面板与细分子命令。"""

    def setUp(self) -> None:
        self.commands = require_module(self, "cli.commands")
        self.bridge = require_module(self, "agent.mcp_bridge")

        # 补全表是进程级全局：每个用例前后重建，避免污染其它测试。
        completion = require_module(self, "cli.completion")
        completion.reset_default_registry()
        self.addCleanup(completion.reset_default_registry)

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-mcp-panel-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
                "MCP_ENABLED": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        self.ctx = self.commands.CommandContext()

    def _status(self, servers: list[dict]) -> dict:
        """构造一份 ``get_mcp_status`` 返回值。"""
        return {
            "enabled": bool(servers),
            "servers": servers,
            "tool_count": sum(len(item.get("tools") or []) for item in servers),
            "prompt_count": sum(int(item.get("prompt_count") or 0) for item in servers),
            "errors": [
                f"{item['name']}: {item.get('error') or '未连接'}"
                for item in servers
                if item.get("status") != "online"
            ],
        }

    def test_panel_without_config_explains_how_to_configure(self) -> None:
        """没有 mcp.json 时给出配置方法与路径。"""
        with patch.object(self.bridge, "get_mcp_status", new=lambda: self._status([])):
            outcome = self.commands.cmd_mcp(self.ctx)

        self.assertIn("未找到 MCP 配置文件", outcome.output)
        self.assertIn(str(self.data_dir / "mcp.json"), outcome.output)
        self.assertIn("servers", outcome.output)

    def test_panel_lists_servers_tools_and_prompts(self) -> None:
        """概览列出 server 状态、工具数与 prompts 数。"""
        servers = [
            {
                "name": "fs",
                "status": "online",
                "error": "",
                "tools": ["read_file", "write_file"],
                "prompts": ["greet"],
                "prompt_count": 1,
            },
            {
                "name": "remote",
                "status": "offline",
                "error": "连接超时",
                "tools": [],
                "prompts": [],
                "prompt_count": 0,
            },
        ]
        with patch.object(self.bridge, "get_mcp_status", new=lambda: self._status(servers)):
            outcome = self.commands.cmd_mcp(self.ctx)

        self.assertIn("fs", outcome.output)
        self.assertIn("online", outcome.output)
        self.assertIn("remote", outcome.output)
        self.assertIn("offline", outcome.output)
        self.assertIn("连接超时", outcome.output)
        self.assertIn("工具 2 个", outcome.output)
        self.assertIn("prompts 1 个", outcome.output)

    def test_tools_and_prompts_subcommands(self) -> None:
        """``/mcp tools`` 与 ``/mcp prompts`` 分别给出工具与 prompt 清单。"""
        servers = [
            {
                "name": "fs",
                "status": "online",
                "error": "",
                "tools": ["read_file"],
                "prompts": ["greet"],
                "prompt_count": 1,
            }
        ]
        prompt_entry = {
            "server": "fs",
            "name": "greet",
            "title": "",
            "description": "打招呼",
            "arguments": [{"name": "who", "description": "", "required": True}],
        }
        with patch.object(self.bridge, "get_mcp_status", new=lambda: self._status(servers)), \
                patch.object(self.bridge, "list_prompts", new=lambda: [prompt_entry]):
            tools = self.commands.cmd_mcp(self.ctx, "tools")
            prompts = self.commands.cmd_mcp(self.ctx, "prompts")

        self.assertIn("read_file", tools.output)
        self.assertIn("mcp__fs__greet", prompts.output)
        self.assertIn("who*", prompts.output)

    def test_invalid_subcommand_shows_usage(self) -> None:
        """非法子命令 → 给出用法提示。"""
        outcome = self.commands.cmd_mcp(self.ctx, "wat")

        self.assertIn("用法", outcome.output)
        self.assertIn("/mcp prompts", outcome.output)

    def test_mcp_command_is_reachable_through_dispatch(self) -> None:
        """``/mcp`` 走标准命令入口（``dispatch_command``）也能命中。"""
        with patch.object(self.bridge, "get_mcp_status", new=lambda: self._status([])):
            output = self.commands.dispatch_command("/mcp", self.ctx)

        self.assertIn("未找到 MCP 配置文件", output)


class McpPromptCommandTests(unittest.TestCase):
    """CLI：``/mcp__<server>__<prompt>`` 动态命令。"""

    def setUp(self) -> None:
        self.commands = require_module(self, "cli.commands")
        self.bridge = require_module(self, "agent.mcp_bridge")

        # 补全表是进程级全局：每个用例前后重建，避免污染其它测试。
        completion = require_module(self, "cli.completion")
        completion.reset_default_registry()
        self.addCleanup(completion.reset_default_registry)

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-mcp-cmd-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
                "MCP_ENABLED": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        self.ctx = self.commands.CommandContext()
        self.sent: list[str] = []

    def _fake_turn(self, ctx: Any, text: str) -> tuple[str, bool]:
        """替身内核：记录本轮用户输入并回一句固定回复。"""
        self.sent.append(text)
        return "（内核回复）", True

    def _prompts(self) -> list[dict]:
        """一份 prompt 清单。"""
        return [
            {
                "server": "fs",
                "name": "greet",
                "title": "",
                "description": "打招呼",
                "arguments": [
                    {"name": "who", "description": "对象", "required": True}
                ],
            }
        ]

    def _status(self) -> dict:
        """构造一份只含 ``fs`` 的状态。"""
        return {
            "enabled": True,
            "servers": [{"name": "fs", "status": "online", "error": "", "tools": []}],
            "tool_count": 0,
            "prompt_count": 1,
            "errors": [],
        }

    def test_prompt_command_sends_text_to_kernel(self) -> None:
        """执行 prompt 命令：取回正文并作为本轮用户输入送内核。"""
        captured: dict[str, Any] = {}

        def fake_get_prompt(server: str, name: str, arguments: dict | None = None) -> str:
            """记录调用参数并返回固定正文。"""
            captured["server"] = server
            captured["name"] = name
            captured["arguments"] = dict(arguments or {})
            return "你好，张三"

        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.bridge, "get_prompt", new=fake_get_prompt), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch(
                "mcp__fs__greet", "who=张三", self.ctx
            )

        self.assertEqual(captured["server"], "fs")
        self.assertEqual(captured["name"], "greet")
        self.assertEqual(captured["arguments"], {"who": "张三"})
        self.assertEqual(self.sent, ["你好，张三"])
        self.assertIn("内核回复", outcome.output)

    def test_single_argument_accepts_plain_text(self) -> None:
        """prompt 只声明一个参数时，整段参数文本作为该参数的值。"""
        captured: dict[str, Any] = {}

        def fake_get_prompt(server: str, name: str, arguments: dict | None = None) -> str:
            """记录调用参数。"""
            captured["arguments"] = dict(arguments or {})
            return "正文"

        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.bridge, "get_prompt", new=fake_get_prompt), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            self.commands.dispatch("mcp__fs__greet", "李四", self.ctx)

        self.assertEqual(captured["arguments"], {"who": "李四"})

    def test_missing_required_argument_shows_readable_hint(self) -> None:
        """缺少必填参数 → 可读提示，不送内核。"""
        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__fs__greet", "", self.ctx)

        self.assertIn("缺少必填参数", outcome.output)
        self.assertIn("who", outcome.output)
        self.assertEqual(self.sent, [])

    def test_unknown_server_shows_readable_hint(self) -> None:
        """server 不存在 → 可读提示。"""
        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.bridge, "get_mcp_status", new=self._status), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__nope__greet", "", self.ctx)

        self.assertIn("未找到 MCP prompt 命令", outcome.output)
        self.assertIn("/mcp prompts", outcome.output)
        self.assertEqual(self.sent, [])

    def test_unknown_prompt_on_known_server_shows_readable_hint(self) -> None:
        """server 存在但 prompt 不存在 → 列出该 server 可用的 prompt。"""
        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.bridge, "get_mcp_status", new=self._status), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__fs__missing", "", self.ctx)

        self.assertIn("没有名为", outcome.output)
        self.assertIn("mcp__fs__greet", outcome.output)
        self.assertEqual(self.sent, [])

    def test_command_name_is_case_insensitive_with_hint(self) -> None:
        """命令名大小写不敏感执行，并提示规范写法。"""
        prompts = [
            {
                "server": "Filesystem",
                "name": "Greet",
                "title": "",
                "description": "打招呼",
                "arguments": [],
            }
        ]

        def fake_get_prompt(server: str, name: str, arguments: dict | None = None) -> str:
            """返回固定正文。"""
            return "正文"

        with patch.object(self.bridge, "list_prompts", new=lambda: prompts), \
                patch.object(self.bridge, "get_prompt", new=fake_get_prompt), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__filesystem__greet", "", self.ctx)

        self.assertEqual(self.sent, ["正文"])
        self.assertIn("规范写法为 /mcp__Filesystem__Greet", outcome.output)

    def test_offline_server_returns_readable_error(self) -> None:
        """server 离线 → 命令给出可读错误，不送内核。"""
        error_text = f"{self.bridge.PROMPT_ERROR_PREFIX}：server「fs」当前离线（连接超时）。"

        with patch.object(self.bridge, "list_prompts", new=self._prompts), \
                patch.object(self.bridge, "get_prompt", new=lambda *a, **k: error_text), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__fs__greet", "who=x", self.ctx)

        self.assertIn("当前离线", outcome.output)
        self.assertEqual(self.sent, [])

    def test_command_for_offline_server_reports_offline_state(self) -> None:
        """server 已知但离线 → 命令提示离线原因（而不是“没有这个 prompt”）。"""
        offline_status = {
            "enabled": True,
            "servers": [
                {
                    "name": "remote",
                    "status": "offline",
                    "error": "连接超时",
                    "tools": [],
                }
            ],
            "tool_count": 0,
            "prompt_count": 0,
            "errors": ["remote: 连接超时"],
        }
        with patch.object(self.bridge, "list_prompts", new=list), \
                patch.object(self.bridge, "get_mcp_status", new=lambda: offline_status), \
                patch.object(self.commands, "_run_kernel_turn", new=self._fake_turn):
            outcome = self.commands.dispatch("mcp__remote__greet", "", self.ctx)

        self.assertIn("当前离线", outcome.output)
        self.assertIn("连接超时", outcome.output)
        self.assertEqual(self.sent, [])

    def test_completion_table_receives_mcp_prompt_commands(self) -> None:
        """MCP prompt 命令经 ``register_commands`` 注入补全表。"""
        completion = require_module(self, "cli.completion")
        completion.reset_default_registry()
        self.addCleanup(completion.reset_default_registry)

        with patch.object(self.bridge, "list_prompts", new=self._prompts):
            added = self.commands.sync_mcp_completion_entries()

        self.assertEqual(added, ["mcp__fs__greet"])
        registry = completion.default_registry()
        entry = registry.find("mcp__fs__greet")
        self.assertIsNotNone(entry, "MCP prompt 命令未进入补全表")
        self.assertEqual(entry.description, "打招呼")  # type: ignore[union-attr]
        self.assertEqual(entry.source, "mcp")  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
