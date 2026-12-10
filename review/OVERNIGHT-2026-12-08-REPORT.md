# Overnight 2026-12-08 Report

Start HEAD: `4e1ca9651cad7d1b8932be1014d658e68a105613`
Final candidate source: `d9c07b61ee119e88f6ef30b816c1181d32dfc478`
Candidate: desktop **0.1.13** / CLI **0.1.10**, unsigned
Status: **M4/M5 local review gate; NO-GO install/release. B14/B15 not started.**

## 0. Safe takeover

- Branch `main`; `origin/main=1aebd300589b70589b40f1373b85658592b2b374`; start ahead 35, worktree clean.
- No reset/clean/stash/amend; prior dirty files were absent. New commits are local and listed below.
- All new capabilities used synthetic workspaces, local loopback fixtures, and temporary profiles only.

## 1. Queue status

| Queue | Status | Result |
|---|---|---|
| A B11 Chrome/CDP stability | **done** | Root cause isolated; harness fixed; 29 B11 tests pass in sanitized local-browser env; 3× fresh profile |
| B M4 security sweep | **done** | 144 focused tests; approval/token/patch/attachment/retry gaps covered; one real UI retry double-click bug fixed |
| C test/count profile | **done** | `scripts/test_summary.py` JSON; 1418 discovered=run; individual skip IDs; B11 manifest expands 25 IDs |
| D M5 Office subset | **done** | stdlib DOCX/XLSX read/write; 21 tests; strict ZIP/XML/workspace limits |
| E offline benchmark | **done (local proxy)** | `scripts/offline_cases.py` 9/9 local cases; real model/search/MCP/user success **not measured** |
| F build/health/release gate | **done** | metadata refresh before PyInstaller; frozen archive gate; health 0.1.10; release checklist |
| G UI health/status | **done (check-only)** | Existing connection/model/unknown-result/approval tests checked; no new health dashboard implemented |

## 2. Queue A — B11 Chrome/CDP

Environment: Chrome 158.0.8127.108, Node v26.13.0, Windows 11 22631.

- **Root cause of the 25-test difference:** when `setUpClass` raises `SkipTest`, unittest records one class pseudo-skip and `testsRun` omits the 25 methods. When Chrome is absent, B11 is not 1 test; it is 25 skipped tests.
- **Root cause of Chrome pipe failure:** Chrome 158 rejects `--remote-debugging-pipe` when the child `USERPROFILE` is changed to a synthetic home, even with an explicit non-default `--user-data-dir`. `HOME`/`APPDATA`/`TEMP`/`LOCALAPPDATA` can be sandboxed; `USERPROFILE` must canonicalize to the OS profile. The test harness now temporarily restores the real `USERPROFILE` only for Chrome and restores it after class cleanup.
- Product fix: Windows `_find_chrome()` now falls back to `PATH` (`chrome`/`chromium`) after standard install paths.
- Tests now call `skipTest` per B11 case, not one class skip. `test_b11_harness.py --manifest` lists 25 concrete IDs when Chrome is missing.
- 3 consecutive fresh-profile runs: pipe handshake, local origin fixture, no `DevToolsActivePort`, no TCP fallback, Chrome/Node exit, profile cleanup.
- Logs: `review/overnight/logs/b11-*`, `b11-manifest.json`, `b11-diagnosis.log`.

## 3. Queue B — M4 security sweep

New regressions include:

- approval token A/B concurrency, schema failure, handler-early exception, permission recheck fail, timeout/cancel, preview exception, TTL/capacity, nested contextvars;
- patch hunk-external change, root swap, junction/symlink, multi-file rollback success/failure;
- retry: success/unknown side effects block whole-turn retry; read-only `none` retry; duplicate requestId;
- attachment parent swap with each containment proof alone, and both-unknown fail-closed;
- B11 exact-origin/cross-port/injection pure-Python policy tests.

**Real finding/fix:** rapid double-click on “retry” could enqueue two prompt frames before `turn.start` set `isStreaming`. Added `retryPendingRef`; B00 regression verifies exactly one prompt. No other source defect found.

## 4. Queue C — test counts

