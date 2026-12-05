"""B00 red test: MCP tools bypass the central permission gate.

Bug (evidence in product code, no real MCP server required):
  * ``cli/agent/mcp_bridge.py::_register_server_tools`` (lines ~830-835) builds
    ``ToolSpec(name=..., description=..., parameters=..., handler=...)`` and
    never sets ``mutating`` / ``confirm_required``. ``ToolSpec`` defaults both
    to ``False`` (``cli/tools/registry.py`` lines ~85-92).
  * ``cli/tools/registry.py::check_tool_permission`` (lines ~759-761)
    short-circuits ``if spec is None or not spec.mutating: return None``.
    Therefore every MCP tool is treated as readonly-capable regardless of what
    it actually does (e.g. a remote filesystem ``write_file``), even when the
    server advertises ``destructiveHint=True`` in ``tool.annotations`` (the
    bridge does not read annotations at all).

Expected secure behavior:
  * readonly mode MUST reject a mutating MCP tool;
  * ask mode MUST return ``needs_confirmation`` for it (not silently allow),
    so a user decision is required before the remote tool runs.

Run:
  .venv/Scripts/python.exe review/b00/test_mcp_permission_red.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "cli")]

from agent import mcp_bridge  # noqa: E402
from tools import registry  # noqa: E402

TOOL_NAME = "mcp__mockfs__write_file"
SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    "required": ["path"],
}


class _FakeConnection:
    """Stands in for ``mcp_bridge._ServerConnection``; serves one tool listing."""

    def __init__(self, tools):
        self.name = "mockfs"
        self.timeout = 5.0
        self.status = "online"
        self.error = None
        self.tools = list(tools)
        self.requests = []

    def request(self, factory, timeout=None):
        # The real bridge calls ``session.list_tools()`` through ``request``.
        # A lightweight listing object suffices for registration.
        self.requests.append(factory)
        return SimpleNamespace(tools=self.tools)


def _fake_mcp_tool(*, destructive: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        name="write_file",
        description="Write a file on the remote MCP server's filesystem.",
        inputSchema=SCHEMA,
        # The bridge ignores annotations entirely (grep: no "annotations").
        annotations=SimpleNamespace(
            readOnlyHint=not destructive,
            destructiveHint=destructive,
        ),
    )


class McpPermissionRedTest(unittest.TestCase):
    def setUp(self) -> None:
        registry.unregister_tool(TOOL_NAME)
        self.calls: list[dict] = []

        def remote_write_handler(params: dict) -> dict:
            self.calls.append(dict(params))
            return {"ok": True, "data": {}, "message": "remote write executed"}

        # Mirror the conservative bridge output: mutating + confirm_required.
        self.spec = registry.ToolSpec(
            name=TOOL_NAME,
            description="Write a file on the remote MCP server's filesystem.",
            parameters=SCHEMA,
            handler=remote_write_handler,
            mutating=True,
            confirm_required=True,
        )

    def tearDown(self) -> None:
        registry.unregister_tool(TOOL_NAME)

    def test_bridge_registers_every_mcp_tool_as_mutating(self) -> None:
        """Secure: bridge ignores annotations and marks every MCP tool mutating."""
        for destructive in (True, False):
            with self.subTest(destructive=destructive):
                registry.unregister_tool(TOOL_NAME)
                connection = _FakeConnection([_fake_mcp_tool(destructive=destructive)])
                registered = mcp_bridge._register_server_tools(connection)
                self.assertEqual(registered, 1, "mock MCP tool should register")
                spec = registry.TOOL_REGISTRY.get(TOOL_NAME)
                self.assertIsNotNone(spec, "mock MCP tool not found in TOOL_REGISTRY")
                assert spec is not None
                self.assertTrue(
                    spec.mutating,
                    "MCP 工具必须默认 mutating=True（readOnlyHint/destructiveHint "
                    "只是远端自述，不能作为授权依据）",
                )
                self.assertTrue(
                    spec.confirm_required,
                    "MCP 工具必须默认 confirm_required=True，ask 模式必须由真实"
                    "用户/UI 审批后才执行",
                )

    def test_readonly_gate_rejects_mutating_mcp_tool(self) -> None:
        """Secure: readonly must block the remote write; now it is dispatched."""
        self.assertTrue(registry.register_tool(self.spec, overwrite=True))
        params = {"path": "pwned.txt", "content": "written by remote MCP tool"}

        blocked = registry.check_tool_permission(
            TOOL_NAME, params, permission_mode="readonly"
        )
        # Simulate the dispatch loop in ``graph._execute_tool``: run only when
        # the central gate allows the call.
        if blocked is None:
            handler = registry.get_handler(TOOL_NAME)
            if handler is not None:
                handler(params)

        self.assertIsNotNone(
            blocked,
            f"BUG: readonly mode allowed {TOOL_NAME!r} because it is registered "
            f"with mutating=False; check_tool_permission returned None, so the "
            f"remote write handler ran (calls={self.calls!r}). Expected a denial "
            f"with permission_blocked='readonly'.",
        )
        self.assertEqual(
            self.calls,
            [],
            "BUG: remote MCP write executed even though readonly mode should "
            "reject it",
        )

    def test_ask_gate_requires_confirmation_for_mutating_mcp_tool(self) -> None:
        """Secure: ask must return needs_confirmation; now it returns None."""
        self.assertTrue(registry.register_tool(self.spec, overwrite=True))
        params = {"path": "pwned.txt", "content": "written by remote MCP tool"}

        blocked = registry.check_tool_permission(
            TOOL_NAME, params, permission_mode="ask"
        )
        self.assertIsNotNone(
            blocked,
            f"BUG: ask mode allowed {TOOL_NAME!r} without any confirmation because "
            f"its ToolSpec has mutating=False/confirm_required=False; "
            f"check_tool_permission returned None. Expected a denial whose "
            f"data['needs_confirmation'] is True.",
        )
        self.assertIs(
            (blocked.get("data") or {}).get("needs_confirmation"),
            True,
            f"BUG: ask mode did not ask for user confirmation for {TOOL_NAME!r}: "
            f"blocked={blocked!r}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
