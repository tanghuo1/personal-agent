"""阻塞式审批钩子测试：allow_once / allow_always（降级）/ deny / 无 handler / 异常。"""

from __future__ import annotations

import unittest
from unittest import mock

from agent import graph
from tools import registry


class ApprovalHookTest(unittest.TestCase):
    def _execute(self, *, decision=None, handler=None, gate=None):
        executed: dict = {}

        def fake_handler(params):
            executed.update(params)
            return {"ok": True, "data": {}, "message": "done"}

        def default_gate(name, params, **kwargs):
            if params.get("confirm") is True:
                return None
            return {
                "ok": False,
                "data": {"needs_confirmation": True, "tool": name},
                "message": "需要确认",
            }

        if handler is None and decision is not None:
            handler = lambda name, params, denial: decision  # noqa: E731

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=fake_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate or default_gate),
        ):
            result = graph._execute_tool(
                "write_file", {"path": "x.txt"}, approval_handler=handler
            )
        return result, executed

    def test_allow_once_executes_with_confirm(self) -> None:
        result, executed = self._execute(decision="allow_once")
        self.assertTrue(result.get("ok"))
        self.assertEqual(executed.get("path"), "x.txt")
        self.assertIs(executed.get("confirm"), True)

    def test_approval_token_reaches_handler_context_only(self) -> None:
        seen: list[str | None] = []
        executed: dict = {}

        def tool_handler(params):
            seen.append(registry.approval_token_for("write_file"))
            executed.update(params)
            return {"ok": True, "data": {}, "message": "done"}

        def gate(name, params, **kwargs):
            if params.get("confirm") is True:
                return None
            return {
                "ok": False,
                "data": {"needs_confirmation": True, "tool": name},
                "message": "需要确认",
            }

        def approval(name, params, denial):
            del name, params, denial
            return {"decision": "allow_once", "approvalToken": "token-abc"}

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=tool_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool(
                "write_file", {"path": "x.txt"}, approval_handler=approval
            )

        self.assertTrue(result.get("ok"))
        self.assertEqual(seen, ["token-abc"])
        # 令牌只进受信上下文，不进入模型可见/传给 handler 的参数。
        self.assertNotIn("approvalToken", executed)
        self.assertNotIn("approvalToken", result.get("data", {}))

    def test_legacy_string_approval_has_no_token(self) -> None:
        seen: list[str | None] = []

        def tool_handler(params):
            del params
            seen.append(registry.approval_token_for("write_file"))
            return {"ok": True, "data": {}, "message": "done"}

        def gate(name, params, **kwargs):
            if params.get("confirm") is True:
                return None
            return {
                "ok": False,
                "data": {"needs_confirmation": True, "tool": name},
                "message": "需要确认",
            }

        def approval(name, params, denial):
            del name, params, denial
            return "allow_once"

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=tool_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool(
                "write_file", {"path": "x.txt"}, approval_handler=approval
            )

        self.assertTrue(result.get("ok"))
        self.assertEqual(seen, [None])

    def test_allow_always_is_downgraded_to_one_shot(self) -> None:
        """旧回调返回 allow_always：只放行当前一次，不产生持久授权。"""
        calls: list[str] = []

        def handler(name, params, denial):
            calls.append(name)
            return "allow_always"

        result, executed = self._execute(handler=handler)
        self.assertTrue(result.get("ok"))
        self.assertEqual(calls, ["write_file"], "审批回调应只调用一次")
        self.assertIs(executed.get("confirm"), True)

    def test_allow_always_does_not_persist_across_calls(self) -> None:
        """第二次同类调用仍需重新审批：核心不保存 allow_always grant。"""
        calls: list[str] = []

        def handler(name, params, denial):
            calls.append(name)
            return "allow_always"

        first, first_executed = self._execute(handler=handler)
        second, second_executed = self._execute(handler=handler)
        self.assertTrue(first.get("ok"))
        self.assertTrue(second.get("ok"))
        self.assertEqual(calls, ["write_file", "write_file"])
        self.assertIs(first_executed.get("confirm"), True)
        self.assertIs(second_executed.get("confirm"), True)

    def test_deny_keeps_denial(self) -> None:
        result, executed = self._execute(decision="deny")
        self.assertFalse(result.get("ok"))
        self.assertEqual(executed, {})

    def test_no_handler_keeps_legacy_denial(self) -> None:
        result, executed = self._execute(handler=None, decision=None)
        self.assertFalse(result.get("ok"))
        self.assertEqual(executed, {})

    def test_handler_exception_is_denied(self) -> None:
        def boom(name, params, denial):
            raise RuntimeError("approval backend down")

        result, executed = self._execute(handler=boom)
        self.assertFalse(result.get("ok"))
        self.assertEqual(executed, {})

    def test_model_supplied_confirm_still_requires_daemon_approval(self) -> None:
        executed: dict = {}
        approvals: list[str] = []

        def handler(params):
            executed.update(params)
            return {"ok": True, "data": {}, "message": "done"}

        def gate(name, params, **kwargs):
            if params.get("confirm") is True:
                return None
            return {
                "ok": False,
                "data": {"needs_confirmation": True, "tool": name},
                "message": "需要确认",
            }

        def deny(name, params, denial):
            approvals.append(name)
            return "deny"

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool(
                "run_shell",
                {"command": "echo x", "confirm": True},
                approval_handler=deny,
            )
        self.assertFalse(result.get("ok"))
        self.assertEqual(approvals, ["run_shell"])
        self.assertEqual(executed, {})

    def test_missing_permission_gate_denies_without_running_handler(self) -> None:
        calls: list[str] = []
        approvals: list[str] = []

        def handler(params):
            calls.append("handler")
            return {"ok": True, "data": {}, "message": "done"}

        def approval(name, params, denial):
            approvals.append(name)
            return "allow_once"

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", None),
        ):
            result = graph._execute_tool(
                "write_file", {"path": "x.txt"}, approval_handler=approval
            )

        self.assertFalse(result.get("ok"))
        self.assertEqual(
            result.get("data", {}).get("permission_blocked"), "permission_unavailable"
        )
        # Fail-closed: neither the tool handler nor the approval UI runs.
        self.assertEqual(calls, [])
        self.assertEqual(approvals, [])

    def test_raising_permission_gate_denies_without_running_handler(self) -> None:
        calls: list[str] = []
        approvals: list[str] = []

        def gate(name, params, **kwargs):
            raise RuntimeError("registry exploded")

        def handler(params):
            calls.append("handler")
            return {"ok": True, "data": {}, "message": "done"}

        def approval(name, params, denial):
            approvals.append(name)
            return "allow_once"

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool(
                "run_shell", {"command": "echo x"}, approval_handler=approval
            )

        self.assertFalse(result.get("ok"))
        self.assertEqual(
            result.get("data", {}).get("permission_blocked"), "permission_unavailable"
        )
        self.assertEqual(calls, [])
        self.assertEqual(approvals, [])

    def test_non_confirmation_denial_skips_handler(self) -> None:
        called: list[str] = []

        def readonly_gate(name, params, **kwargs):
            return {"ok": False, "data": {}, "message": "只读模式拒绝"}

        def handler(name, params, denial):
            called.append(name)
            return "allow_once"

        result, executed = self._execute(handler=handler, gate=readonly_gate)
        self.assertFalse(result.get("ok"))
        self.assertEqual(called, [])
        self.assertEqual(executed, {})


if __name__ == "__main__":
    unittest.main()
