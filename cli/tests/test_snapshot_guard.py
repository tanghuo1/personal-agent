"""P2-2：破坏性操作前的自动快照（判定逻辑 + daemon 实测）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.runtime import ActiveTurn
from daemon.server import create_app
from daemon.snapshot_guard import (
    APPLY_PATCH_FILE_THRESHOLD,
    LABEL_PREFIX,
    WRITE_CALL_THRESHOLD,
    SnapshotGuard,
    analyze_patch,
)
from daemon.store import Store
from tools.shell_tool import destructive_command_reason


def make_patch(files: int, *, deletion: bool = False) -> str:
    """构造只含新增（或含一行删除）的 unified diff，供文件数/删除触发测试。"""
    parts: list[str] = []
    for index in range(files):
        parts.append(f"--- a/file{index}.py\n+++ b/file{index}.py\n")
        if deletion:
            parts.append("@@ -1,2 +1,1 @@\n-removed line\n context line\n")
        else:
            parts.append("@@ -0,0 +1 @@\n+new line\n")
    return "".join(parts)


class SnapshotGuardUnitTests(unittest.TestCase):
    def test_write_threshold_boundary_five_ok_six_triggers(self) -> None:
        guard = SnapshotGuard()
        for index in range(WRITE_CALL_THRESHOLD):
            with self.subTest(write_index=index + 1):
                self.assertIsNone(
                    guard.on_tool_start(
                        "write_file", {"path": f"f{index}.txt"}, f"c{index}"
                    )
                )
        decision = guard.on_tool_start(
            "write_file", {"path": "f5.txt"}, "c5"
        )
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertTrue(decision.label.startswith(LABEL_PREFIX))
        self.assertIn(str(WRITE_CALL_THRESHOLD + 1), decision.reason)
        # 第 7 次不再重复建（每轮最多 1 个）。
        self.assertIsNone(
            guard.on_tool_start("write_file", {"path": "f6.txt"}, "c6")
        )

    def test_write_threshold_counts_edit_file_too(self) -> None:
        guard = SnapshotGuard()
        for index in range(3):
            guard.on_tool_start("write_file", {"path": f"w{index}"}, f"w{index}")
        for index in range(2):
            self.assertIsNone(
                guard.on_tool_start("edit_file", {"path": f"e{index}"}, f"e{index}")
            )
        self.assertIsNotNone(
            guard.on_tool_start("edit_file", {"path": "e2"}, "e2")
        )

    def test_destructive_shell_commands_are_detected(self) -> None:
        commands = (
            "del a.txt",
            "erase a.txt",
            "rd /s /q build",
            "rmdir build",
            "rm -rf build",
            "rm a.txt",
            "move a.txt b.txt",
            "mv a.txt b.txt",
            "Remove-Item -Recurse build",
            "ri a.txt",
            "robocopy src dst /MIR",
            'cmd /c del "a.txt" "b.txt"',
            "powershell -Command Remove-Item a.txt",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertIsNotNone(destructive_command_reason(command))
                guard = SnapshotGuard()
                decision = guard.on_tool_start(
                    "run_shell", {"command": command}, "call-1"
                )
                self.assertIsNotNone(decision)
                assert decision is not None
                self.assertTrue(decision.label.startswith(LABEL_PREFIX))

    def test_read_only_commands_do_not_trigger(self) -> None:
        commands = (
            "ls",
            "ls -la",
            "cat a.py",
            "grep rm a.py",
            "grep -rn delete .",
            "git status",
            "git log --oneline",
            "git diff",
            "dir",
            "type a.txt",
            "find . -name '*.py'",
            "python --version",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertIsNone(destructive_command_reason(command))
                guard = SnapshotGuard()
                self.assertIsNone(
                    guard.on_tool_start("run_shell", {"command": command}, "c")
                )

    def test_apply_patch_file_threshold_and_deletion(self) -> None:
        self.assertEqual(
            analyze_patch(make_patch(APPLY_PATCH_FILE_THRESHOLD)),
            {"fileCount": APPLY_PATCH_FILE_THRESHOLD, "hasDeletion": False},
        )
        five = SnapshotGuard()
        self.assertIsNone(
            five.on_tool_start("apply_patch", {"patch": make_patch(5)}, "p5")
        )

        six = SnapshotGuard()
        decision = six.on_tool_start(
            "apply_patch", {"patch": make_patch(APPLY_PATCH_FILE_THRESHOLD + 1)}, "p6"
        )
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertTrue(decision.label.startswith(LABEL_PREFIX))

        deleting = SnapshotGuard()
        single = make_patch(1, deletion=True)
        self.assertTrue(analyze_patch(single)["hasDeletion"])
        deletion_decision = deleting.on_tool_start(
            "apply_patch", {"patch": single}, "pd"
        )
        self.assertIsNotNone(deletion_decision)
        assert deletion_decision is not None
        self.assertIn("删除", deletion_decision.reason)

        adding = SnapshotGuard()
        self.assertIsNone(
            adding.on_tool_start("apply_patch", {"patch": make_patch(1)}, "pa")
        )

    def test_one_snapshot_per_turn_dedupe(self) -> None:
        guard = SnapshotGuard()
        first = guard.on_tool_start(
            "run_shell", {"command": "del a.txt"}, "call-1"
        )
        self.assertIsNotNone(first)
        self.assertTrue(guard.created)
        self.assertIsNone(
            guard.on_tool_start(
                "apply_patch", {"patch": make_patch(1, deletion=True)}, "call-2"
            )
        )
        for index in range(10):
            self.assertIsNone(
                guard.on_tool_start(
                    "write_file", {"path": f"x{index}"}, f"w{index}"
                )
            )

    def test_label_prefix_and_length(self) -> None:
        guard = SnapshotGuard()
        decision = guard.on_tool_start(
            "run_shell", {"command": "cmd /c del " + "a" * 200}, "call-long"
        )
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertTrue(decision.label.startswith(LABEL_PREFIX))
        self.assertLessEqual(len(decision.label), 80)


class RuntimeSnapshotFailureTests(unittest.TestCase):
    def test_checkpoint_failure_does_not_block_tool(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="personal-agent-snapshot-fail-")
        self.addCleanup(temp.cleanup)
        app = create_app(
            {
                "data_dir": Path(temp.name),
                "web_dir": Path(temp.name) / "missing-web",
            }
        )
        runtime = app.state.runtime
        runtime.store.upsert_session("s1")
        active = ActiveTurn("turn-1", "req-1", "s1", threading.Event())
        guard = SnapshotGuard()
        result = {"ok": True, "data": {"exit_code": 0}, "message": "done"}

        with mock.patch.object(
            runtime.store, "create_checkpoint", side_effect=RuntimeError("db down")
        ):
            runtime._tool_event(
                active,
                "tool_start",
                {"name": "run_shell", "params": {"command": "del a.txt"}, "callId": "c1"},
                guard=guard,
            )
            runtime._tool_event(
                active,
                "tool_end",
                {"name": "run_shell", "result": result, "callId": "c1"},
                guard=guard,
            )

        self.assertEqual(result["data"], {"exit_code": 0})
        self.assertEqual(result["message"], "done")
        events = runtime.store.list_events("s1")
        starts = [e for e in events if e["name"] == protocol.EVENT_TOOL_START]
        ends = [e for e in events if e["name"] == protocol.EVENT_TOOL_END]
        self.assertTrue(starts and ends)
        self.assertNotIn("checkpoint", starts[0]["data"])
        self.assertNotIn("checkpoint", ends[0]["data"])


class DaemonAutoSnapshotTests(unittest.TestCase):
    """auto 模式下 run_shell 删除 5 个文件：执行前建 checkpoint + 结果带提示。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-auto-snap-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.3,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token
        self.headers = {"X-PA-Token": self.token}

        self.files = [self.data_dir / f"to-delete-{index}.txt" for index in range(5)]
        for path in self.files:
            path.write_text("payload", encoding="utf-8")

    @contextmanager
    def open_socket(self, session_id: str = "s1"):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=0)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: cmd /c del 真实执行")
    def test_run_shell_delete_snapshots_before_execution(self) -> None:
        command = "cmd /c del " + " ".join(f'"{path}"' for path in self.files)
        call = {
            "id": "call-shell-1",
            "type": "function",
            "function": {"name": "run_shell", "arguments": json.dumps({"command": command})},
        }
        responses = [
            SimpleNamespace(content=None, tool_calls=[call]),
            SimpleNamespace(content="5 个文件已清理。", tool_calls=None),
        ]

        checkpoint_calls: list[dict] = []
        original = Store.create_checkpoint

        def spy(store_self, session_id, label=""):
            checkpoint_calls.append(
                {
                    "sessionId": session_id,
                    "label": label,
                    "files_before": [path.exists() for path in self.files],
                }
            )
            return original(store_self, session_id, label)

        events: list[dict] = []
        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "PERMISSION_MODE": "auto",
                "TOOL_CALL_LIMIT": "12",
            },
        ):
            with (
                mock.patch("agent.llm.chat", side_effect=responses),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
                mock.patch.object(Store, "create_checkpoint", new=spy),
            ):
                with self.open_socket("s1") as socket:
                    socket.send_json(
                        protocol.prompt("r1", "s1", "删除这 5 个临时文件")
                    )
                    for _ in range(300):
                        message = socket.receive_json()
                        protocol.validate_server_message(message)
                        if message["type"] == protocol.SERVER_EVENT:
                            events.append(message)
                            if message["name"] == protocol.EVENT_TURN_END:
                                break
                    else:
                        self.fail("未收到 turn.end")

        self.assertTrue(checkpoint_calls, "执行前没有创建自动检查点")
        self.assertTrue(
            all(checkpoint_calls[0]["files_before"]),
            "检查点创建时文件应仍然存在（即快照发生在删除之前）",
        )
        label = checkpoint_calls[0]["label"]
        self.assertTrue(label.startswith(LABEL_PREFIX), label)

        starts = [e for e in events if e["name"] == protocol.EVENT_TOOL_START]
        ends = [e for e in events if e["name"] == protocol.EVENT_TOOL_END]
        turn_end = events[-1]
        self.assertTrue(starts and ends)
        checkpoint = starts[0]["data"]["checkpoint"]
        self.assertTrue(str(checkpoint["label"]).startswith(LABEL_PREFIX))
        checkpoint_id = checkpoint["id"]

        end_result = ends[0]["data"]["result"]
        self.assertEqual(end_result["data"]["checkpoint"]["id"], checkpoint_id)
        self.assertIn("快照", end_result["message"])
        self.assertIn("回滚", end_result["message"])
        self.assertEqual(ends[0]["data"]["checkpoint"]["id"], checkpoint_id)

        for path in self.files:
            self.assertFalse(path.exists(), f"文件应已被删除：{path}")

        response = self.client.get(
            "/api/sessions/s1/checkpoints", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        checkpoints = response.json()["checkpoints"]
        self.assertTrue(checkpoints)
        match = next(item for item in checkpoints if item["id"] == checkpoint_id)
        self.assertTrue(match["label"].startswith(LABEL_PREFIX))
        self.assertEqual(match["label"], label)
        self.assertEqual(turn_end["data"]["status"], "done")


if __name__ == "__main__":
    unittest.main()