"""F8 long-session performance: GET /api/sessions/{id} first screen.

A 500-turn session (with tool calls, ~4000 events) must load its recent 50
turns in under 2 seconds and with under 200 MB of additional memory. CI gets
a 3x time allowance so a slow runner does not turn the check flaky.

Also covers the pagination contract: ``before_seq`` / ``limit`` defaults,
older pages, and invalid parameters.
"""

from __future__ import annotations

import gc
import json
import os
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from daemon.server import create_app

TURNS = 500
DEFAULT_LIMIT = 50
EVENTS_PER_TURN = 8
FIRST_SCREEN_TIME_LIMIT_SECONDS = 2.0
CI_TIME_MULTIPLIER = 3
MEMORY_DELTA_LIMIT_MB = 200.0


def _is_ci() -> bool:
    raw = os.environ.get("CI", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _time_limit_seconds() -> float:
    if _is_ci():
        return FIRST_SCREEN_TIME_LIMIT_SECONDS * CI_TIME_MULTIPLIER
    return FIRST_SCREEN_TIME_LIMIT_SECONDS


class LongSessionPerfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {"data_dir": data_dir, "web_dir": data_dir / "missing-web"}
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.store = self.app.state.store
        self.headers = {"X-PA-Token": self.daemon.token}
        self.session_id = "perf-session"
        self._seed_long_session()

    def _seed_long_session(self) -> None:
        """Seed 500 turns with tool calls directly in one transaction.

        Only the read path is under test; batching the fixture keeps the test
        fast while producing the same rows ``append_event`` would store.
        """
        self.store.upsert_session(
            self.session_id, model="test/model", title="长会话性能测试"
        )
        now = 1_700_000_000.0
        with self.store._write_lock, self.store._connection() as connection:  # noqa: SLF001
            turn_rows = []
            event_rows = []
            seq = 0
            for index in range(TURNS):
                number = index + 1
                turn_id = f"turn-{number}"
                started_at = now + index
                prompt = f"第 {number} 轮提问"
                reply = f"第 {number} 轮回复"
                turn_rows.append(
                    (
                        turn_id,
                        self.session_id,
                        f"req-{number}",
                        None,
                        "done",
                        prompt,
                        reply,
                        None,
                        started_at,
                        started_at + 1.0,
                        2,
                        None,
                        0,
                    )
                )
                events = [
                    (
                        "turn.start",
                        {"text": prompt, "requestId": f"req-{number}", "mode": "normal"},
                    ),
                    (
                        "tool.requested",
                        {
                            "name": "read_file",
                            "params": {"path": f"notes/{number}.txt"},
                            "callId": f"call-{number}-a",
                        },
                    ),
                    (
                        "tool.start",
                        {
                            "name": "read_file",
                            "params": {"path": f"notes/{number}.txt"},
                            "callId": f"call-{number}-a",
                        },
                    ),
                    (
                        "tool.end",
                        {
                            "name": "read_file",
                            "callId": f"call-{number}-a",
                            "ok": True,
                            "result": {"content": "x" * 200, "turn": number},
                        },
                    ),
                    (
                        "tool.start",
                        {
                            "name": "run_shell",
                            "params": {"command": f"echo {number}"},
                            "callId": f"call-{number}-b",
                        },
                    ),
                    (
                        "tool.end",
                        {
                            "name": "run_shell",
                            "callId": f"call-{number}-b",
                            "ok": True,
                            "result": {"stdout": f"{number}"},
                        },
                    ),
                    ("assistant.delta", {"text": reply}),
                    (
                        "turn.end",
                        {"status": "done", "reply": reply, "request_id": f"req-{number}"},
                    ),
                ]
                self.assertEqual(len(events), EVENTS_PER_TURN)
                for name, data in events:
                    seq += 1
                    event_rows.append(
                        (
                            self.session_id,
                            seq,
                            turn_id,
                            name,
                            started_at + seq * 0.0001,
                            json.dumps(data, ensure_ascii=False),
                        )
                    )
            connection.executemany(
                """
                INSERT INTO turns(
                    id, session_id, request_id, request_fingerprint, status,
                    prompt, reply, error, started_at, finished_at, tool_calls,
                    tool_budget, budget_exhausted
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                turn_rows,
            )
            connection.executemany(
                """
                INSERT INTO events(session_id, seq, turn_id, name, ts, data)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                event_rows,
            )

    def _get(self, url: str):
        return self.client.get(url, headers=self.headers)

    def test_first_screen_is_fast_and_bounded(self) -> None:
        url = f"/api/sessions/{self.session_id}?limit={DEFAULT_LIMIT}"
        gc.collect()
        tracemalloc.start()
        try:
            baseline, _ = tracemalloc.get_traced_memory()
            started = time.perf_counter()
            response = self._get(url)
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        memory_delta_mb = (peak - baseline) / (1024 * 1024)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["session"]["id"], self.session_id)
        self.assertEqual(body["lastSeq"], TURNS * EVENTS_PER_TURN)
        # First screen: recent 50 turns only, never the whole 500-turn log.
        self.assertEqual(len(body["turns"]), DEFAULT_LIMIT)
        self.assertEqual(
            len(body["events"]), DEFAULT_LIMIT * EVENTS_PER_TURN
        )
        expected_first_turn = TURNS - DEFAULT_LIMIT + 1
        self.assertEqual(body["turns"][0]["id"], f"turn-{TURNS}")
        self.assertEqual(body["turns"][-1]["id"], f"turn-{expected_first_turn}")
        self.assertEqual(
            body["oldestSeq"],
            (expected_first_turn - 1) * EVENTS_PER_TURN + 1,
        )
        self.assertEqual(body["newestSeq"], TURNS * EVENTS_PER_TURN)
        self.assertTrue(body["hasMore"])
        self.assertEqual(body["events"][0]["seq"], body["oldestSeq"])
        self.assertEqual(
            body["events"][-1]["seq"], TURNS * EVENTS_PER_TURN
        )

        limit_seconds = _time_limit_seconds()
        self.assertLess(
            elapsed,
            limit_seconds,
            f"GET first screen took {elapsed:.3f}s (limit {limit_seconds:.1f}s)",
        )
        self.assertLess(
            memory_delta_mb,
            MEMORY_DELTA_LIMIT_MB,
            f"GET first screen allocated {memory_delta_mb:.1f} MB "
            f"(limit {MEMORY_DELTA_LIMIT_MB:.0f} MB)",
        )

    def test_default_without_params_returns_recent_50_turns(self) -> None:
        response = self._get(f"/api/sessions/{self.session_id}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body["turns"]), DEFAULT_LIMIT)
        self.assertEqual(len(body["events"]), DEFAULT_LIMIT * EVENTS_PER_TURN)
        self.assertTrue(body["hasMore"])

    def test_before_seq_walks_backwards_through_all_turns(self) -> None:
        seen_turn_ids: list[str] = []
        before_seq: int | None = None
        pages = 0
        while True:
            suffix = f"&before_seq={before_seq}" if before_seq is not None else ""
            response = self._get(f"/api/sessions/{self.session_id}?limit=120{suffix}")
            self.assertEqual(response.status_code, 200)
            body = response.json()
            pages += 1
            page_turn_ids = [turn["id"] for turn in body["turns"]]
            self.assertTrue(page_turn_ids)
            seen_turn_ids.extend(page_turn_ids)
            # Events are ascending and strictly older than the cursor.
            seqs = [event["seq"] for event in body["events"]]
            self.assertEqual(seqs, sorted(seqs))
            if before_seq is not None:
                self.assertLess(seqs[-1], before_seq)
            self.assertFalse(body["hasMore"] and not body["events"])
            if not body["hasMore"]:
                self.assertEqual(len(page_turn_ids) <= 120, True)
                break
            before_seq = body["oldestSeq"]
            self.assertIsNotNone(before_seq)
            self.assertGreater(before_seq, 1)

        self.assertEqual(len(seen_turn_ids), TURNS)
        self.assertEqual(len(set(seen_turn_ids)), TURNS)
        self.assertEqual(seen_turn_ids[0], f"turn-{TURNS}")
        self.assertEqual(seen_turn_ids[-1], "turn-1")
        self.assertEqual(pages, 5)  # 120 * 4 + 20

    def test_unknown_session_is_404(self) -> None:
        response = self._get("/api/sessions/missing-session")
        self.assertEqual(response.status_code, 404)

    def test_invalid_parameters_are_rejected(self) -> None:
        for query in ("limit=0", "limit=-1", "limit=abc", "before_seq=abc", "before_seq=-5"):
            with self.subTest(query=query):
                response = self._get(
                    f"/api/sessions/{self.session_id}?{query}"
                )
                self.assertEqual(response.status_code, 400, response.text)

    def test_limit_is_clamped_to_maximum(self) -> None:
        response = self._get(f"/api/sessions/{self.session_id}?limit=9999")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertLessEqual(len(body["turns"]), 200)
        self.assertEqual(len(body["turns"]), 200)

    def test_requires_token(self) -> None:
        response = self.client.get(f"/api/sessions/{self.session_id}")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
