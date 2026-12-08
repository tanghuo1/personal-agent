"""阻塞式审批钩子测试：allow_once / allow_always（降级）/ deny / 无 handler / 异常。"""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from agent import graph
from daemon import protocol
from daemon.approvals import ApprovalRegistry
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

    def test_permission_recheck_failure_after_approval_skips_handler(self) -> None:
        """审批回调返回 allow 后，二次权限闸门仍拒绝时不得执行 handler。"""
        executed: dict = {}
        approvals: list[str] = []

        def fake_handler(params):
            executed.update(params)
            return {"ok": True, "data": {}, "message": "done"}

        def gate(name, params, **kwargs):
            if kwargs.get("approved"):
                return {
                    "ok": False,
                    "data": {"reason": "permission revoked during approval"},
                    "message": "审批后仍被拦截",
                }
            return {
                "ok": False,
                "data": {"needs_confirmation": True, "tool": name},
                "message": "需要确认",
            }

        def approval(name, params, denial):
            del params, denial
            approvals.append(name)
            return {"decision": "allow_once", "approvalToken": "token-abc"}

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=fake_handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool(
                "write_file", {"path": "x.txt"}, approval_handler=approval
            )

        self.assertFalse(result.get("ok"))
        self.assertEqual(approvals, ["write_file"], "只应询问一次审批")
        self.assertEqual(executed, {}, "二次权限校验失败不得执行 handler")


class ApprovalScopeIsolationTest(unittest.TestCase):
    """审批令牌作用域：嵌套恢复、并发隔离、旧作用域退出后不可见。"""

    def test_nested_scopes_restore_outer_token_and_reset(self) -> None:
        with registry.approved_tool_call("apply_patch", "outer"):
            self.assertEqual(registry.approval_token_for("apply_patch"), "outer")
            with registry.approved_tool_call("apply_patch", "inner"):
                self.assertEqual(
                    registry.approval_token_for("apply_patch"), "inner"
                )
                self.assertIsNone(registry.approval_token_for("write_file"))
            self.assertEqual(registry.approval_token_for("apply_patch"), "outer")
        self.assertIsNone(registry.approval_token_for("apply_patch"))

    def test_concurrent_scopes_do_not_leak_tokens_across_threads(self) -> None:
        barrier = threading.Barrier(2)
        seen: dict[str, str | None] = {}
        after: dict[str, str | None] = {}

        def worker(label: str, token: str) -> None:
            with registry.approved_tool_call("apply_patch", token):
                barrier.wait(timeout=5)
                seen[label] = registry.approval_token_for("apply_patch")
            after[label] = registry.approval_token_for("apply_patch")

        threads = [
            threading.Thread(target=worker, args=("a", "token-a")),
            threading.Thread(target=worker, args=("b", "token-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertEqual(seen, {"a": "token-a", "b": "token-b"})
        self.assertEqual(after, {"a": None, "b": None})


class ApprovalRegistryLifecycleTest(unittest.TestCase):
    """线程审批注册表：A/B 并发独立、超时与显式取消都按拒绝处理。"""

    def test_two_approvals_resolve_independently(self) -> None:
        registry_items = ApprovalRegistry()
        first = registry_items.create("run_shell", {"command": "one"})
        second = registry_items.create("write_file", {"path": "two.txt"})
        decisions: dict[str, str] = {}

        def wait(label: str, approval_id: str) -> None:
            decisions[label] = registry_items.wait(approval_id, 2.0)

        workers = [
            threading.Thread(target=wait, args=("a", first.id)),
            threading.Thread(target=wait, args=("b", second.id)),
        ]
        for thread in workers:
            thread.start()
        self.assertTrue(registry_items.resolve(second.id, protocol.APPROVAL_ALLOW_ONCE))
        self.assertTrue(registry_items.resolve(first.id, protocol.APPROVAL_DENY))
        for thread in workers:
            thread.join(timeout=2)

        self.assertEqual(
            decisions,
            {"a": protocol.APPROVAL_DENY, "b": protocol.APPROVAL_ALLOW_ONCE},
        )
        self.assertEqual(registry_items.pending(), [])

    def test_timeout_and_explicit_cancel_deny_and_clean_up(self) -> None:
        registry_items = ApprovalRegistry()
        timed_out = registry_items.create("run_shell")
        self.assertEqual(
            registry_items.wait(timed_out.id, 0.01), protocol.APPROVAL_DENY
        )
        self.assertIsNone(registry_items.get(timed_out.id))
        self.assertEqual(registry_items.pending(), [])

        cancelled = registry_items.create("write_file")
        self.assertTrue(
            registry_items.resolve(cancelled.id, protocol.APPROVAL_DENY)
        )
        self.assertEqual(
            registry_items.wait(cancelled.id, 1.0), protocol.APPROVAL_DENY
        )
        self.assertFalse(
            registry_items.resolve(cancelled.id, protocol.APPROVAL_ALLOW_ONCE)
        )


if __name__ == "__main__":
    unittest.main()
