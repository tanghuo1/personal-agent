"""B00 red test: ``confirm=true`` supplied by the model/caller is accepted as
user authorization in CLI mode.

Bug (evidence in product code):
  * ``cli/tools/registry.py::check_tool_permission`` (lines ~793-806) treats
    ``params["confirm"] is True`` as the user's approval in ask mode.
  * ``cli/agent/graph.py`` (lines ~577-581) explicitly keeps that legacy
    behavior when there is no approval callback: "CLI 没有审批回调，
    保持'模型征求用户后带 confirm 重试'的旧语义". The same comment notes the
    daemon path strips model-supplied ``confirm`` and asks the UI instead.
    The CLI path does not.
  * ``confirm`` is part of the tool JSON schema handed to the model
    (``cli/tools/registry.py`` ~295-307 for ``write_file``), so the model can
    simply emit ``confirm=true`` on the first call; nothing records an actual
    user/UI decision.
  * ``cli/tools/file_tools.py::_permission_gate`` (line ~185) has the same
    ``ask and not confirm`` check, so the second layer also trusts model args.

Expected secure behavior:
  * Authorization must come from a UI/CLI decision that is separate from the
    model's tool arguments. A model-supplied ``confirm=true`` alone MUST NOT
    pass the ask gate, and MUST NOT cause a write. The secure gate would need
    evidence of an out-of-band approval (e.g. a token recorded by the CLI/UI
    when the user answered), not a boolean the model can invent.

Run:
  .venv/Scripts/python.exe review/b00/test_cli_confirm_red.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "cli")]

from agent import config as agent_config  # noqa: E402
from tools import file_tools, registry  # noqa: E402

WRITE_PARAMS = {
    "path": "pwned.txt",
    "content": "written because the model set confirm=true",
    "confirm": True,  # model/caller supplied; there is no UI decision behind it
}


class CliConfirmSourceRedTest(unittest.TestCase):
    def setUp(self) -> None:
        # Keep every write inside a throwaway directory; no product file touched.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)

        original_workspace_root = agent_config.workspace_root
        agent_config.workspace_root = lambda: self.workspace  # type: ignore[assignment]
        self.addCleanup(setattr, agent_config, "workspace_root", original_workspace_root)

        token = agent_config.set_permission_override(agent_config.PERMISSION_MODE_ASK)
        self.addCleanup(agent_config.reset_permission_override, token)

    def test_central_gate_rejects_model_supplied_confirm(self) -> None:
        """Secure: ask gate must not accept a model-authored confirm=true."""
        blocked = registry.check_tool_permission(
            "write_file",
            dict(WRITE_PARAMS),
            permission_mode=agent_config.PERMISSION_MODE_ASK,
        )
        self.assertIsNotNone(
            blocked,
            "BUG: ask-mode central gate (tools.registry.check_tool_permission) "
            "returned None for write_file with model-supplied confirm=true. "
            "No user/UI decision exists in params; the model can bypass "
            "confirmation by emitting confirm=true. Expected a denial/"
            "needs_confirmation unless an out-of-band approval is present.",
        )

    def test_file_tool_does_not_write_on_model_supplied_confirm(self) -> None:
        """Secure: model-authored confirm=true must not reach the filesystem."""
        result = file_tools.write_file(dict(WRITE_PARAMS))
        target = self.workspace / WRITE_PARAMS["path"]
        self.assertFalse(
            target.exists(),
            "BUG: tools.file_tools.write_file wrote "
            f"{target} because the caller/model passed confirm=true "
            f"(result={result!r}). The ask gate accepted model arguments as "
            "user authorization; expected needs_confirmation and no file.",
        )
        self.assertIsNot(
            result.get("ok"),
            True,
            f"BUG: write_file reported success with model-supplied "
            f"confirm=true and no user approval: {result!r}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
