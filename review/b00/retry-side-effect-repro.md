# Whole-turn retry resends a prompt whose tools already succeeded

Head: `1aebd300` (desktop 0.1.5 / CLI 0.1.2). No product files were changed.

## Observed behavior

The error-banner button `重试上一条` ("retry last turn") takes the last non-empty
**user** block in the transcript and sends it to the daemon as a brand-new
prompt. It does not look at tool cards, their `success` status, the failed step,
or any per-turn checkpoint. If the previous turn already executed `run_shell`,
`write_file`, `edit_file`, etc. successfully before failing later (or before the
stream dropped), retrying re-runs the whole turn — including those side effects
— because the model receives the original prompt again.

## Exact code path

| Step | File:line | What happens |
| --- | --- | --- |
| 1 | `desktop/web/src/App.tsx:484-500` | `retryLastTurn`: guard is only `!active \|\| active.isStreaming \|\| !ws.ready`; then `blocks.slice().reverse().find(block => block.kind === "user" && block.text.trim().length > 0)`; then `ws.sendPrompt(newRequestId(), active.info.id, lastUser.text, …)`. |
| 2 | `desktop/web/src/App.tsx:679` | The button is wired straight to that function; its only disabled condition is missing/streaming/not-ready. |
| 3 | `desktop/web/src/ws.ts:459-475` + `desktop/web/src/protocol.ts:219-230` | `sendPrompt` serializes `{type:"prompt", requestId, sessionId, text, mode, permission, model}`. `retryLastTurn` created a fresh `requestId` (`App.tsx:491`). |
| 4 | `cli/daemon/server.py:625-659` | `CLIENT_PROMPT` calls `runtime.start_turn(session_id, request_id, message["text"], …)`; there is no replay/resume branch and no reuse of prior tool results. |
| 5 | `cli/daemon/runtime.py:141-172` | `start_turn` does `store.create_turn(...)` (a new row, unique by `request_id`) and submits `_run_turn(...)` with the same session `history_file` (`<data_dir>/sessions/<id>/history.json`). |
| 6 | `cli/agent/graph.py:785-790, 985-991` | The worker loads `history.json` as model input, runs the graph (tool loop), then appends the user prompt and final assistant reply back to the same file. |

The transcript keeps the already-successful tool cards (reducer sets
`status: "success"` on `tool.end` with `ok:true`, `desktop/web/src/state.ts:536-570`),
so the user sees "完成" ("done") next to a command/file edit, yet the retry
button still triggers step 1. The retry also does not clear `lastError`, so the
banner stays until the next event.

## Behavioral reproduction (real App component, synthetic WebSocket)

`review/b00/retry-side-effect.test.tsx` renders the real `App` with a fake
`WebSocket` and stubbed `fetch`, then feeds a turn:

1. `turn.start` with prompt `deploy production and clean the build directory`;
2. `tool.start` / `tool.end` for `run_shell` with `ok: true`;
3. `assistant.done` + `turn.end`;
4. an `error` frame, which raises `state.lastError` and shows the retry banner;
5. clicks `重试上一条` and inspects the outgoing frames.

The first test asserts the current side effect: the successful tool card exists
(`.tool-card[data-status="success"]`) and exactly one new `prompt` frame is sent
with the same text and a fresh request id. The second test states the secure
expectation (no duplicate prompt after an already-successful tool turn) and is
intentionally red.

Commands and results (run from the repository root):

```console
$ desktop/web/node_modules/.bin/vitest run --config review/b00/vitest.b00.config.ts
 RUN  v2.1.9 D:/私人agent/review/b00

 ❯ retry-side-effect.test.tsx (2 tests | 1 failed) 134ms
   × retryLastTurn side effects > SECURE EXPECTATION (red): retry must not replay an already-successful tool turn
     → retryLastTurn blindly resends the last user prompt (App.tsx:484-500). ...
   ✓ retryLastTurn side effects > re-sends the last user prompt after a turn whose tool call already succeeded

 Tests  1 failed | 1 passed (2)
```

The config (`review/b00/vitest.b00.config.ts`) only points at `desktop/web`'s
installed React/plugin; it does not modify product code or product config. The
test file lives outside `desktop/web/src`, so the product `npm test` run is
unaffected.

## Expected secure behavior

A retry should retry the *failed step*, not replay the whole user prompt when
earlier tool calls already succeeded. Minimum behavior:

- inspect the last turn's tool cards and turn error; if all tool calls succeeded
  and only the final model call/stream failed, resend the same tool results
  (or a continue request) instead of the original prompt;
- if a side-effecting tool (`run_shell`, `write_file`, `edit_file`) already
  succeeded, require explicit confirmation before re-running it;
- de-duplicate or mark the retried turn so a double-click cannot enqueue the
  same prompt twice (today only `isStreaming` guards it, and the state update
  is asynchronous).

Until then, the reproduction above is the exact failure mode: the UI can show a
successful `run_shell`/`write_file` result and the retry button nevertheless
replays that turn from the original prompt.

## Related consistency gap (separate artifact)

Checkpoint restore also leaves model history untouched; see
`review/b00/test_recovery_consistency_red.py` (red) — `Store.restore_checkpoint`
(`cli/daemon/store.py:655-720`) deletes SQLite events/turns/approvals but never
rewinds `<data_dir>/sessions/<id>/history.json`.
