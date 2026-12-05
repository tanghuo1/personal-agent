"""Checkpoint restore rewinds UI events, config and model history together.

Run from the repository root:

    .venv/Scripts/python.exe review/b00/test_recovery_consistency_red.py

B08 fix
-------
``Store.create_checkpoint`` now snapshots ``<data_dir>/sessions/<id>/history.json``
(the file ``Runtime.start_turn``/``agent.graph.run_agent`` uses as model input)
into ``session_checkpoints.history``. ``Store.restore_checkpoint`` writes that
snapshot back to the same path inside the SQLite transaction, so a restore
rewinds the UI-visible transcript and the model's conversation input to the
same point. Legacy checkpoints (``history IS NULL``) report
``historyRestored=False`` plus a warning instead of silently splitting.

Uses only a temporary directory; no real DATA_DIR, keys, or sessions.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_ROOT = REPO_ROOT / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

from agent.memory.history import append_history, load_history  # noqa: E402
from daemon import protocol  # noqa: E402
from daemon.store import Store  # noqa: E402

SESSION_ID = "recovery-red"
TURN1_USER = "summarise the repository"
TURN1_REPLY = "summary: a desktop agent with a daemon"
TURN2_USER = "now delete the obsolete branch"
TURN2_REPLY = "deleted the branch"


class CheckpointRecoveryConsistencyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Keep the real history helper deterministic regardless of the host's
        # HISTORY_MAX_ENTRIES setting.
        patcher = mock.patch.dict("os.environ", {"HISTORY_MAX_ENTRIES": "500"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.history_path = self.data_dir / "sessions" / SESSION_ID / "history.json"
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        # The same store/runtime layout the daemon uses: per-session history
        # file is the model's input, SQLite events are the UI's transcript.
        self.store.upsert_session(SESSION_ID, model="test/model", permission_mode="ask")

    # -- fixture helpers -------------------------------------------------
    def _event(self, turn_id: str, name: str, data: dict) -> None:
        self.store.append_event(
            SESSION_ID, protocol.event(0, turn_id, name, data, session_id=SESSION_ID)
        )

    def _run_turn(self, request_id: str, prompt: str, reply: str, tool: bool) -> str:
        """A minimal turn: SQLite turn row + protocol events + history pairs."""
        turn = self.store.create_turn(SESSION_ID, request_id, prompt)
        turn_id = turn["id"]
        self._event(turn_id, protocol.EVENT_TURN_START, {"text": prompt, "requestId": request_id})
        if tool:
            self._event(
                turn_id,
                protocol.EVENT_TOOL_START,
                {"name": "run_shell", "callId": "call-1", "params": {"command": "git branch -D old"}},
            )
            self._event(
                turn_id,
                protocol.EVENT_TOOL_END,
                {"name": "run_shell", "callId": "call-1", "ok": True, "result": "deleted"},
            )
        self._event(turn_id, protocol.EVENT_ASSISTANT_DELTA, {"text": reply})
        self._event(turn_id, protocol.EVENT_ASSISTANT_DONE, {"text": reply})
        self._event(turn_id, protocol.EVENT_TURN_END, {"status": "done", "reply": reply})
        self.store.finish_turn(turn_id, "done", reply=reply)
        # This is what agent.graph.run_agent persists as model context.
        append_history({"role": "user", "content": prompt}, path=self.history_path)
        append_history({"role": "assistant", "content": reply}, path=self.history_path)
        return turn_id

    def _visible_transcript(self) -> str:
        parts: list[str] = []
        for event in self.store.list_events(SESSION_ID):
            data = event["data"]
            for key in ("text", "reply"):
                value = data.get(key) if isinstance(data, dict) else None
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)

    def _model_history_text(self) -> str:
        # Exactly the read path graph.py uses for model input.
        entries = load_history(50, path=self.history_path)
        return "\n".join(str(entry.get("content", "")) for entry in entries)

    # -- reproduction ----------------------------------------------------
    def test_checkpoint_restore_rewinds_ui_and_model_history_together(self) -> None:
        self._run_turn("req-1", TURN1_USER, TURN1_REPLY, tool=False)
        checkpoint = self.store.create_checkpoint(SESSION_ID, "after turn 1")
        assert checkpoint is not None
        self.assertTrue(checkpoint["hasHistory"])
        checkpoint_seq = self.store.last_seq(SESSION_ID)

        later_turn_id = self._run_turn("req-2", TURN2_USER, TURN2_REPLY, tool=True)
        self.assertGreater(self.store.last_seq(SESSION_ID), checkpoint_seq)
        self.assertIn(TURN2_USER, self._model_history_text())

        result = self.store.restore_checkpoint(SESSION_ID, checkpoint["id"])
        assert result is not None
        self.assertTrue(result["historyRestored"])
        self.assertIsNone(result["historyWarning"])

        # 1. The UI event log is rewound.
        visible = self._visible_transcript()
        self.assertIn(TURN1_USER, visible)
        self.assertNotIn(TURN2_USER, visible, "restore must remove post-checkpoint UI events")
        self.assertNotIn(TURN2_REPLY, visible)
        self.assertEqual(self.store.last_seq(SESSION_ID), checkpoint_seq)
        self.assertIsNone(self.store.get_turn(later_turn_id))

        # 2. SECURE EXPECTATION: UI transcript and model input agree.
        model_text = self._model_history_text()
        self.assertIn(TURN1_USER, model_text)
        self.assertIn(TURN1_REPLY, model_text)
        self.assertNotIn(
            TURN2_USER,
            model_text,
            "checkpoint restore is inconsistent: the UI was rewound but "
            "model history.json still contains the post-checkpoint prompt. "
            "The next model call would reason over history the user rewound.",
        )
        self.assertNotIn(TURN2_REPLY, model_text)

    def test_restore_rewrites_history_file_to_checkpoint_snapshot(self) -> None:
        self._run_turn("req-1", TURN1_USER, TURN1_REPLY, tool=False)
        checkpoint = self.store.create_checkpoint(SESSION_ID, "cp")
        assert checkpoint is not None
        snapshot = json.loads(self.history_path.read_bytes())

        self._run_turn("req-2", TURN2_USER, TURN2_REPLY, tool=True)
        self.assertNotEqual(json.loads(self.history_path.read_bytes()), snapshot)

        self.store.restore_checkpoint(SESSION_ID, checkpoint["id"])

        restored = json.loads(self.history_path.read_bytes())
        self.assertEqual(restored, snapshot)
        contents = "\n".join(str(entry.get("content", "")) for entry in restored)
        self.assertIn(TURN1_USER, contents)
        self.assertNotIn(TURN2_USER, contents)


if __name__ == "__main__":
    unittest.main(verbosity=2)
