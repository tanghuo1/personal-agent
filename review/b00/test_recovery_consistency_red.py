"""RED reproduction: checkpoint restore rewinds UI events, not model history.

Run from the repository root:

    .venv/Scripts/python.exe review/b00/test_recovery_consistency_red.py

What the daemon currently does
------------------------------
``Store.restore_checkpoint`` (cli/daemon/store.py) deletes rows from the
SQLite ``events`` / ``turns`` / ``approvals`` tables and restores the session
config. It never touches ``<data_dir>/sessions/<id>/history.json``, which is
the file ``Runtime.start_turn`` hands to ``TurnContext.history_file`` and
``agent.graph.run_agent`` reads as model input / appends to after a turn.

So after "restore checkpoint" (or after a daemon restart that leaves the
event log at the checkpoint) the UI replays only the pre-checkpoint
transcript while the next model call still sees the post-checkpoint turns,
including prompts and tool outcomes the user has visually rewound.

Expected secure behavior
------------------------
After a checkpoint restore, the UI-visible transcript and the model's
conversation input describe the same history: post-checkpoint entries must
not survive in the model history file.

The test below is intentionally red on the current tree. It first proves the
event log really is rewound (so the observation is about the split, not a
missing restore), then asserts the model history was rewound too.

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
    def test_checkpoint_restore_splits_ui_events_from_model_history(self) -> None:
        self._run_turn("req-1", TURN1_USER, TURN1_REPLY, tool=False)
        checkpoint = self.store.create_checkpoint(SESSION_ID, "after turn 1")
        assert checkpoint is not None
        checkpoint_seq = self.store.last_seq(SESSION_ID)

        later_turn_id = self._run_turn("req-2", TURN2_USER, TURN2_REPLY, tool=True)
        self.assertGreater(self.store.last_seq(SESSION_ID), checkpoint_seq)

        result = self.store.restore_checkpoint(SESSION_ID, checkpoint["id"])
        assert result is not None

        # 1. The UI event log is genuinely rewound: this half is not the bug.
        visible = self._visible_transcript()
        self.assertIn(TURN1_USER, visible)
        self.assertNotIn(TURN2_USER, visible, "restore must remove post-checkpoint UI events")
        self.assertNotIn(TURN2_REPLY, visible)
        self.assertEqual(self.store.last_seq(SESSION_ID), checkpoint_seq)
        self.assertIsNone(self.store.get_turn(later_turn_id))

        # 2. The model history file is still unrewound (documents the split).
        model_text = self._model_history_text()
        self.assertIn(TURN1_USER, model_text)
        self.assertIn(
            TURN2_USER,
            model_text,
            "current behavior: history.json keeps post-checkpoint prompts",
        )
        self.assertFalse(
            self.history_path.with_suffix(".json.bak").exists(),
            "current behavior: restore does not even snapshot history.json",
        )

        # 3. SECURE EXPECTATION (red today): UI transcript and model input agree.
        self.assertNotIn(
            TURN2_USER,
            model_text,
            "checkpoint restore is inconsistent: the UI was rewound to seq "
            f"{checkpoint_seq}, but model history.json still contains the "
            "post-checkpoint prompt/reply pair. The next model call will reason "
            "over history the user just rewound. Restore must roll back (or "
            "snapshot/restore) the per-session history file.",
        )
        self.assertNotIn(
            TURN2_REPLY,
            model_text,
            "post-checkpoint assistant reply still present in model input",
        )

    def test_restore_leaves_history_file_bytes_untouched(self) -> None:
        """Pinpoint the missing step: restore never rewrites history.json."""
        self._run_turn("req-1", TURN1_USER, TURN1_REPLY, tool=False)
        checkpoint = self.store.create_checkpoint(SESSION_ID, "cp")
        assert checkpoint is not None
        self._run_turn("req-2", TURN2_USER, TURN2_REPLY, tool=True)
        before = self.history_path.read_bytes()

        self.store.restore_checkpoint(SESSION_ID, checkpoint["id"])

        after = self.history_path.read_bytes()
        self.assertEqual(
            json.loads(before),
            json.loads(after),
            "current behavior observed: restore_checkpoint does not write history.json",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
