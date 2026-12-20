"""MCP 客户端桥接验收：配置解析、离线降级、运行时注册与幂等初始化。

依据 ``MASTER-PLAN-2026-12-01.md`` P0 #8 与 ``agent/mcp_bridge.py`` 的契约：
- ``mcp.json`` 缺失 / 坏 JSON / 缺 ``name`` / 既无 command 又无 url → 不启用且不崩；
- 单个 server 连接失败只标 ``offline`` 并记录可读错误，其它 server 与主会话不受影响；
- MCP 工具命名空间化为 ``mcp__<server>__<tool>``，运行时登记进同一个工具注册表；
- ``init_mcp`` / ``ensure_mcp_registered`` 幂等：只真正初始化一次。

隔离要求：不启动真实 MCP 子进程、不联网。离线路径直接指向不存在的可执行文件
（进程创建立即失败），在线路径用 ``FakeSession`` 替换连接上的 ``request``，
把 SDK 调用换成内存返回值；``DATA_DIR`` 与 ``APPDATA`` 一律临时目录。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class McpCase(unittest.TestCase):
    """临时数据目录 + 每个用例前后重置 MCP 进程内状态。"""

    def setUp(self) -> None:
        self.bridge = require_module(self, "agent.mcp_bridge")
        self.config = require_module(self, "agent.config")
        self.registry = require_module(self, "tools.registry")

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-mcp-"))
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

        # 注册表是全局的：先记下基线，用例结束后清掉本用例新增的工具。
        self._baseline_tools = set(self.registry.TOOL_REGISTRY)
        self.addCleanup(self._restore_registry)

        self.addCleanup(self._reset_state)
        self._reset_state()

    def _reset_state(self) -> None:
        """清空连接表与初始化标记，并停掉事件循环线程。"""
        try:
            self.bridge.shutdown_mcp()
        except Exception:  # noqa: BLE001 - 清理失败不掩盖真实断言
            pass
        self.bridge._CONNECTIONS.clear()
        setattr(self.bridge, "_INITIALIZED", False)

    def _restore_registry(self) -> None:
        for name in set(self.registry.TOOL_REGISTRY) - self._baseline_tools:
            self.registry.TOOL_REGISTRY.pop(name, None)

    def write_config(self, servers: object, name: str = "mcp.json") -> Path:
        """在临时数据目录写一份 mcp.json，返回路径。"""
        path = self.data_dir / name
        path.write_text(json.dumps({"servers": servers}, ensure_ascii=False), encoding="utf-8")
        return path


class McpConfigTests(McpCase):
    """``mcp.json`` 解析：缺文件 / 坏 JSON / 缺字段都不启用且不崩。"""

    def test_missing_file_is_disabled(self) -> None:
        """P0 #8：配置文件不存在 = 不启用 MCP，默认行为不受影响。"""
        path = self.data_dir / "no-such-mcp.json"

        payload = self.bridge.load_mcp_config(path)

        self.assertEqual(payload, {"servers": []})
        self.assertFalse(self.config.mcp_enabled(self.data_dir), "文件缺失时仍判定为启用")

    def test_broken_json_is_disabled_without_raising(self) -> None:
        """P0 #8：坏 JSON 只记日志，返回空列表。"""
        path = self.data_dir / "mcp.json"
        path.write_text("{not json", encoding="utf-8")

        with self.assertLogs("agent.mcp_bridge", level="WARNING"):
            payload = self.bridge.load_mcp_config(path)

        self.assertEqual(payload, {"servers": []})

    def test_non_object_and_missing_servers_are_disabled(self) -> None:
        """P0 #8：顶层不是对象、或没有 servers 数组时按空列表处理。"""
        path = self.data_dir / "mcp.json"

        path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertLogs("agent.mcp_bridge", level="WARNING"):
            self.assertEqual(self.bridge.load_mcp_config(path), {"servers": []})

        path.write_text(json.dumps({"servers": "oops"}), encoding="utf-8")
        with self.assertLogs("agent.mcp_bridge", level="WARNING"):
            self.assertEqual(self.bridge.load_mcp_config(path), {"servers": []})

    def test_invalid_entries_are_skipped(self) -> None:
        """P0 #8：非对象、缺 name、既无 command 又无 url 的条目被跳过。"""
        path = self.write_config(
            [
                "not-a-dict",
                {"command": "npx"},  # 缺 name
                {"name": "no-transport"},
                {"name": ""},
                {"name": "ok-stdio", "command": "npx", "args": ["-y", "server"]},
            ]
        )

        with self.assertLogs("agent.mcp_bridge", level="WARNING"):
            payload = self.bridge.load_mcp_config(path)

        self.assertEqual([item["name"] for item in payload["servers"]], ["ok-stdio"])

    def test_stdio_and_http_servers_are_kept(self) -> None:
        """P0 #8：stdio 型与 Streamable HTTP 型 server 都保留原始字段。"""
        stdio = {"name": "filesystem", "command": "npx", "args": ["-y", "fs"], "env": {"A": "1"}}
        http = {"name": "remote", "url": "https://example.com/mcp", "headers": {"X": "y"}}
        path = self.write_config([stdio, http])

        payload = self.bridge.load_mcp_config(path)

        self.assertEqual(payload["servers"], [stdio, http])
        self.assertTrue(self.config.mcp_enabled(self.data_dir))

    def test_mcp_enabled_switch_overrides_file(self) -> None:
        """P0 #8：``MCP_ENABLED=0`` 显式关闭时不启用，即使配置文件存在。"""
        self.write_config([{"name": "s1", "command": "npx"}])

        with patch.dict(os.environ, {"MCP_ENABLED": "0"}):
            self.assertFalse(self.config.mcp_enabled(self.data_dir))
        with patch.dict(os.environ, {"MCP_ENABLED": "1"}):
            self.assertTrue(self.config.mcp_enabled(self.data_dir))


