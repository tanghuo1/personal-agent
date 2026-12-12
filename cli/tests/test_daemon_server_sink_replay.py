"""Transport hardening: critical-event fallback and bounded replay.

Covers the P1 changes in ``daemon/server.py`` only:
- a failing event sink must not silently drop turn.end / approval.request / error;
- subscriptions replay at most ``MAX_REPLAY_EVENTS`` events and report the cut
  through ``snapshot.truncatedBeforeSeq``.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import (
    MAX_REPLAY_EVENTS,
    Connection,
    _SessionStream,
    create_app,
)


class _FakeWebSocket:
    """Minimal transport: records what the writer would put on the wire."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


class CriticalFallbackTest(unittest.IsolatedAsyncioTestCase):
    """A raising sink must still deliver critical events to the client."""

    async def _open_connection(self, sink_raises: bool = True):
        websocket = _FakeWebSocket()
        connection = Connection(SimpleNamespace(), websocket)  # type: ignore[arg-type]
        if sink_raises:

            def broken_sink(event: dict) -> None:
                raise RuntimeError("sink down")

            connection._emit_event = broken_sink  # type: ignore[method-assign]
        stream = _SessionStream(
            connection._emit_event, fallback=connection._emit_critical_fallback
        )
        stream.release(0)
        writer = asyncio.create_task(connection.writer())
        return connection, stream, writer, websocket

    async def _drain(self, connection, writer, websocket) -> list[dict]:
        await asyncio.sleep(0.05)
        connection.outgoing.put_nowait(None)
        await asyncio.wait_for(writer, timeout=1)
        return [json.loads(text) for text in websocket.sent]

    async def test_turn_end_reaches_writer_queue_when_sink_raises(self) -> None:
        connection, stream, writer, websocket = await self._open_connection()
        event = protocol.event(
            7,
            "turn-1",
            protocol.EVENT_TURN_END,
            {"status": "done", "reply": "x"},
            session_id="s1",
        )
        with self.assertLogs("daemon.server", level="WARNING"):
            stream.offer(event)
        received = await self._drain(connection, writer, websocket)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["type"], protocol.SERVER_EVENT)
        self.assertEqual(received[0]["name"], protocol.EVENT_TURN_END)
        self.assertEqual(received[0]["sessionId"], "s1")
        self.assertEqual(received[0]["seq"], 7)
        self.assertEqual(received[0]["data"], {"status": "done"})

    async def test_approval_request_fallback_builds_reviewable_frame(self) -> None:
        connection, stream, writer, websocket = await self._open_connection()
        event = protocol.event(
            8,
            "turn-1",
            protocol.EVENT_APPROVAL_REQUEST,
            {
                "id": "approval-1",
                "tool": "run_shell",
                "params": {"command": "dir"},
                "risk": "high",
            },
            session_id="s1",
        )
        with self.assertLogs("daemon.server", level="WARNING"):
            stream.offer(event)
        received = await self._drain(connection, writer, websocket)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["type"], protocol.SERVER_APPROVAL_REQUEST)
        self.assertEqual(received[0]["id"], "approval-1")
        self.assertEqual(received[0]["tool"], "run_shell")
        self.assertEqual(received[0]["sessionId"], "s1")

    async def test_error_event_fallback_carries_readable_message(self) -> None:
        connection, stream, writer, websocket = await self._open_connection()
        event = protocol.event(
            9,
            "turn-1",
            protocol.EVENT_ERROR,
            {"message": "boom"},
            session_id="s1",
        )
        with self.assertLogs("daemon.server", level="WARNING"):
            stream.offer(event)
        received = await self._drain(connection, writer, websocket)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["name"], protocol.EVENT_ERROR)
        self.assertEqual(received[0]["data"]["message"], "boom")

    async def test_non_critical_event_does_not_use_fallback(self) -> None:
        connection, stream, writer, websocket = await self._open_connection()
        event = protocol.event(
            10,
            "turn-1",
            protocol.EVENT_ASSISTANT_DELTA,
            {"text": "chunk"},
            session_id="s1",
        )
        with self.assertLogs("daemon.server", level="WARNING"):
            stream.offer(event)
        received = await self._drain(connection, writer, websocket)
        self.assertEqual(received, [])

    async def test_fallback_failure_is_logged_at_error_level(self) -> None:
        def broken_fallback(event: dict) -> None:
            raise RuntimeError("queue closed")

        stream = _SessionStream(
            lambda event: (_ for _ in ()).throw(RuntimeError("sink down")),
            fallback=broken_fallback,
        )
        stream.release(0)
        event = protocol.event(
            11, "turn-1", protocol.EVENT_TURN_END, {"status": "done"}, session_id="s1"
        )
        with self.assertLogs("daemon.server", level="WARNING") as captured:
            stream.offer(event)
        levels = [record.levelname for record in captured.records]
        self.assertIn("WARNING", levels)
        self.assertIn("ERROR", levels)


