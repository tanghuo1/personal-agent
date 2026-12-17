"""阶段 E · F7：崩溃后断点续做。

先红后绿：恢复 running 轮次时生成 sessions.pending 断点与通知；说「继续」
注入断点上下文；未返回的高危工具续做时必须重新审批。
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from daemon import notifications  # noqa: E402
from daemon import protocol  # noqa: E402
from daemon.server import Daemon, DaemonConfig, create_app  # noqa: E402
from daemon.store import STATUS_OUTCOME_UNKNOWN, Store  # noqa: E402


UNCERTAIN_NOTE = "该步结果未知，继续前先核实"


def _tool_start(
    store: Store,
    session_id: str,
    turn_id: str,
    tool: str,
    params: dict,
    call_id: str,
) -> None:
    store.append_event(
        session_id,
        protocol.event(
            0,
            turn_id,
            protocol.EVENT_TOOL_START,
            {"name": tool, "params": params, "callId": call_id},
            session_id=session_id,
        ),
    )


def _tool_end(
    store: Store,
    session_id: str,
    turn_id: str,
    tool: str,
    result: dict,
    call_id: str,
) -> None:
    ok = bool(result.get("ok"))
    store.append_event(
        session_id,
        protocol.event(
            0,
            turn_id,
            protocol.EVENT_TOOL_END,
            {
                "name": tool,
                "result": result,
                "ok": ok,
                **({"error": str(result.get("message") or "")} if not ok else {}),
                "callId": call_id,
            },
            session_id=session_id,
        ),
    )


class _F7Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f7-crash-resume-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = {
            "DATA_DIR": str(self.data_dir),
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "NO_COLOR": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed_crashed_turn(self) -> tuple[Store, str]:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        turn = store.create_turn("s1", "r1", "读 README 然后构建")
        turn_id = str(turn["id"])
        # 已成功返回的工具调用
        _tool_start(store, "s1", turn_id, "read_text_file", {"path": "README.md"}, "c1")
        _tool_end(
            store,
            "s1",
            turn_id,
            "read_text_file",
            {"ok": True, "data": {"content": "hello"}, "message": "ok"},
            "c1",
        )
        # 已开始但没有返回的高危工具调用（execute）
        _tool_start(
            store,
            "s1",
            turn_id,
            "run_shell",
            {"command": "python build.py"},
            "c2",
        )
        return store, turn_id


class CrashRecoveryCheckpointTests(_F7Case):
    def test_daemon_restart_builds_checkpoint_and_notification(self) -> None:
        store, turn_id = self._seed_crashed_turn()

        daemon = Daemon(DaemonConfig(data_dir=self.data_dir))
        self.addCleanup(daemon.close)

        self.assertEqual(daemon.recovered_turns, 1)
        row = store.get_turn(turn_id)
        assert row is not None
        self.assertEqual(row["status"], STATUS_OUTCOME_UNKNOWN)

        pending = daemon.store.get_session_pending("s1")
        self.assertIsNotNone(pending)
        assert pending is not None
        completed = pending.get("completed") or []
        self.assertTrue(completed, pending)
        self.assertTrue(
            any("README.md" in str(item) for item in completed), completed
        )
        blocked = str(pending.get("blockedAt") or "")
        self.assertIn("run_shell", blocked)
        self.assertIn("python build.py", blocked)
        self.assertTrue(pending.get("uncertain"), pending)
        self.assertIn(UNCERTAIN_NOTE, str(pending.get("note") or ""))
        self.assertIn("run_shell", pending.get("requiresApproval") or [])
        self.assertIn(UNCERTAIN_NOTE, str(pending))

        rows = notifications.list_notifications()
        related = [item for item in rows if item.get("session_id") == "s1"]
        self.assertTrue(related, rows)
        self.assertTrue(
            any(
                "上次中断在" in item["body"]
                and "继续" in item["body"]
                and "run_shell" in item["body"]
                for item in related
            ),
            related,
        )

    def test_existing_store_recovery_writes_pending(self) -> None:
        store, _turn_id = self._seed_crashed_turn()
        self.assertEqual(store.recover_running_turns(), 1)
        pending = store.get_session_pending("s1")
        assert pending is not None
        self.assertIn("run_shell", str(pending.get("blockedAt")))
        self.assertIn(UNCERTAIN_NOTE, str(pending))


class ResumeContextTests(_F7Case):
    def _start_app(self) -> None:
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

    @contextmanager
    def open_socket(self, session_id: str = "s1", last_seq: int = 0):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=last_seq)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    def _run_turn(self, request_id: str, text: str, *, last_seq: int = 0) -> dict:
        with self.open_socket("s1", last_seq=last_seq) as socket:
            socket.send_json(protocol.prompt(request_id, "s1", text))
            for _ in range(300):
                message = socket.receive_json()
                protocol.validate_server_message(message)
                if (
                    message["type"] == protocol.SERVER_EVENT
                    and message.get("name") == protocol.EVENT_TURN_END
                ):
                    return message
        raise AssertionError("Did not receive turn.end")

    def test_resume_injects_checkpoint_and_forces_reapproval(self) -> None:
        # 在 daemon 启动之前写入 running 轮次，模拟上一次进程崩溃。
        self._seed_crashed_turn()
        self._start_app()
        self.assertEqual(self.app.state.daemon.recovered_turns, 1)

        captured: dict = {}

        def fake_agent(text: str, **kwargs) -> str:
            captured["text"] = text
            captured["kwargs"] = kwargs
            return "已接着做完。"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            end = self._run_turn("r2", "继续")

        self.assertEqual(end["data"]["status"], "done")
        injected = captured["text"]
        self.assertIn("README.md", injected)
        self.assertIn("run_shell", injected)
        self.assertIn("python build.py", injected)
        self.assertIn(UNCERTAIN_NOTE, injected)
        self.assertIn("上一轮中断点", injected)
        self.assertIn(
            "run_shell",
            captured["kwargs"].get("force_approval_tools") or [],
        )


class ForcedReapprovalCoreTests(unittest.TestCase):
    def _execute(self, *, decision, force: bool):
        executed: list[dict] = []
        asked: list[str] = []

        def tool_handler(params: dict) -> dict:
            executed.append(dict(params))
            return {"ok": True, "data": {}, "message": "done"}

        def approval_handler(name, params, denial):
            del params, denial
            asked.append(name)
            return decision

        kwargs = {"approval_handler": approval_handler, "permission_mode": "auto"}
        if force:
            kwargs["force_approval_tools"] = ["run_shell"]
        with (
            mock.patch.object(agent.graph, "_resolve_handler", return_value=tool_handler),
            mock.patch.object(agent.graph, "_validate_tool_params", return_value=[]),
        ):
            result = agent.graph._execute_tool(
                "run_shell", {"command": "echo hi"}, **kwargs
            )
        return result, executed, asked

    def test_high_risk_tool_requires_fresh_approval(self) -> None:
        result, executed, asked = self._execute(decision="allow_once", force=True)
        self.assertTrue(result.get("ok"))
        self.assertEqual(asked, ["run_shell"])
        self.assertEqual(len(executed), 1)

    def test_high_risk_tool_denied_when_not_approved(self) -> None:
        result, executed, asked = self._execute(decision="deny", force=True)
        self.assertFalse(result.get("ok"))
        self.assertEqual(asked, ["run_shell"])
        self.assertEqual(executed, [])

    def test_without_force_auto_mode_does_not_ask(self) -> None:
        result, executed, asked = self._execute(decision="allow_once", force=False)
        self.assertTrue(result.get("ok"))
        self.assertEqual(asked, [])
        self.assertEqual(len(executed), 1)


if __name__ == "__main__":
    unittest.main()