class _FakeSession:
    """替身 SDK 会话：list_tools / call_tool 返回内存结果。"""

    def __init__(self, listing: object, call_result: object) -> None:
        self.listing = listing
        self.call_result = call_result
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self) -> object:
        """返回预置的工具清单。"""
        return self.listing

    def call_tool(self, name: str, arguments: dict) -> object:
        """记录调用参数并返回预置结果。"""
        self.calls.append((name, arguments))
        return self.call_result


def _fake_listing(name: str = "echo", description: str = "回显工具") -> object:
    """构造一份 MCP ``list_tools`` 响应。"""
    return SimpleNamespace(
        tools=[
            SimpleNamespace(
                name=name,
                description=description,
                inputSchema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            )
        ]
    )


def _fake_call_result(text: str = "回显内容", *, is_error: bool = False) -> object:
    """构造一份 MCP ``call_tool`` 响应。"""
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        structuredContent={"echoed": text},
        isError=is_error,
    )


class McpOfflineTests(McpCase):
    """离线降级：不存在的 command 标 offline，其它 server 正常注册。"""

    def test_missing_command_marks_server_offline(self) -> None:
        """P0 #8：连接不存在的可执行文件 → offline + 可读错误，不抛异常、不阻塞。"""
        connection = self.bridge._ServerConnection(
            "broken",
            {"name": "broken", "command": "definitely-not-a-real-mcp-command"},
            2.0,
        )

        connected = self.bridge._connect(connection)

        self.assertIs(connected, False)
        self.assertEqual(connection.status, "offline")
        self.assertIn("FileNotFoundError", connection.error, f"错误不可读：{connection.error!r}")

    def test_init_registers_online_server_and_skips_offline(self) -> None:
        """P0 #8：离线 server 不影响其它 server 的工具注册，主会话不中断。"""
        path = self.write_config(
            [
                {"name": "broken", "command": "definitely-not-a-real-mcp-command"},
                {"name": "good", "command": "npx", "args": ["-y", "server"]},
            ]
        )
        fake_session = _FakeSession(_fake_listing(), _fake_call_result())

        def fake_connect(connection) -> bool:
            """模拟：broken 离线，good 在线并提供一份工具清单。"""
            if connection.name == "broken":
                connection.status = "offline"
                connection.error = "未找到命令（模拟）"
                return False
            connection.status = "online"
            connection.request = lambda factory, timeout=None: factory(fake_session)
            return True

        with patch.object(self.bridge, "_connect", new=fake_connect):
            summary = self.bridge.init_mcp(path)

        self.assertTrue(summary["enabled"])
        statuses = {item["name"]: item["status"] for item in summary["servers"]}
        self.assertEqual(statuses, {"broken": "offline", "good": "online"})
        self.assertEqual(summary["tool_count"], 1)
        self.assertTrue(any("broken" in error for error in summary["errors"]))

        full_name = self.bridge.tool_full_name("good", "echo")
        self.assertIn(full_name, self.registry.TOOL_REGISTRY, "在线 server 的工具未注册")
        self.assertNotIn(
            self.bridge.tool_full_name("broken", "echo"),
            self.registry.TOOL_REGISTRY,
            "离线 server 不应注册工具",
        )
        schemas = {
            schema["function"]["name"]: schema["function"]
            for schema in self.registry.get_tool_schemas()
        }
        self.assertIn(full_name, schemas, "MCP 工具未出现在模型可见 schema 中")
        self.assertEqual(schemas[full_name]["description"], "回显工具")
        self.assertEqual(schemas[full_name]["parameters"]["required"], ["text"])

        handler = self.registry.get_handler(full_name)
        self.assertTrue(callable(handler))
        result = handler({"text": "你好"})
        # S2：MCP 远端结果统一标记不可信并包裹正文。
        # A8：结果顶层带不被包裹的来源字段，供 taint_sources / 审批卡片直接读取。
        self.assertEqual(
            set(result),
            {"ok", "data", "message", "untrusted_content", "untrusted_source"},
        )
        self.assertIs(result["ok"], True)
        self.assertIs(result["untrusted_content"], True)
        self.assertEqual(result["untrusted_source"], "mcp:good")
        self.assertEqual(
            result["data"]["content"],
            [{"type": "text", "text": '<untrusted source="mcp:good">回显内容</untrusted>'}],
        )
        self.assertEqual(
            result["data"]["structured"],
            {"echoed": '<untrusted source="mcp:good">回显内容</untrusted>'},
        )
        self.assertEqual(fake_session.calls, [("echo", {"text": "你好"})])

    def test_error_result_is_normalized_to_failure(self) -> None:
        """P0 #8：MCP ``isError`` 结果转 ``ok=False`` 的可读消息。"""
        path = self.write_config([{"name": "good", "command": "npx"}])
        fake_session = _FakeSession(
            _fake_listing(), _fake_call_result("远端报错", is_error=True)
        )

        def fake_connect(connection) -> bool:
            connection.status = "online"
            connection.request = lambda factory, timeout=None: factory(fake_session)
            return True

        with patch.object(self.bridge, "_connect", new=fake_connect):
            self.bridge.init_mcp(path)

        result = self.registry.get_handler(self.bridge.tool_full_name("good", "echo"))({})

        self.assertIs(result["ok"], False)
        self.assertIn("远端报错", result["message"])
        # MCP 工具一律按 mutating 注册：远端 isError 可能已执行一半，不能重试。
        self.assertEqual(result["data"]["error_code"], "mcp_error")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "unknown")

    def test_missing_config_does_not_register_anything(self) -> None:
        """P0 #8：没有配置文件时初始化是空操作，注册表不变。"""
        baseline = set(self.registry.TOOL_REGISTRY)

        summary = self.bridge.init_mcp(self.data_dir / "absent-mcp.json")

        self.assertEqual(summary["tool_count"], 0)
        self.assertEqual(set(self.registry.TOOL_REGISTRY), baseline)
        self.assertIs(self.bridge.ensure_mcp_registered(), False)