class BoundedReplayTest(unittest.TestCase):
    """``subscribe`` must never push an unbounded event history."""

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

    def _seed_events(self, session_id: str, count: int) -> int:
        """Bulk-insert ``count`` contiguous events; returns the last seq."""
        store = self.app.state.store
        store.upsert_session(session_id, model="m1")
        rows = [
            (
                session_id,
                seq,
                f"t{seq}",
                protocol.EVENT_ASSISTANT_DELTA,
                float(seq),
                json.dumps({"text": f"chunk-{seq}"}),
            )
            for seq in range(1, count + 1)
        ]
        with store._connection() as connection:  # noqa: SLF001 - test seeding
            connection.executemany(
                """
                INSERT INTO events(session_id, seq, turn_id, name, ts, data)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return count

    def _subscribe(self, session_id: str, after_seq: int):
        socket = self.client.websocket_connect("/ws").__enter__()
        self.addCleanup(socket.__exit__, None, None, None)
        socket.send_json(protocol.hello(self.token))
        self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
        socket.send_json(protocol.subscribe(session_id, after_seq))
        snapshot = socket.receive_json()
        self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
        return socket, snapshot

    def test_large_session_replays_only_the_newest_window(self) -> None:
        total = MAX_REPLAY_EVENTS + 500  # 2500 by default
        self._seed_events("s1", total)
        socket, snapshot = self._subscribe("s1", 0)

        # Semantics pinned: the replay starts at seq 501 (= total - limit + 1),
        # and ``truncatedBeforeSeq`` is that first replayed seq. Every event
        # with a smaller seq was omitted from this replay.
        first_expected = total - MAX_REPLAY_EVENTS + 1
        self.assertEqual(snapshot["truncatedBeforeSeq"], first_expected)
        self.assertEqual(snapshot["lastSeq"], total)

        replayed = [socket.receive_json() for _ in range(MAX_REPLAY_EVENTS)]
        self.assertTrue(all(item["type"] == protocol.SERVER_EVENT for item in replayed))
        self.assertEqual(replayed[0]["seq"], first_expected)
        self.assertEqual(replayed[-1]["seq"], total)

    def test_cursor_window_that_fits_has_no_truncation_field(self) -> None:
        total = self._seed_events("s1", 3)
        socket, snapshot = self._subscribe("s1", 0)

        self.assertNotIn("truncatedBeforeSeq", snapshot)
        self.assertEqual(snapshot["lastSeq"], total)
        replayed = [socket.receive_json() for _ in range(total)]
        self.assertEqual([item["seq"] for item in replayed], [1, 2, 3])

    def test_resume_cursor_at_the_tail_is_not_truncated(self) -> None:
        total = self._seed_events("s1", 5)
        socket, snapshot = self._subscribe("s1", total - 2)

        self.assertNotIn("truncatedBeforeSeq", snapshot)
        replayed = [socket.receive_json() for _ in range(2)]
        self.assertEqual([item["seq"] for item in replayed], [total - 1, total])

    def test_truncation_only_when_older_events_are_actually_skipped(self) -> None:
        # Exactly MAX events and the cursor is at the start: nothing was cut.
        total = MAX_REPLAY_EVENTS
        self._seed_events("s1", total)
        socket, snapshot = self._subscribe("s1", 0)

        self.assertNotIn("truncatedBeforeSeq", snapshot)
        first = socket.receive_json()
        self.assertEqual(first["seq"], 1)


if __name__ == "__main__":
    unittest.main()
