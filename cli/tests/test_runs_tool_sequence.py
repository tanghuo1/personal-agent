"""``/api/runs`` tool sequences: batch store query behaviour.

Covers ordering, empty turns, multi-turn batching (one connection), malformed
event JSON, and unknown turn ids. The HTTP endpoint is exercised separately
with a real daemon and curl.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from daemon.store import Store


class ToolSequenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        self.store.upsert_session("s1", model="m1")

    def _turn(
        self,
        turn_id: str,
        tools: list[str],
        *,
        raw_event_data: str | None = None,
    ) -> None:
        self.store.create_turn(
            "s1", f"req-{turn_id}", text=f"prompt {turn_id}", turn_id=turn_id
        )
        for name in tools:
            self.store.append_event(
                "s1",
                {
                    "type": "event",
                    "turnId": turn_id,
                    "name": "tool_start",
                    "ts": 1.0,
                    "data": {"name": name, "params": {"secret": "must-not-leak"}},
                },
            )
        if raw_event_data is not None:
            with self.store._connection() as connection:  # noqa: SLF001 - test seeding
                seq = connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM events "
                    "WHERE session_id = ?",
                    ("s1",),
                ).fetchone()["seq"]
                connection.execute(
                    "INSERT INTO events(session_id, seq, turn_id, name, ts, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("s1", int(seq), turn_id, "tool_start", 2.0, raw_event_data),
                )
        self.store.finish_turn(turn_id, "done")

    def test_multiple_tools_in_one_turn_preserve_order(self) -> None:
        self._turn("t1", ["read_file", "run_shell", "write_file"])

        mapping = self.store.list_tool_names_by_turns("s1", ["t1"])

        # Only names, in tool_start seq order; params never leak.
        self.assertEqual(mapping, {"t1": ["read_file", "run_shell", "write_file"]})

    def test_turn_without_tools_has_empty_list(self) -> None:
        self._turn("t1", [])

        mapping = self.store.list_tool_names_by_turns("s1", ["t1"])

        self.assertEqual(mapping, {"t1": []})

    def test_multi_turn_batch_uses_one_connection(self) -> None:
        self._turn("t1", ["read_file"])
        self._turn("t2", ["run_shell", "write_file"])
        calls: list[int] = []
        real_connection = self.store._connection  # noqa: SLF001 - test wrap

        @contextmanager
        def counting_connection():
            calls.append(1)
            with real_connection() as connection:
                yield connection

        self.store._connection = counting_connection  # type: ignore[method-assign]
        try:
            mapping = self.store.list_tool_names_by_turns("s1", ["t1", "t2"])
        finally:
            del self.store._connection  # type: ignore[attr-defined]

        self.assertEqual(mapping, {"t1": ["read_file"], "t2": ["run_shell", "write_file"]})
        self.assertEqual(len(calls), 1, "多回合应批量查询，而不是逐回合连接")

    def test_malformed_event_json_is_skipped(self) -> None:
        self._turn("t1", ["read_file"], raw_event_data="{this is not json")

        mapping = self.store.list_tool_names_by_turns("s1", ["t1"])

        self.assertEqual(mapping, {"t1": ["read_file"]})

    def test_unknown_turn_id_returns_empty_without_error(self) -> None:
        self._turn("t1", ["read_file"])

        mapping = self.store.list_tool_names_by_turns("s1", ["t1", "missing"])

        self.assertEqual(mapping["t1"], ["read_file"])
        self.assertEqual(mapping["missing"], [])


if __name__ == "__main__":
    unittest.main()