class McpRuntimeRegistrationTests(McpCase):
    """``register_tool`` / ``unregister_tool``：运行时插拔。"""

    def _spec(self, name: str = "mcp__test__ping") -> Any:
        return self.registry.ToolSpec(
            name=name,
            description="测试用 MCP 工具",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": [],
            },
            handler=lambda params: {"ok": True, "data": dict(params), "message": "完成"},
            capabilities=frozenset({"execute", "send_external", "read_external"}),
        )

    def test_register_appears_in_schemas_and_handler(self) -> None:
        """P0 #8：运行时登记后 schema 与 handler 同时可用。"""
        spec = self._spec()

        self.assertIs(self.registry.register_tool(spec), True)

        names = {schema["function"]["name"] for schema in self.registry.get_tool_schemas()}
        self.assertIn(spec.name, names, "运行时登记的工具未下发给模型")
        handler = self.registry.get_handler(spec.name)
        self.assertTrue(callable(handler))
        self.assertEqual(handler({"text": "hi"})["data"], {"text": "hi"})

    def test_duplicate_name_is_not_replaced_by_default(self) -> None:
        """P0 #8：同名重复注册不覆盖（返回 False），显式 overwrite 才替换。"""
        first = self._spec()
        second = self.registry.ToolSpec(
            name=first.name,
            description="第二个",
            parameters={"type": "object", "properties": {}},
            handler=lambda params: {"ok": True, "data": {}, "message": "第二个"},
            capabilities=frozenset({"execute", "send_external", "read_external"}),
        )

        self.assertIs(self.registry.register_tool(first), True)
        self.assertIs(self.registry.register_tool(second), False)
        self.assertEqual(
            self.registry.get_handler(first.name)({"text": "hi"})["message"], "完成"
        )

        self.assertIs(self.registry.register_tool(second, overwrite=True), True)
        self.assertEqual(
            self.registry.get_handler(first.name)({"text": "hi"})["message"], "第二个"
        )

    def test_invalid_spec_is_rejected(self) -> None:
        """P0 #8：非 ToolSpec / 空工具名直接报错，不污染注册表。"""
        baseline = set(self.registry.TOOL_REGISTRY)

        with self.assertRaises(TypeError):
            self.registry.register_tool({"name": "plain-dict"})
        with self.assertRaises(ValueError):
            self.registry.register_tool(
                self.registry.ToolSpec(
                    name="   ",
                    description="空名",
                    parameters={"type": "object", "properties": {}},
                    handler=lambda params: {},
                    capabilities=frozenset({"execute", "send_external", "read_external"}),
                )
            )

        self.assertEqual(set(self.registry.TOOL_REGISTRY), baseline)

    def test_unregister_removes_schema_and_handler(self) -> None:
        """P0 #8：撤销后 schema 与 handler 都不再可用，重复撤销返回 False。"""
        spec = self._spec()
        self.registry.register_tool(spec)

        self.assertIs(self.registry.unregister_tool(spec.name), True)
        names = {schema["function"]["name"] for schema in self.registry.get_tool_schemas()}
        self.assertNotIn(spec.name, names)
        self.assertIsNone(self.registry.get_handler(spec.name))
        self.assertIs(self.registry.unregister_tool(spec.name), False)
        self.assertIs(self.registry.unregister_tool(""), False)

    def test_tool_full_name_is_namespaced_and_bounded(self) -> None:
        """P0 #8：命名空间为 ``mcp__<server>__<tool>``，非法字符清洗且不超 64。"""
        self.assertEqual(self.bridge.tool_full_name("server", "tool"), "mcp__server__tool")
        self.assertEqual(
            self.bridge.tool_full_name("my server", "weird/tool"), "mcp__my_server__weird_tool"
        )
        long_name = self.bridge.tool_full_name("s" * 40, "t" * 80)
        self.assertLessEqual(len(long_name), self.bridge.MAX_TOOL_NAME_LENGTH)
        self.assertTrue(long_name.startswith("mcp__"))


