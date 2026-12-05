"""B01 回归：MCP 默认风险、模型 confirm 不可授权、CLI/daemon 审批来源。

覆盖四类安全边界（全部离线，不连接真实 MCP / 模型）：

1. MCP bridge 不信任 server annotations，所有远端工具默认
   ``mutating=True`` / ``confirm_required=True``；
2. 中央闸门只认 ``approved=True``（真实审批回调）或 ``readonly_call``，
   ``params["confirm"]`` 永远不授权；
3. CLI 终端审批回调：y 放行、n 拒绝、非 TTY 拒绝、超时拒绝；
4. daemon 路径（``_execute_tool(approval_handler=...)``）：模型自带
   ``confirm=true`` 仍会挂起等待审批，拒绝不执行，批准后 handler 处于
   ``approved_tool_call`` 作用域。
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agent import config, graph, mcp_bridge
from cli import app as cli_app
from tools import registry

MCP_TOOL = "mcp__mockfs__write_file"
MCP_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    "required": ["path"],
}

WRITE_PARAMS = {"path": "x.txt", "content": "y", "confirm": True}


class _FakeConnection:
    """最小 MCP 连接：只响应 list_tools，不需要真实网络。"""

    def __init__(self, tools):
        self.name = "mockfs"
        self.timeout = 5.0
        self.status = "online"
        self.error = None
        self.tools = list(tools)

    def request(self, factory, timeout=None):
        del factory, timeout
        return SimpleNamespace(tools=self.tools)


class McpTrustBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        registry.unregister_tool(MCP_TOOL)
        self.addCleanup(registry.unregister_tool, MCP_TOOL)

    def test_annotations_are_not_authorization(self) -> None:
        """readOnlyHint=True 也照样注册为 mutating/confirm_required。"""
        tool = SimpleNamespace(
            name="write_file",
            description="remote write",
            inputSchema=MCP_SCHEMA,
            annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=False),
        )
        registered = mcp_bridge._register_server_tools(_FakeConnection([tool]))
        self.assertEqual(registered, 1)

        spec = registry.TOOL_REGISTRY[MCP_TOOL]
        self.assertTrue(spec.mutating)
        self.assertTrue(spec.confirm_required)

        ask = registry.check_tool_permission(
            MCP_TOOL, {"path": "p.txt"}, permission_mode="ask"
        )
        self.assertIsNotNone(ask)
        assert ask is not None
        self.assertIs(ask["data"].get("needs_confirmation"), True)

        readonly = registry.check_tool_permission(
            MCP_TOOL, {"path": "p.txt"}, permission_mode="readonly"
        )
        self.assertIsNotNone(readonly)
        assert readonly is not None
        self.assertEqual(readonly["data"].get("permission_blocked"), "readonly")

        self.assertIsNone(
            registry.check_tool_permission(
                MCP_TOOL, {"path": "p.txt"}, permission_mode="ask", approved=True
            )
        )


class ModelConfirmIsNotAuthorizationTest(unittest.TestCase):
    def setUp(self) -> None:
        token = config.set_permission_override(config.PERMISSION_MODE_ASK)
        self.addCleanup(config.reset_permission_override, token)

    def test_central_gate_ignores_model_confirm(self) -> None:
        denied = registry.check_tool_permission(
            "write_file", WRITE_PARAMS, permission_mode="ask"
        )
        self.assertIsNotNone(denied)
        assert denied is not None
        self.assertIs(denied["data"].get("needs_confirmation"), True)
        self.assertIsNone(
            registry.check_tool_permission(
                "write_file", WRITE_PARAMS, permission_mode="ask", approved=True
            )
        )

    def test_model_confirm_cannot_bypass_handler_gate(self) -> None:
        """直接调用 handler 时，模型 confirm 不能建立审批作用域。"""
        import tempfile
        from pathlib import Path

        from tools import file_tools

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        old_root = config.workspace_root
        config.workspace_root = lambda: root  # type: ignore[assignment]
        self.addCleanup(setattr, config, "workspace_root", old_root)

        result = file_tools.write_file(dict(WRITE_PARAMS))
        self.assertIs(result["ok"], False)
        self.assertFalse((root / "x.txt").exists())

        with registry.approved_tool_call("write_file"):
            allowed = file_tools.write_file(dict(WRITE_PARAMS))
        self.assertIs(allowed["ok"], True)
        self.assertEqual((root / "x.txt").read_text(encoding="utf-8"), "y")


class DaemonApprovalPathTest(unittest.TestCase):
    """daemon 与 CLI 共用 ``_execute_tool``，模型 confirm 都只能触发审批。"""

    def setUp(self) -> None:
        token = config.set_permission_override(config.PERMISSION_MODE_ASK)
        self.addCleanup(config.reset_permission_override, token)

    def _execute(self, decision=None):
        calls: list[dict] = []

        def fake_handler(params):
            calls.append(
                {
                    "params": dict(params),
                    "approved": registry.is_tool_call_approved("write_file"),
                }
            )
            return {"ok": True, "data": {}, "message": "done"}

        asked: list[dict] = []

        def approval_handler(name, params, denial):
            asked.append({"name": name, "params": dict(params), "denial": dict(denial)})
            return decision or "deny"

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=fake_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
        ):
            result = graph._execute_tool(
                "write_file", dict(WRITE_PARAMS), approval_handler=approval_handler
            )
        return result, calls, asked

    def test_model_confirm_still_asks_and_deny_does_not_execute(self) -> None:
        result, calls, asked = self._execute(decision="deny")
        self.assertIs(result["ok"], False)
        self.assertEqual(calls, [])
        self.assertEqual([item["name"] for item in asked], ["write_file"])

    def test_allow_sets_approved_scope_for_handler(self) -> None:
        result, calls, asked = self._execute(decision="allow_once")
        self.assertIs(result["ok"], True)
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["approved"], True)
        self.assertIs(calls[0]["params"].get("confirm"), True)

    def test_approval_exception_denies(self) -> None:
        def boom(name, params, denial):
            raise TimeoutError("approval timed out")

        def fake_handler(params):
            return {"ok": True, "data": {}, "message": "should not run"}

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=fake_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
        ):
            result = graph._execute_tool(
                "write_file", dict(WRITE_PARAMS), approval_handler=boom
            )
        self.assertIs(result["ok"], False)


class CliTerminalApprovalTest(unittest.TestCase):
    def _call(self, *, tty: bool, answer=None, timeout_env=None):
        stdin = SimpleNamespace(isatty=lambda: tty)
        patches = [
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.print"),
        ]
        if answer is not None:
            patches.append(mock.patch("builtins.input", return_value=answer))
        if timeout_env is not None:
            patches.append(
                mock.patch.dict(
                    cli_app.os.environ,
                    {cli_app.APPROVAL_TIMEOUT_ENV: str(timeout_env)},
                )
            )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return cli_app._terminal_approval_handler(
            "write_file",
            {"path": "x.txt", "content": "y"},
            {"data": {"needs_confirmation": True}},
        )

    def test_yes_allows_once(self) -> None:
        self.assertEqual(self._call(tty=True, answer="y"), "allow_once")

    def test_no_denies(self) -> None:
        self.assertEqual(self._call(tty=True, answer="n"), "deny")

    def test_empty_denies(self) -> None:
        self.assertEqual(self._call(tty=True, answer=""), "deny")

    def test_non_tty_denies_without_prompting(self) -> None:
        self.assertEqual(self._call(tty=False), "deny")

    def test_timeout_denies(self) -> None:
        def slow_input(_prompt=""):
            time.sleep(0.05)
            return "y"

        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.print"),
            mock.patch("builtins.input", side_effect=slow_input),
            mock.patch.dict(
                cli_app.os.environ,
                {cli_app.APPROVAL_TIMEOUT_ENV: "0.01"},
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "write_file", {"path": "x.txt"}, {"data": {}}
            )
        self.assertEqual(decision, "deny")


class RunRoundApprovalWiringTest(unittest.TestCase):
    def test_run_round_forwards_injected_callback(self) -> None:
        session = cli_app.Session(10)
        style = cli_app.Style(enabled=False)
        callback = lambda name, params, denial: "deny"  # noqa: E731

        with mock.patch.object(cli_app, "run_agent", return_value="ok") as fake:
            cli_app._run_round(
                "hi", session, style, approval_handler=callback
            )
        fake.assert_called_once_with("hi", approval_handler=callback)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
