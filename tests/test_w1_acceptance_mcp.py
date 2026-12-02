"""W1-D 验收：MCP prompts 聚合、取文本与斜杠命令分发。

依据协调者给出的 W1 契约（``agent/mcp_bridge.py`` 模块级接口）：

- ``list_prompts() -> list[dict]``：聚合所有**在线** server 的 prompt，
  每条含 ``server`` / ``name`` / ``title`` / ``description`` / ``arguments``；
  离线 server 跳过，单个 server 出错不影响其它 server；
- ``get_prompt(server, name, arguments: dict | None = None) -> str``：
  返回拼好的纯文本；server 不存在 / 离线 / 取不到时**返回错误字符串**
  （以模块导出的 ``PROMPT_ERROR_PREFIX`` 开头），不抛异常；
- ``/mcp``：列出各 server 状态（走 ``cli.commands.dispatch``）；
- ``/mcp__<server>__<prompt>``：取 prompt 文本后按模板命令同一条路径送内核
  （``cli.commands._run_kernel_turn``），命令输出里带上内核回复。

隔离要求：不起 MCP 子进程、不联网。连接对象直接放进 ``_CONNECTIONS``，
其 ``request`` 用内存替身替换；``DATA_DIR`` / ``APPDATA`` 一律临时目录。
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
from typing import Any, Callable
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


class _Flex:
    """兼容属性与下标访问的替身对象（实现读对象或读字典都能用）。"""

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def __getitem__(self, key: str) -> Any:
        return self.__dict__[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.__dict__.get(key, default)


class _FakePromptSession:
    """替身 SDK 会话：``list_prompts`` / ``get_prompt`` 返回内存结果。"""

    def __init__(self, prompts: list[_Flex], replies: dict[str, str] | None = None) -> None:
        self.prompts = prompts
        self.replies = replies or {}
        self.list_calls = 0
        self.get_calls: list[tuple[str, Any]] = []

    def list_prompts(self) -> Any:
        self.list_calls += 1
        return _Flex(prompts=list(self.prompts))

    def get_prompt(self, name: str, arguments: Any = None, **kwargs: Any) -> Any:
        # 兼容 ``get_prompt(name, arguments)`` 与 ``get_prompt(name, arguments=...)``
        if arguments is None:
            arguments = kwargs.get("arguments")
        self.get_calls.append((name, arguments))
        text = self.replies.get(str(name))
        if text is None:
            raise RuntimeError(f"远端没有 prompt {name}")
        return _Flex(
            description=f"prompt {name}",
            messages=[_Flex(role="user", content=_Flex(type="text", text=text))],
        )


def _prompt(name: str, title: str, description: str, argument: str | None = None) -> _Flex:
    """构造一条 MCP ``list_prompts`` 条目（``argument`` 为 None 表示无参数）。"""
    arguments = (
        [_Flex(name=argument, description=f"{argument} 参数", required=True)]
        if argument
        else []
    )
    return _Flex(
        name=name,
        title=title,
        description=description,
        arguments=arguments,
    )


class McpPromptCase(unittest.TestCase):
    """临时数据目录 + 每个用例前后重置 MCP 连接表（不启动子进程）。"""

    def setUp(self) -> None:
        self.bridge = require_module(self, "agent.mcp_bridge")
        self.commands = require_module(self, "cli.commands")

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-w1-mcp-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        env_patch = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
                "MCP_ENABLED": "",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self._saved_connections = dict(self.bridge._CONNECTIONS)
        self._saved_initialized = getattr(self.bridge, "_INITIALIZED", False)
        self.bridge._CONNECTIONS.clear()
        self.addCleanup(self._restore_state)

    def _restore_state(self) -> None:
        self.bridge._CONNECTIONS.clear()
        self.bridge._CONNECTIONS.update(self._saved_connections)
        setattr(self.bridge, "_INITIALIZED", self._saved_initialized)

    # -- 替身连接 ---------------------------------------------------------
    def add_connection(
        self,
        name: str,
        session: _FakePromptSession | None,
        *,
        status: str = "online",
        error: str = "",
        prompts_loaded: bool = False,
    ) -> SimpleNamespace:
        """把一个替身连接放进 ``_CONNECTIONS``，返回该连接对象。

        ``prompts_loaded`` 对应实现的缓存标记：False 时 ``list_prompts`` 会通过
        ``request`` 现场拉取；True 时直接用 ``connection.prompts`` 缓存。
        """
        prompts = [
            self._normalized_prompt(name, item)
            for item in (getattr(session, "prompts", []) or [])
        ]
        connection = SimpleNamespace(
            name=name,
            status=status,
            error=error,
            timeout=2.0,
            tools=[],
            prompts=prompts,
            prompts_loaded=prompts_loaded,
        )
        if session is not None:
            connection.request = lambda factory, timeout=None, _s=session: factory(_s)
        else:

            def _should_not_be_called(factory, timeout=None):  # pragma: no cover - 断言用
                raise AssertionError(f"离线 server {name} 不应被调用")

            connection.request = _should_not_be_called
        self.bridge._CONNECTIONS[name] = connection
        return connection

    @staticmethod
    def _normalized_prompt(server: str, item: Any) -> dict:
        """把一个 prompt 替身条目录成实现缓存里的规整字典。"""
        return {
            "server": server,
            "name": str(item.get("name") or ""),
            "title": str(item.get("title") or ""),
            "description": str(item.get("description") or ""),
            "arguments": [
                {
                    "name": str(argument.get("name") or ""),
                    "description": str(argument.get("description") or ""),
                    "required": bool(argument.get("required", False)),
                }
                for argument in (item.get("arguments") or [])
            ],
        }

    def collect_prompts(self) -> list[dict]:
        """调用被测的 ``list_prompts`` 并校验返回结构。"""
        self.assertTrue(
            hasattr(self.bridge, "list_prompts"),
            "契约要求 agent.mcp_bridge.list_prompts 存在",
        )
        prompts = self.bridge.list_prompts()
        self.assertIsInstance(prompts, list)
        json.dumps(prompts, ensure_ascii=False)  # 必须可序列化
        for item in prompts:
            self.assertIsInstance(item, dict)
            for key in ("server", "name", "title", "description", "arguments"):
                self.assertIn(key, item, f"list_prompts 条目缺字段 {key}：{item}")
        return prompts

    def require_prompt_error_prefix(self) -> str:
        """取出实现导出的 ``PROMPT_ERROR_PREFIX``；缺失则直接判失败。"""
        prefix = getattr(self.bridge, "PROMPT_ERROR_PREFIX", None)
        if not isinstance(prefix, str) or not prefix.strip():
            self.fail("契约要求 agent.mcp_bridge.PROMPT_ERROR_PREFIX（非空字符串）")
        return prefix

    def require_get_prompt(self) -> Callable[..., Any]:
        """取出契约要求的 ``get_prompt``；缺失则直接判失败。"""
        function = getattr(self.bridge, "get_prompt", None)
        if not callable(function):
            self.fail("契约要求 agent.mcp_bridge.get_prompt(server, name, arguments) 存在")
        return function


class ListPromptsTests(McpPromptCase):
    """``list_prompts``：聚合在线 server、跳过离线、单点失败不影响其它。"""

    def test_aggregates_prompts_from_online_servers(self) -> None:
        """两个在线 server 的 prompt 都被聚合，字段与来源 server 正确。"""
        first = _FakePromptSession([_prompt("greet", "打招呼", "向用户问好", "name")])
        second = _FakePromptSession([_prompt("review", "评审", "审查一段代码", "code")])
        self.add_connection("srv-a", first)
        self.add_connection("srv-b", second)

        prompts = self.collect_prompts()

        by_name = {item["name"]: item for item in prompts}
        self.assertEqual(set(by_name), {"greet", "review"})
        self.assertEqual(by_name["greet"]["server"], "srv-a")
        self.assertEqual(by_name["review"]["server"], "srv-b")
        self.assertEqual(by_name["greet"]["title"], "打招呼")
        self.assertEqual(by_name["greet"]["description"], "向用户问好")
        self.assertIsInstance(by_name["greet"]["arguments"], list)
        self.assertIn("name", json.dumps(by_name["greet"]["arguments"], ensure_ascii=False))
        self.assertEqual(first.list_calls, 1)
        self.assertEqual(second.list_calls, 1)

    def test_offline_server_is_skipped(self) -> None:
        """离线 server 的 prompt 不进列表，也不会去请求它。"""
        online = _FakePromptSession([_prompt("greet", "打招呼", "向用户问好", "name")])
        self.add_connection("srv-up", online)
        self.add_connection("srv-down", None, status="offline", error="连接超时")

        prompts = self.collect_prompts()

        self.assertEqual([item["server"] for item in prompts], ["srv-up"])
        self.assertEqual([item["name"] for item in prompts], ["greet"])

    def test_one_server_failure_does_not_break_others(self) -> None:
        """单个 server 列 prompt 抛异常时，其它 server 仍正常返回。"""
        healthy = _FakePromptSession([_prompt("greet", "打招呼", "向用户问好", "name")])
        broken = _FakePromptSession([_prompt("boom", "坏", "会抛异常", "x")])

        def explode(name: str, arguments: Any = None, **kwargs: Any) -> Any:
            raise RuntimeError("远端报错")

        broken.get_prompt = explode  # type: ignore[assignment]
        broken.list_prompts = explode  # type: ignore[assignment]
        self.add_connection("srv-ok", healthy)
        self.add_connection("srv-bad", broken)

        prompts = self.collect_prompts()

        self.assertIn("greet", [item["name"] for item in prompts])


class GetPromptTests(McpPromptCase):
    """``get_prompt``：成功拼成纯文本，失败返回错误前缀字符串。"""

    def test_returns_text_with_arguments(self) -> None:
        """返回纯文本，含远端 prompt 的消息内容；参数原样传给 SDK。"""
        session = _FakePromptSession(
            [_prompt("greet", "打招呼", "向用户问好", "name")],
            replies={"greet": "你好，阿伟！很高兴见到你。"},
        )
        self.add_connection("srv-a", session)

        text: str = self.require_get_prompt()("srv-a", "greet", {"name": "阿伟"})

        self.assertIsInstance(text, str, "get_prompt 应返回拼好的纯文本")
        self.assertIn("你好，阿伟！很高兴见到你。", text)
        self.assertEqual([call[0] for call in session.get_calls], ["greet"])
        arguments = session.get_calls[0][1]
        self.assertIn("阿伟", json.dumps(arguments, ensure_ascii=False))

    def test_arguments_may_be_omitted(self) -> None:
        """``arguments`` 省略时按无参数 prompt 处理。"""
        session = _FakePromptSession(
            [_prompt("status", "状态", "汇报状态")], replies={"status": "一切正常。"}
        )
        self.add_connection("srv-a", session)

        text: str = self.require_get_prompt()("srv-a", "status")

        self.assertIn("一切正常。", text)

    def test_prompt_error_prefix_exists(self) -> None:
        """模块级 ``PROMPT_ERROR_PREFIX`` 是可直接用于判定的非空字符串。"""
        prefix = self.require_prompt_error_prefix()

        self.assertIsInstance(prefix, str)
        self.assertTrue(prefix.strip())

    def test_unknown_server_returns_error_string(self) -> None:
        """server 不存在时不抛异常，返回以 ``PROMPT_ERROR_PREFIX`` 开头的说明。"""
        prefix = self.require_prompt_error_prefix()

        text = self.require_get_prompt()("no-such-server", "greet")

        self.assertIsInstance(text, str)
        self.assertTrue(text.startswith(prefix), f"错误串未带前缀：{text!r}")
        self.assertIn("no-such-server", text)

    def test_offline_server_returns_error_string(self) -> None:
        """server 离线时返回错误前缀字符串，不会去请求它。"""
        prefix = self.require_prompt_error_prefix()
        self.add_connection("srv-down", None, status="offline", error="连接超时")

        text = self.require_get_prompt()("srv-down", "greet")

        self.assertTrue(text.startswith(prefix), f"错误串未带前缀：{text!r}")
        self.assertIn("srv-down", text)

    def test_sdk_failure_returns_error_string(self) -> None:
        """远端取 prompt 失败时返回带前缀的可读错误，带上 prompt 名与原因。"""
        prefix = self.require_prompt_error_prefix()
        session = _FakePromptSession([])  # 任何 get_prompt 都抛 RuntimeError
        self.add_connection("srv-a", session)

        text = self.require_get_prompt()("srv-a", "missing")

        self.assertTrue(text.startswith(prefix), f"错误串未带前缀：{text!r}")
        self.assertIn("missing", text)
        self.assertTrue(text.strip())


class McpCommandTests(McpPromptCase):
    """``/mcp``：列出各 server 状态。"""

    def test_mcp_lists_server_status(self) -> None:
        """``/mcp`` 输出在线/离线 server 的名称与状态。"""
        online = _FakePromptSession([_prompt("greet", "打招呼", "向用户问好", "name")])
        self.add_connection("srv-online", online, prompts_loaded=True)
        self.add_connection("srv-offline", None, status="offline", error="命令不存在")

        output = self.commands.dispatch_command("/mcp")

        self.assertTrue(output.strip(), "/mcp 没有输出")
        self.assertNotEqual(output.strip(), self.commands.UNKNOWN_COMMAND_MESSAGE)
        self.assertIn("srv-online", output)
        self.assertIn("srv-offline", output)
        self.assertTrue(
            any(word in output for word in ("online", "在线")),
            f"/mcp 未标出在线状态：{output!r}",
        )
        self.assertTrue(
            any(word in output for word in ("offline", "离线", "错误")),
            f"/mcp 未标出离线状态：{output!r}",
        )

    def test_mcp_without_servers_is_readable(self) -> None:
        """没有配置任何 server 时 /mcp 给出可读说明，而不是未识别命令。"""
        output = self.commands.dispatch_command("/mcp")

        self.assertTrue(output.strip(), "/mcp 没有输出")
        self.assertNotEqual(output.strip(), self.commands.UNKNOWN_COMMAND_MESSAGE)


class McpPromptCommandTests(McpPromptCase):
    """``/mcp__<server>__<prompt>``：取文本后按模板命令路径送内核。"""

    def setUp(self) -> None:
        super().setUp()
        self.kernel_calls: list[str] = []

        def fake_kernel_turn(ctx: Any, text: str) -> tuple[str, bool]:
            self.kernel_calls.append(text)
            return "【内核回复】已处理", True

        kernel_patch = patch.object(self.commands, "_run_kernel_turn", new=fake_kernel_turn)
        kernel_patch.start()
        self.addCleanup(kernel_patch.stop)

    def test_prompt_command_feeds_kernel(self) -> None:
        """``/mcp__srv-a__greet 阿伟`` 把 prompt 文本送内核，输出含内核回复。"""
        session = _FakePromptSession(
            [_prompt("greet", "打招呼", "向用户问好", "name")],
            replies={"greet": "你好，阿伟！请介绍一下今天的安排。"},
        )
        self.add_connection("srv-a", session, prompts_loaded=True)

        output = self.commands.dispatch_command("/mcp__srv-a__greet 阿伟")

        self.assertNotEqual(output.strip(), self.commands.UNKNOWN_COMMAND_MESSAGE)
        self.assertEqual(len(self.kernel_calls), 1, f"内核没有被调用一次：{self.kernel_calls!r}")
        self.assertIn("你好，阿伟！请介绍一下今天的安排。", self.kernel_calls[0])
        self.assertIn("【内核回复】已处理", output)
        self.assertEqual([call[0] for call in session.get_calls], ["greet"])

    def test_prompt_command_without_arguments(self) -> None:
        """无参 prompt 命令同样可用。"""
        session = _FakePromptSession(
            [_prompt("status", "状态", "汇报状态")], replies={"status": "一切正常。"}
        )
        self.add_connection("srv-a", session, prompts_loaded=True)

        output = self.commands.dispatch_command("/mcp__srv-a__status")

        self.assertNotEqual(output.strip(), self.commands.UNKNOWN_COMMAND_MESSAGE)
        self.assertEqual(len(self.kernel_calls), 1, f"内核没有被调用一次：{self.kernel_calls!r}")
        self.assertIn("一切正常。", self.kernel_calls[0])
        self.assertIn("【内核回复】已处理", output)

    def test_unknown_prompt_reports_error_without_kernel_call(self) -> None:
        """取不到 prompt 时给可读错误，不把空文本送内核。"""
        session = _FakePromptSession([])
        self.add_connection("srv-a", session, prompts_loaded=True)

        output = self.commands.dispatch_command("/mcp__srv-a__missing")

        self.assertEqual(self.kernel_calls, [], "取 prompt 失败时不应调用内核")
        self.assertNotEqual(output.strip(), self.commands.UNKNOWN_COMMAND_MESSAGE)
        self.assertIn("missing", output, f"提示里应点名缺失的 prompt：{output!r}")
        self.assertIn("prompt", output.lower(), f"提示里应说明是 prompt 问题：{output!r}")


if __name__ == "__main__":
    unittest.main()