class McpInitIdempotencyTests(McpCase):
    """``ensure_mcp_registered`` 幂等：两次调用只初始化一次。"""

    def test_ensure_registered_runs_init_only_once(self) -> None:
        """P0 #8：第二次调用直接复用结果，不再执行初始化。"""
        calls: list[int] = []

        def fake_inner(config_path=None) -> dict:
            """替身：真正的初始化只应该跑一次，并留下一个“在线且有工具”的状态。"""
            calls.append(1)
            connection = self.bridge._ServerConnection("fake", {"name": "fake"}, 1.0)
            connection.status = "online"
            connection.tools = [SimpleNamespace(name="echo")]
            self.bridge._CONNECTIONS["fake"] = connection
            return self.bridge.get_mcp_status()

        # 幂等闸门在真实的 init_mcp 里，因此只替换内部的 _init_mcp。
        with patch.object(self.bridge, "_init_mcp", new=fake_inner):
            self.assertIs(self.bridge.ensure_mcp_registered(), True)
            self.assertIs(self.bridge.ensure_mcp_registered(), True)
            self.assertEqual(self.bridge.init_mcp()["tool_count"], 1)

        self.assertEqual(len(calls), 1, "ensure_mcp_registered / init_mcp 未做幂等")

    def test_ensure_registered_returns_false_without_tools(self) -> None:
        """P0 #8：没有注册到工具时返回 False（内核据此跳过）。"""
        with patch.object(
            self.bridge, "init_mcp", new=lambda: {"tool_count": 0, "enabled": False}
        ):
            self.assertIs(self.bridge.ensure_mcp_registered(), False)

    def test_ensure_registered_swallows_errors(self) -> None:
        """P0 #8：初始化异常被吞掉并返回 False，不向内核抛栈。"""
        def boom() -> dict:
            raise RuntimeError("MCP 初始化炸了")

        with patch.object(self.bridge, "init_mcp", new=boom):
            self.assertIs(self.bridge.ensure_mcp_registered(), False)

    def test_shutdown_is_idempotent_and_clears_state(self) -> None:
        """P0 #8：关闭可重复调用，状态清空且不抛异常。"""
        self.bridge.init_mcp(self.data_dir / "absent.json")

        self.bridge.shutdown_mcp()
        self.bridge.shutdown_mcp()

        self.assertEqual(self.bridge.get_mcp_status()["servers"], [])
        self.assertFalse(self.bridge._INITIALIZED)


