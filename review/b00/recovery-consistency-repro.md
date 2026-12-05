# Checkpoint restore rewinds UI events but not model history

Head: `1aebd300`. No product files were changed. Temporary data only.

## Reproduction

`review/b00/test_recovery_consistency_red.py` builds a temp `DATA_DIR`, uses the
real `daemon.store.Store`, the real `agent.memory.history` helpers, and the
same per-session path the runtime uses
(`<data_dir>/sessions/<session_id>/history.json`), then:

1. runs turn 1 (`summarise the repository`), appends turn-1 user/assistant
   entries to `history.json`, and creates a checkpoint;
2. runs turn 2 (`now delete the obsolete branch`, including a successful
   `run_shell` event), appending turn-2 user/assistant entries;
3. calls `Store.restore_checkpoint` and compares the replayable event log with
   `load_history(..., path=<session>/history.json)` — the exact read path
   `agent/graph.py:785-790` uses for model input.

Command and result (run from the repository root):

```console
$ .venv/Scripts/python.exe review/b00/test_recovery_consistency_red.py
test_checkpoint_restore_splits_ui_events_from_model_history ... FAIL
test_restore_leaves_history_file_bytes_untouched ... ok

AssertionError: 'now delete the obsolete branch' unexpectedly found in
'summarise the repository\nsummary: a desktop agent with a daemon\n
now delete the obsolete branch\ndeleted the branch' : checkpoint restore is
inconsistent: the UI was rewound to seq 4, but model history.json still contains
the post-checkpoint prompt/reply pair. ...

Ran 2 tests in 0.303s
FAILED (failures=1)
```

The passing half proves the event log is rewound: only pre-checkpoint events
replay and the post-checkpoint turn row is gone. The red half is the secure
expectation: after restore, the UI-visible transcript and the model's history
file must describe the same conversation.

## Why the split happens

- `cli/daemon/store.py:655-720` `restore_checkpoint` deletes
  `events(seq > checkpoint.last_seq)`, `turns(started_at > created_at)` and
  pending `approvals`, then restores the session config. It never opens or
  rewrites `history.json`.
- `cli/daemon/runtime.py:158-162` points every turn at
  `<data_dir>/sessions/<id>/history.json`.
- `cli/agent/graph.py:785-790` loads that file as model input;
  `cli/agent/graph.py:985-991` appends the user prompt and assistant reply to
  it after each turn.
- `cli/daemon/server.py:1151-1198` publishes `session.updated` after a restore
  so the UI re-subscribes/replays, but still does not touch history.

Because the JSON file is outside the SQLite transaction, a daemon restart or a
UI reconnect after restore rebuilds the transcript from events (rewound) while
the next model call reads history.json (not rewound). The second test pins this
down: restoring leaves the file's JSON bytes unchanged.

## Expected secure behavior

Restore should be atomic across both stores:

- capture each session's `history.json` position/content in the checkpoint (or
  a sibling history snapshot keyed by the checkpoint id), and
- restore/rewind that history in the same operation, or refuse to restore with
  a clear error when the history cannot be rewound.

Until then, the reproduction demonstrates the inconsistency without needing a
live daemon or network. No integration blocker was hit; the Store-level fixture
is sufficient because the failure is a missing file operation, not a
concurrency effect.