`scripts/test_summary.py` emits JSON and a one-line summary without filtering:

- current: **discovered 1425 = testsRun 1425; passed 1424; skipped 1; failures 0; errors 0; duration 358.59s; reconciled true**.
- only skip: `test_attachment_tool.AttachmentToolCase.test_symlink_rejected` (`WinError 1314`, no symlink privilege). Junction path runs.
- B11 baseline profile expands missing-Chrome class skip into 25 concrete IDs; no single misleading skip.
- Historical `m4-review-fixes-targeted.log` remains stale and is superseded; current index separates stale/current.

Log: `review/overnight/summary-final-13.json`, `logs/summary-final-13.log`.

## 5. Queue D — M5 DOCX/XLSX

New `cli/tools/ooxml_tool.py`, stdlib `zipfile` + `ElementTree` only:

- DOCX: body paragraphs (`w:t`/tab/br) and simple tables; generate minimal paragraphs/tables into a **new** path and read back.
- XLSX: sheet names, shared/inline strings, numeric/bool/error/formula-cached values; generate minimal sheets and read back.
- Limits: 10 MiB input; 256 ZIP entries; 8 MiB per entry; 32 MiB total; 500:1 ratio; DOCX table/paragraph caps; XLSX 64 sheets/20k rows/256 cols.
- Rejects traversal/absolute/backslash/duplicate entries, symlinks, encrypted entries, macros, external relationships, DTD/ENTITY/XXE, malformed UTF-8 XML.
- Output is new-only, temp+fsync+atomic no-overwrite, self-checked by the reader; no incomplete output.
- 22 synthetic tests: read/write/reopen, hashes, no-overwrite failure, containment proofs, real output-parent junction-after-resolve, ZIP/XML attacks; a source-text assertion checks no `os.replace` call. That assertion is not containment proof; containment is carried by the hardlink/junction tests.
- Explicit non-support: OCR, scanned documents, complex formatting fidelity, formula recalculation, legacy `.doc/.xls`.

## 6. Queue E — offline capability matrix

`review/overnight/cases/README.md` maps A04/A05/A06/A07/A08/A09/A10/A11/A12 and security denies to local tests.

Executable local proxy: `scripts/offline_cases.py` → **9/9 passed** (A04/A12, A05, A06, A07, A08, A09, A11, SEC-1, SEC-2), saved in `review/overnight/offline-matrix.json`. Real-service columns are **not measured**; no percentage is presented as user-task success.

## 7. Queue F — build/health/release gate

- `scripts/build_desktop.py` now refreshes editable package metadata before PyInstaller; pip failure aborts; `--skip-exe`/`--install-only` explicitly do not claim refresh.
- Web dist is rebuilt via `npm run build` in `desktop/web` before copying; a stale dist cannot silently enter the installer.
- Post-build `verify_frozen_archive()` checks entry exe, frozen `PKG-INFO` version + `uvicorn[standard]`, websockets, CDP helper, daemon.server, and `tools.ooxml_tool` symbols (`_verify_output_parent`, `link_rejected`, fail-closed error text). It inspects the PyInstaller archive for PYZ-packed modules instead of requiring on-disk directories.
- Frozen `PKG-INFO`: `Version: 0.1.10`, `Requires-Dist: uvicorn[standard]`.
- Frozen daemon `/api/health`: `version: 0.1.10`, protocol 1.
- Post-review fixes: retry pending bound to session/requestId with bounded timeout; OOXML hard-link-unavailable commit now fails closed without touching target; handle containment proof.
- Round 4: rejected receipts carry `sessionId` and only clear the matching session/request; `write_file` rechecks its parent after resolve; receipts trimmed on `turn.end` and capped at 100.
- Round 5: `abort-intent` keeps `activeRequestId` and records `abortSentFor`; rejected only clears a never-started optimistic prompt or the live non-aborted request. Rejected optimistic user blocks render “未发送（被拒）”. A second stop cannot send another abort.
- Round 6: snapshot `lastSeq` reset and idle snapshots clear `activeRequestId` and `abortSentFor` together; `turn.start` replaces `activeRequestId` unconditionally. This removes the stale-marker “生成中” deadlock. Three-state audit found no other one-sided product cleanup.
- Round 7: idle snapshots no longer clear a never-started optimistic turn; `turn.start` claims by requestId first, uses text only for requestId-less old daemons, and dedupes by turnId.
- Round 9: a pre-turn.start error marks every unclaimed optimistic user block rejected; idle snapshots no longer revive it. Claimed blocks are untouched.
- Archive inspection is explicitly **not installed E2E**.