class McpResultNormalizationTests(McpCase):
    """``normalize_tool_result``：内容块与错误标记的规整。"""

    def test_text_blocks_and_structured_content(self) -> None:
        """P0 #8：文本块保留正文，结构化内容透传。"""
        result = self.bridge.normalize_tool_result(
            _fake_call_result("正文"), "mcp__s__t"
        )

        self.assertIs(result["ok"], True)
        self.assertEqual(result["data"]["content"], [{"type": "text", "text": "正文"}])
        self.assertIn("mcp__s__t", result["message"])

    def test_error_flag_produces_readable_failure(self) -> None:
        """P0 #8：``isError`` 时 ok=False，消息含远端正文。"""
        result = self.bridge.normalize_tool_result(
            _fake_call_result("参数不合法", is_error=True), "mcp__s__t"
        )

        self.assertIs(result["ok"], False)
        self.assertIn("参数不合法", result["message"])

    def test_error_flag_marks_side_effect_unknown_and_not_retryable(self) -> None:
        """远端已处理 ``isError`` 响应，可能已执行：副作用未知，禁止整轮重试。"""
        result = self.bridge.normalize_tool_result(
            _fake_call_result("参数不合法", is_error=True), "mcp__s__t"
        )

        self.assertEqual(result["data"]["error_code"], "mcp_error")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "unknown")
        # 内容块与结构化内容必须原样保留，供模型和 UI 展示远端错误正文。
        self.assertEqual(
            result["data"]["content"], [{"type": "text", "text": "参数不合法"}]
        )
        self.assertEqual(
            result["data"]["structured"], {"echoed": "参数不合法"}
        )

    def test_binary_block_is_truncated(self) -> None:
        """P0 #8：图片/音频块内联长度受限，避免撑爆上下文。"""
        huge = "A" * (self.bridge.MAX_BINARY_INLINE_CHARS + 500)
        block = SimpleNamespace(
            type="image", model_dump=lambda mode="json": {"data": huge, "mimeType": "image/png"}
        )

        result = self.bridge.normalize_tool_result(
            SimpleNamespace(content=[block], isError=False), "mcp__s__t"
        )

        payload = result["data"]["content"][0]
        self.assertEqual(payload["type"], "image")
        self.assertIs(payload["truncated"], True)
        self.assertLessEqual(len(payload["data"]), self.bridge.MAX_BINARY_INLINE_CHARS)


class McpHandlerFailureSideEffectTests(McpCase):
    """远端调用异常时副作用可能已发生：必须标 unknown 阻止重试。"""

    def _call_failing(self, exc: BaseException) -> dict:
        def request(factory, timeout=None):
            del factory, timeout
            raise exc

        connection = SimpleNamespace(name="good", status="online", request=request)
        handler = self.bridge._make_handler(connection, "echo", "mcp__good__echo")
        return handler({})

    def test_timeout_marks_side_effect_unknown(self) -> None:
        result = self._call_failing(TimeoutError("远端等待超时"))

        self.assertIs(result["ok"], False)
        self.assertEqual(
            result["data"],
            {
                "error_code": "mcp_timeout",
                "retryable": False,
                "side_effect_state": "unknown",
            },
        )

    def test_transport_loss_marks_side_effect_unknown(self) -> None:
        result = self._call_failing(RuntimeError("MCP server 未连接：good"))

        self.assertIs(result["ok"], False)
        self.assertEqual(
            result["data"],
            {
                "error_code": "mcp_transport_error",
                "retryable": False,
                "side_effect_state": "unknown",
            },
        )


if __name__ == "__main__":
    unittest.main()
