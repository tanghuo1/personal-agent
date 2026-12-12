"""write_file 的会话写归属：自己写过的文件可覆盖，别人的仍要 overwrite。"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import file_tools


class WriteSessionScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-write-session-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "PERMISSION_MODE": "auto",
                "AGENT_WORKSPACE": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        root_patch = patch.object(file_tools._config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        file_tools.clear_session_writes()
        self.addCleanup(file_tools.clear_session_writes)

    def write(self, params: dict) -> dict:
        result = file_tools.write_file(params)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        return result

    def test_session_created_file_can_be_overwritten_without_flag(self) -> None:
        with file_tools.write_session_scope("session-a"):
            first = self.write({"path": "tools-audit.md", "content": "v1"})
            self.assertIs(first["ok"], True)
            self.assertIs(first["data"]["created"], True)

            second = self.write({"path": "tools-audit.md", "content": "v2"})
            self.assertIs(second["ok"], True, second["message"])
            self.assertIs(second["data"]["overwritten"], True)
        self.assertEqual(
            (self.root / "tools-audit.md").read_text(encoding="utf-8"), "v2"
        )

    def test_preexisting_file_is_rejected_with_actionable_message(self) -> None:
        (self.root / "report.md").write_text("原始内容", encoding="utf-8")

        with file_tools.write_session_scope("session-a"):
            refused = self.write({"path": "report.md", "content": "覆盖内容"})

        self.assertIs(refused["ok"], False)
        message = refused["message"]
        self.assertIn("不是本次会话创建的", message)
        self.assertIn("overwrite: true", message)
        self.assertIn("edit_file", message)
        self.assertEqual(
            (self.root / "report.md").read_text(encoding="utf-8"), "原始内容"
        )

    def test_preexisting_file_with_overwrite_is_then_session_owned(self) -> None:
        (self.root / "report.md").write_text("原始内容", encoding="utf-8")

        with file_tools.write_session_scope("session-a"):
            overwritten = self.write(
                {"path": "report.md", "content": "第一版", "overwrite": True}
            )
            self.assertIs(overwritten["ok"], True)
            self.assertEqual(
                (self.root / "report.md").read_text(encoding="utf-8"), "第一版"
            )

            # 覆盖成功后，本会话后续再写不再需要 overwrite。
            again = self.write({"path": "report.md", "content": "第二版"})
            self.assertIs(again["ok"], True, again["message"])
        self.assertEqual(
            (self.root / "report.md").read_text(encoding="utf-8"), "第二版"
        )

    def test_sessions_do_not_share_written_paths(self) -> None:
        with file_tools.write_session_scope("session-a"):
            created = self.write({"path": "shared.md", "content": "a"})
            self.assertIs(created["ok"], True)

        with file_tools.write_session_scope("session-b"):
            refused = self.write({"path": "shared.md", "content": "b"})
            self.assertIs(refused["ok"], False)
            self.assertIn("overwrite: true", refused["message"])

        with file_tools.write_session_scope("session-a"):
            allowed = self.write({"path": "shared.md", "content": "a2"})
            self.assertIs(allowed["ok"], True, allowed["message"])
        self.assertEqual((self.root / "shared.md").read_text(encoding="utf-8"), "a2")

    def test_daemon_style_tool_node_state_supplies_the_session(self) -> None:
        """模拟 graph.tool_node(state)：不显式 scope 也能按 TurnContext.session_id 隔离。"""

        class Ctx:
            def __init__(self, session_id: str) -> None:
                self.session_id = session_id

        def tool_node(state: dict) -> dict:
            # 与 agent/graph.py 的 tool_node 一致：state 是局部变量。
            return file_tools.write_file({"path": "auto.md", "content": state["text"]})

        first = tool_node({"context": Ctx("stack-a"), "text": "v1"})
        self.assertIs(first["ok"], True)

        second = tool_node({"context": Ctx("stack-a"), "text": "v2"})
        self.assertIs(second["ok"], True, second["message"])

        other_session = tool_node({"context": Ctx("stack-b"), "text": "v3"})
        self.assertIs(other_session["ok"], False)
        self.assertIn("overwrite: true", other_session["message"])

        self.assertEqual((self.root / "auto.md").read_text(encoding="utf-8"), "v2")


if __name__ == "__main__":
    unittest.main()