## 8. Queue G — UI status

Existing `ws.test.tsx`, `App.test.tsx`, `OpsDrawer.test.tsx` and B00 approval/retry tests were reviewed; rapid-retry bug fixed. Connection, model-unconfigured and unknown-result states are covered locally; no new health dashboard was added. Local mock only; no real `/api/models` or provider calls.

## 9. Candidate provenance

- Source: `5f0911cf86aa17d4f04e7382e1e78510476db929`
- Version: desktop **0.1.13** / CLI **0.1.10**
- Build: `.venv\Scripts\python.exe scripts/build_desktop.py`
- Time: 2026-12-10 13:24 +0800 (see log)
- Artifact: `dist/installer/PersonalAgent-Setup-0.1.13.exe`
- Size: **112,990,023 bytes**
- SHA-256: `82be7a0748c4b70c4e9546e200b69d3db9c0ca022d1b927ec86f6198e6d39300`
- Authenticode: **NotSigned**
- Frozen gate: passed (entry, metadata, websockets module, CDP helper, daemon.server, ooxmlSafety)
- Frozen health: passed, version 0.1.10
- Build log: `review/overnight/logs/candidate-build-0.1.13-final11.log`
- **Not installed, not signed, not pushed/tagged/released.**

## 10. Commits

- `12af0f2` — M5 OOXML + B11 harness (mixed integration)
- `947b305` — M4 security sweep/retry fix
- `f711535` — 0.1.13/0.1.10 version
- `bbe5518` — frozen archive PYZ gate + evidence
- `ec004c0` — retry lock release + OOXML no-overwrite/containment hardening
- `9bfc82a` — fail-closed OOXML fallback + request/session-bound retry dedupe
- `1b50f13` — output-parent containment + cross-session retry + OOXML classifier
- `d9c07b6` — accepted receipt no longer unlocks retry; real junction recheck test
- `fa4c114` — rejected receipt scoped by sessionId/requestId; P0 reducer+App regressions
- `6eacedf` — B00 cross-session/timeout/receipt/send/OOXML coverage; no os.replace source assertion
- `34036fb` — write_file parent TOCTOU + shared link check; build web rebuild + ooxml gate; receipts lifecycle
- `08a7466` — test-only ES2021 compatibility fix (.at removed)
- `0c775d8` — abort-intent keeps activeRequestId/abortSentFor; rejected scope and rejected user block
- `b0853c0` — repeated-abort UI regression
- `8cd26f6` — write_file pre-open lstat recheck
- `2969e3b` — snapshot reset/idle clears activeRequestId+abortSentFor; reset deadlock tests
- `dfcc433` — turn.start unconditionally replaces activeRequestId
- `ebbbc95` — docs residual direction + B14/B15 gates
- `21b2081` — correct idle-snapshot Side effect 2 per probe
- `2e7db50` — requestId-first turn.start claim + turnId dedupe
- `fcc372b` — idle snapshot keeps optimistic turn streaming
- `ed4c2bc` — text fallback only for requestId-less turn.start
- `5120dbc` — docs P8/P9 claim evidence
- `93f1a4b` — reject-idle optimistic exclusion
- `a5634ae` — live-turn predicate for retry and 生成中
- `79039e1` — docs retry-gate risk
- `5f0911c` — pre-turn.start error marks optimistic blocks rejected; candidate source (build HEAD)
- final docs commit for this report

## 11. Round 4 residuals (not fixed)

- P0 test source initially used `Array.prototype.at(-1)`; with the project's ES2021 lib this made `npm run build` fail with TS2550. `08a7466` replaces it with index access (test-only; candidate source).

