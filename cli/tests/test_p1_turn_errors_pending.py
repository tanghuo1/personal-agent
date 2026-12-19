"""P1: 模型失败轮 status=error、断点跨 error/aborted 保留、事件查询上限。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent import llm
from daemon import protocol
from daemon import store as store_module
from daemon.server import create_app
from daemon.store import Store


class DaemonTurnFailureTests(unittest.TestCase):
    """真实 daemon 传输层 + 假 run_agent：只验证 turn.end 与断点语义。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-p1-turn-")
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

    @contextmanager
    def open_socket(self, session_id: str = "s1", last_seq: int = 0):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=last_seq)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    @staticmethod
    def until(socket, kind: str, name: str | None = None) -> dict:
        for _ in range(200):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if (
                message["type"] == protocol.SERVER_RECEIPT
                and message["status"] == protocol.RECEIPT_REJECTED
            ):
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def run_turn(self, request_id: str, text: str, *, last_seq: int = 0) -> dict:
        with self.open_socket("s1", last_seq=last_seq) as socket:
            socket.send_json(protocol.prompt(request_id, "s1", text))
            return self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

    def test_model_unavailable_message_marks_turn_error(self) -> None:
        """llm 兜底文案（网关不可达）不能按 done 交付。"""
        with mock.patch(
            "daemon.runtime.run_agent", return_value=llm.GENERIC_ERROR_MESSAGE
        ):
            end = self.run_turn("r1", "查一下天气")

        self.assertEqual(end["data"]["status"], "error")
        self.assertEqual(end["data"]["error_code"], "model_unavailable")
        self.assertEqual(end["data"]["message"], llm.GENERIC_ERROR_MESSAGE)
        stored = self.app.state.store.list_turns("s1")
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["status"], "error")

    def test_model_timeout_message_gets_timeout_code(self) -> None:
        with mock.patch(
            "daemon.runtime.run_agent", return_value=llm.TIMEOUT_ERROR_MESSAGE
        ):
            end = self.run_turn("r1", "查一下天气")

        self.assertEqual(end["data"]["status"], "error")
        self.assertEqual(end["data"]["error_code"], "model_timeout")

    def test_model_exception_marks_turn_error_with_internal_code(self) -> None:
        with mock.patch(
            "daemon.runtime.run_agent", side_effect=RuntimeError("model exploded")
        ):
            end = self.run_turn("r1", "查一下天气")

        self.assertEqual(end["data"]["status"], "error")
        self.assertEqual(end["data"]["error_code"], "internal")
        self.assertIn("model exploded", end["data"]["message"])

    def test_error_keeps_pending_and_resume_injects_completed_steps(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1")
        pending = {
            "completed": ["read_file src/app.py", "run_shell pytest"],
            "blockedAt": "write_file src/app.py",
            "resumable": True,
            "limit": 4,
            "used": 2,
        }
        store.set_session_pending("s1", pending)

        with mock.patch(
            "daemon.runtime.run_agent", side_effect=RuntimeError("gateway down")
        ):
            end = self.run_turn("r1", "修一下 bug")
        self.assertEqual(end["data"]["status"], "error")
        self.assertEqual(store.get_session_pending("s1"), pending)

        captured: dict[str, str] = {}

        def fake_agent(text: str, **kwargs) -> str:
            captured["text"] = text
            return "好，接着做。"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            resumed = self.run_turn("r2", "继续", last_seq=int(end["seq"]))

        self.assertEqual(resumed["data"]["status"], "done")
        self.assertIn("read_file src/app.py", captured["text"])
        self.assertIn("run_shell pytest", captured["text"])
        self.assertIn("上一轮中断点", captured["text"])
        # 正常完成才清断点。
        self.assertIsNone(store.get_session_pending("s1"))

    def test_abort_keeps_pending(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1")
        pending = {
            "completed": ["read_file src/app.py"],
            "blockedAt": "run_shell pytest",
            "resumable": True,
            "limit": 2,
            "used": 1,
        }
        store.set_session_pending("s1", pending)

        def fake_agent(text: str, **kwargs) -> str:
            callbacks = kwargs["callbacks"]
            # 用协议事件证明任务已真正进入 run_agent，不再用固定 1 秒等待。
            callbacks.fire_chunk("working")
            active = self.app.state.runtime._active["s1"]
            while not active.cancel.is_set():
                callbacks.fire_first_content(0.0)
                threading.Event().wait(0.005)
            return ""

        with self.open_socket("s1") as socket:
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                socket.send_json(protocol.prompt("r1", "s1", "长任务"))
                self.until(
                    socket, protocol.SERVER_EVENT, protocol.EVENT_ASSISTANT_DELTA
                )
                socket.send_json(protocol.abort("r1", "s1"))
                end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

        self.assertEqual(end["data"]["status"], "aborted")
        self.assertEqual(store.get_session_pending("s1"), pending)

    def test_done_clears_pending(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1")
        store.set_session_pending(
            "s1", {"completed": ["done step"], "blockedAt": "next", "resumable": True}
        )

        with mock.patch("daemon.runtime.run_agent", return_value="全部完成。"):
            end = self.run_turn("r1", "做完它")

        self.assertEqual(end["data"]["status"], "done")
        self.assertIsNone(store.get_session_pending("s1"))


class StoreEventLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-p1-events-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.store.upsert_session("s1")
        for index in range(5):
            self.store.append_event(
                "s1",
                protocol.event(
                    0,
                    "turn-1",
                    protocol.EVENT_ASSISTANT_DELTA,
                    {"text": f"chunk-{index}"},
                    session_id="s1",
                ),
            )

    def test_default_stays_unbounded_and_ascending(self) -> None:
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1")],
            [1, 2, 3, 4, 5],
        )
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1", 2)],
            [3, 4, 5],
        )

    def test_limit_returns_latest_rows_in_ascending_order(self) -> None:
        events = self.store.list_events("s1", limit=2)
        self.assertEqual([event["seq"] for event in events], [4, 5])
        self.assertEqual([event["data"]["text"] for event in events], ["chunk-3", "chunk-4"])
        # after_seq 先过滤，再从剩余事件里取最新 limit 条。
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1", 1, limit=2)],
            [4, 5],
        )
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1", 3, limit=2)],
            [4, 5],
        )
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1", limit=10)],
            [1, 2, 3, 4, 5],
        )

    def test_limit_zero_returns_empty(self) -> None:
        self.assertEqual(self.store.list_events("s1", limit=0), [])

    def test_module_level_wrapper_forwards_limit(self) -> None:
        events = store_module.list_events(self.store, "s1", limit=2)
        self.assertEqual([event["seq"] for event in events], [4, 5])


if __name__ == "__main__":
    unittest.main()