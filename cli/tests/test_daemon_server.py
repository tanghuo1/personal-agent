"""Fast, in-process WebSocket tests for the desktop daemon."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from daemon import protocol
from daemon.server import create_app, serve


class DaemonServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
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
        for _ in range(100):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if message["type"] == protocol.SERVER_RECEIPT and message["status"] == protocol.RECEIPT_REJECTED:
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def test_hello_token_snapshot_and_files(self) -> None:
        self.assertEqual(
            (self.data_dir / "daemon" / "token").read_text(encoding="utf-8").strip(),
            self.token,
        )
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello("wrong"))
            response = socket.receive_json()
            self.assertEqual(response["code"], protocol.ERROR_BAD_TOKEN)
            with self.assertRaises(WebSocketDisconnect):
                socket.receive_json()
        with self.open_socket("fresh") as socket:
            self.assertTrue(socket)
        # The handshake never creates a session: a client that only connects
        # must not leave a phantom session behind.
        self.assertIsNone(self.app.state.store.get_session("fresh"))
        self.assertEqual(self.app.state.events.last_seq("fresh"), 0)

    def test_http_ui_and_placeholder(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("daemon is running", response.text)
        web_dir = self.data_dir / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<h1>Desktop UI</h1>", encoding="utf-8")
        app = create_app({"data_dir": self.data_dir / "other", "web_dir": web_dir})
        with TestClient(app) as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Desktop UI", response.text)

    def test_first_frame_must_be_hello(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.prompt("r1", "s1", "hello"))
            self.assertEqual(socket.receive_json()["code"], protocol.ERROR_BAD_MESSAGE)

    def test_prompt_streams_callbacks_and_persists_context(self) -> None:
        captured = {}

        def fake_agent(text, **kwargs):
            captured.update(kwargs)
            callbacks = kwargs["callbacks"]
            callbacks.fire_first_content(time.perf_counter())
            callbacks.fire_reasoning("think")
            callbacks.fire_chunk("你")
            callbacks.fire_chunk("好")
            callbacks.fire_tool_state("read_text_file", "requested")
            kwargs["tool_observer"]("tool_start", {"name": "read_text_file", "params": {"path": "x"}})
            kwargs["tool_observer"]("tool_end", {"name": "read_text_file", "result": {"ok": True}})
            return "你好"

        with (
            mock.patch("daemon.runtime.run_agent", side_effect=fake_agent),
            mock.patch("daemon.runtime.get_last_usage", return_value={"input": 3, "output": 2, "total": 5}),
            self.open_socket("s1") as socket,
        ):
            socket.send_json(protocol.prompt("r1", "s1", "hello", permission="readonly"))
            receipt = self.until(socket, protocol.SERVER_RECEIPT)
            self.assertEqual(receipt["status"], protocol.RECEIPT_ACCEPTED)
            self.assertEqual(receipt["sessionId"], "s1")
            expected = [
                protocol.EVENT_TURN_START,
                protocol.EVENT_REASONING_DELTA,
                protocol.EVENT_ASSISTANT_DELTA,
                protocol.EVENT_ASSISTANT_DELTA,
                protocol.EVENT_TOOL_REQUESTED,
                protocol.EVENT_TOOL_START,
                protocol.EVENT_TOOL_END,
                protocol.EVENT_ASSISTANT_DONE,
                protocol.EVENT_USAGE,
                protocol.EVENT_TURN_END,
            ]
            events = []
            for _ in expected:
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_EVENT)
                events.append(message)
            self.assertEqual([event["name"] for event in events], expected)
            self.assertEqual([event["seq"] for event in events], list(range(1, 11)))
            self.assertEqual(events[-1]["data"]["status"], "done")
            self.assertEqual(events[-2]["data"]["total"], 5)
        context = captured["context"]
        self.assertEqual(context.session_id, "s1")
        self.assertEqual(context.permission_mode, "readonly")
        self.assertEqual(
            Path(context.history_file).resolve(),
            (self.data_dir / "sessions" / "s1" / "history.json").resolve(),
        )
        self.assertIsNotNone(captured["approval_handler"])

    def test_replay_after_sequence_and_multiple_subscribers(self) -> None:
        def fake_agent(text, **kwargs):
            kwargs["callbacks"].fire_chunk(text.upper())
            return text.upper()

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            with self.open_socket("s1") as first:
                first.send_json(protocol.prompt("r1", "s1", "one"))
                self.until(first, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)
                # session.updated is published after turn.end; wait for it so the
                # replay assertion sees a stable tail.
                self.until(first, protocol.SERVER_EVENT, protocol.EVENT_SESSION_UPDATED)
            last_seq = self.app.state.events.last_seq("s1")
            self.assertGreater(last_seq, 1)
            with self.open_socket("s1", last_seq=last_seq - 1) as replay:
                event = replay.receive_json()
                self.assertEqual(event["seq"], last_seq)
                # turn.end is followed by the session summary event.
                self.assertEqual(event["name"], protocol.EVENT_SESSION_UPDATED)
                self.assertEqual(event["data"]["id"], "s1")
            with self.open_socket("s1") as first, self.open_socket("s1") as second:
                first.send_json(protocol.prompt("r2", "s1", "two"))
                end = self.until(first, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)
                mirrored = self.until(second, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)
                self.assertEqual(mirrored["seq"], end["seq"])

    def test_approval_allow_deny_and_timeout(self) -> None:
        def fake_agent(text, **kwargs):
            return kwargs["approval_handler"]("run_shell", {"command": text}, {"message": "confirm"})

        for decision in (protocol.APPROVAL_ALLOW_ONCE, protocol.APPROVAL_ALLOW_ALWAYS, protocol.APPROVAL_DENY):
            effective = protocol.effective_approval_decision(decision)
            with self.subTest(decision=decision), mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket(f"s-{decision}") as socket:
                    socket.send_json(protocol.prompt("r1", f"s-{decision}", "echo"))
                    request = self.until(socket, protocol.SERVER_APPROVAL_REQUEST)
                    self.assertEqual(request["tool"], "run_shell")
                    socket.send_json(protocol.approval_response(request["id"], decision))
                    resolved = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_APPROVAL_RESOLVED)
                    # allow_always is accepted on the wire but downgraded.
                    self.assertEqual(resolved["data"]["decision"], effective)
                    self.assertFalse(resolved["data"]["remembered"])
                    end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)
                    self.assertEqual(end["data"]["reply"], effective)
                    self.assertEqual(
                        self.app.state.store.get_approval(request["id"])["decision"],
                        effective,
                    )
        approvals = self.app.state.runtime.approvals
        original_wait = approvals.wait
        wait_calls: list[tuple[float, float]] = []

        def recording_wait(approval_id: str, timeout: float = 60.0) -> str:
            began = time.monotonic()
            decision = original_wait(approval_id, timeout)
            wait_calls.append((timeout, time.monotonic() - began))
            return decision

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent), mock.patch.object(
            approvals, "wait", new=recording_wait
        ):
            with self.open_socket("timeout") as socket:
                e2e_started = time.monotonic()
                socket.send_json(protocol.prompt("r1", "timeout", "echo"))
                request = self.until(socket, protocol.SERVER_APPROVAL_REQUEST)
                resolved = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_APPROVAL_RESOLVED)
                self.assertEqual(resolved["data"]["decision"], protocol.APPROVAL_DENY)
                # B3：端到端上限只防卡死（宽松 5 秒），不替代上面 wait 本身的 0.5 秒预算。
                e2e_elapsed = time.monotonic() - e2e_started
                self.assertLess(
                    e2e_elapsed, 5.0, f"审批超时端到端耗时 {e2e_elapsed:.2f}s（上限 5s）"
                )
                # 计时只算 ApprovalRegistry.wait 本身：0.3s 超时之外，resolve_approval /
                # events.publish 的 sqlite 提交和 websocket 投递延迟都不该算进超时预算
                # （CI 慢盘/资源紧张时曾把 0.5s 预算吃光）。
                self.assertEqual(len(wait_calls), 1)
                timeout_used, wait_elapsed = wait_calls[0]
                self.assertEqual(timeout_used, 0.3)
                self.assertLess(wait_elapsed, 0.5)
                self.assertEqual(
                    self.app.state.store.get_approval(request["id"])["decision"],
                    protocol.APPROVAL_DENY,
                )

    def test_abort_stops_callback_loop_and_emits_turn_end(self) -> None:
        entered = threading.Event()

        def fake_agent(text, **kwargs):
            entered.set()
            while True:
                kwargs["callbacks"].fire_first_content(time.perf_counter())
                active = self.app.state.runtime._active["s1"]
                if active.cancel.is_set():
                    return ""
                time.sleep(0.005)

        with self.open_socket("s1") as socket:
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                socket.send_json(protocol.prompt("r1", "s1", "long"))
                self.assertTrue(entered.wait(1))
                started = time.monotonic()
                socket.send_json(protocol.abort("r1", "s1"))
                end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)
                elapsed = time.monotonic() - started
                self.assertEqual(end["data"]["status"], "aborted")
                self.assertLess(elapsed, 0.3)
                self.assertEqual(self.app.state.store.active_turn("s1"), None)

    def test_loopback_guard(self) -> None:
        with self.assertRaises(ValueError):
            serve(host="0.0.0.0", data_dir=self.data_dir)


if __name__ == "__main__":
    unittest.main()