- `_verify_output_parent` (OOXML) rechecks immediately before `_commit_no_overwrite`, but the check and the final `os.link`/hardlink commit are not one atomic operation. Consequence: a parent swapped in that last window could redirect the final hardlink outside the workspace; tested junction swaps happen before the check, not inside the atomic gap. Not fixed because portable Python cannot combine “no-replace create” with a directory-handle-relative link on Windows; the fix would need Windows-specific handle APIs and a wider rewrite. The real junction-after-resolve test is the containment evidence; the `os.replace` source assertion is text-only.
- `_write_atomic` cleans its temp file by path (`temp_path.unlink()`), so a path swapped after creation could delete another file; it also does not fsync the parent directory after commit. Consequence: a crash after commit can lose the directory entry, and a malicious same-directory path swap could delete an unrelated file during cleanup. Not fixed because cleanup is by the random temp path already opened/closed, and parent-dir fsync needs platform-specific handles; changing it would widen the write path without an end-to-end crash test.
- `write_file` now rechecks the parent after `mkdir` and again via lstat before `open()`, but `open()` still follows the path. Consequence: a swap in the final lstat/open gap can escape; the junction-after-verify test covers replacement immediately before the recheck, not the last instruction boundary. Not fixed because Python's portable `open()` has no `openat`/directory-handle equivalent on Windows; the lstat recheck narrows, not closes, the window.
- Installer is unsigned; installation and lifecycle E2E remain unverified.

## 12. Round 5 abort residual

- Before R1's `turn.end`, a rejected receipt for a *different* request cannot clear R1: `abortSentFor === activeRequestId`, so `matchesLiveTurn` is false; `neverStarted` is false because activeRequestId exists. A rejected for the *same* request is also blocked by `abortSentFor === requestId`; only R1's `turn.end`/`error` clears it. The old code made this reachable by clearing `activeRequestId` on abort-intent; that hole is closed.
- Residual compatibility case: a pre-Round-4 daemon that omits `receipt.sessionId` falls back to the active session. Even then, the abort marker blocks the aborted request; a different request does not match. No normal client path clears an aborted R1 before its own terminal event.
- Round 5 report direction was wrong: the observed failure was **`abortSentFor` surviving a server reset**, not being lost. Probe: after abort, reset snapshot left `{active:undefined, abort:"req-1", stream:false}`; a subsequent rejected new prompt kept `stream:true`, while `canStop` stayed false, so the UI stuck in “生成中” with neither stop nor resend. Round 6 fixes it by clearing `activeRequestId` and `abortSentFor` together on `lastSeq` reset and on an idle snapshot; `turn.start` also replaces `activeRequestId` unconditionally.
- After that fix, the reset path cannot retain an old abort marker: a reset/idle snapshot clears both, and a new prompt has no stale `abortSentFor` to block `neverStarted`. The only remaining theoretical window is a daemon that lies about `isStreaming`/`lastSeq` while the local marker is already cleared; the normal protocol path is covered by the reset and App tests.

## 13. Fixed: idle-snapshot flicker and cross-turn turn.start claim

- Idle-snapshot cause: `daemon/server.py` `ensure_subscription` (line 593) subscribes before `runtime.prompt`; `subscribe()` sends a snapshot first (line 565). For a new session that snapshot has `isStreaming=false`, so the old client turned the optimistic `streaming=true` false until `turn.start`. Round 7 P1 keeps streaming true for a never-started optimistic block; it clears `activeRequestId`/`abortSentFor` only when the session already has a claimed/aborted turn. Reset (`lastSeq` backwards) behavior is unchanged.
- Round 9 correction: a pre-turn.start error marks all unclaimed optimistic blocks rejected, so an idle snapshot cannot revive “生成中”; claimed blocks are untouched. This is the low-probability path where `turn.start` publish itself fails.
- Round 8 correction: the idle-snapshot optimistic test now excludes rejected blocks. A rejected optimistic prompt stays idle through re-subscribe snapshots; accepted or un-receipted optimistic prompts remain streaming until turn.start. Retry and the sidebar “生成中” now use `hasLiveTurn` (streaming + activeRequestId + not aborted), so an orphan `isStreaming=true` without activeRequestId cannot permanently disable retry or show a fake generation label.
- Idle-snapshot side effect: only the rejected prompt’s own optimistic block is marked rejected; other turns’ blocks are not mis-marked because the match is by requestId (state.ts:400-410). Probe: R1(req-1)+idle snapshot+R2(req-2) Busy reject leaves `[{req-1, rejected:false}, {req-2, rejected:true}]`; a later `turn.start(req-1)` leaves R1 `rejected:false`. An earlier sentence overstated this and is corrected per the probe.
- P8 probe (old claim logic): R1(req-1) was claimed by t1 and ended; the user sent the same text as R2(req-2); a late `turn.start(req-1, t1)` claimed R2’s optimistic block by text. Round 7 P0 now claims by requestId first; text fallback runs only when `turn.start` has no requestId at all, and same-turnId replay is deduped. P8 now leaves R2 unclaimed for its own turn.
- P9 probe (old claim logic): R2(req-2) optimistic; an unknown `turn.start(req-9, t9)` with the same text claimed R2, so the real `turn.start(req-2)` later pushed a duplicate. Fixed code creates/reuses only a t9 block for the unknown request; req-2 stays unclaimed and its real turn.start claims it.
- Verification: state 49/49 and B00 26/26; mutations of the old unconditional text fallback, disabled fallback, disabled same-turnId dedupe, and old always-idle-false behavior all fail.

## 14. Round 8 retry-gate risk

- Allowing retry when `isStreaming=true` but `activeRequestId` is absent is deliberate recovery behavior. The client sends a normal prompt; a truly running server turn answers Busy, and a reused requestId is rejected as a conflict. There is no local replay guarantee, only the server’s existing Busy/idempotency checks.
- Same-turnId dedupe and requestId-first claim remain in force; this gate change does not touch block claiming.

## 15. Round 7 residuals (not fixed)

- turn.start cross-turn claim is fixed for protocol-v1 daemons that include `requestId`: a turn with a requestId that matches no unclaimed block cannot text-claim another request’s block. Residual compatibility case: an old daemon omitting `requestId` can still text-claim the last unclaimed same-text block; two same-text concurrent turns from such a daemon remain ambiguous. This tradeoff is retained only for old-daemon compatibility and is covered by the text-fallback test.
- `_verify_output_parent` (OOXML) rechecks immediately before `_commit_no_overwrite`, but the check and the final `os.link`/hardlink commit are not one atomic operation. Consequence: a parent swapped in that last window could redirect the final hardlink outside the workspace; tested junction swaps happen before the check. Not fixed because portable Python cannot combine no-replace create with a directory-handle-relative link on Windows; a fix needs Windows-specific handle APIs and a wider rewrite.
- `_write_atomic` cleans its temp file by path (`temp_path.unlink()`), so a path swapped after creation could delete another file; it also does not fsync the parent directory after commit. Consequence: a crash after commit can lose the directory entry; a malicious same-directory swap could delete an unrelated file during cleanup. Not fixed because cleanup uses the random temp path and parent-dir fsync needs platform-specific handles; changing it would widen the write path without a crash test.
- `write_file` rechecks the parent after `mkdir` and via lstat before `open()`, but `open()` follows the path. Consequence: a swap in the final lstat/open gap can escape; the junction-after-verify test covers replacement immediately before the recheck. Not fixed because portable `open()` has no `openat`/directory-handle equivalent on Windows; the lstat recheck narrows, not closes, the window.

## 16. Remaining / NO-GO

- Installer/Electron lifecycle E2E: **NOT RUN**.
- Real model/search/MCP/external websites/accounts: **NOT RUN**.
- B11 requires local Chrome + Node; explicit loopback origins only.
- B13/OOXML support remains a small subset; no OCR/vision/complex Office.
- Approval token bindings are process-memory TTL/cap; restart requires re-approval.
- Multi-file patch rollback is compensating, not crash-atomic.
- Enterprise proxy and real network not measured.
- B14/B15 intentionally not started.

**Stop at M4/M5 synthetic local review gate. NO-GO install/release.**
