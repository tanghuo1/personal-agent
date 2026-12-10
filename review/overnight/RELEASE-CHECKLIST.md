# Unsigned Candidate Release Checklist

Candidate: desktop 0.1.13 / CLI 0.1.10 (local unsigned)
Status: **已安装 0.1.13（自用，per-user）；未发布（未 push/tag/release）。安装/卸载/重装 E2E 通过。**

| Gate | Status | Evidence / note |
|---|---|---|
| Source commit recorded | PASS | `5f0911c` |
| Build from clean HEAD | PASS | build log `review/overnight/logs/candidate-build-0.1.13-final11.log` |
| Frozen metadata version / uvicorn[standard] | PASS | frozen gate; PKG-INFO 0.1.10 |
| OOXML fail-closed symbols | PASS | gate `ooxmlSafety`: `_verify_output_parent`, `link_rejected`, error text in PYZ |
| Web dist freshness | PASS | `build_desktop.py` runs `npm run build` in `desktop/web` before copy |
| Abort/Busy/reset/claim/retry/error scope | PASS | state 53/53, B00 30/30; pre-turn.start error marks optimistic rejected, retry live-turn gate |
| write_file pre-open lstat | PASS | real junction-after-verify test; 19 file-tool tests |
| WebSocket modules in frozen archive | PASS | PYZ archive inspection |
| CDP helper in frozen archive | PASS | `_internal/tools/cdp_pipe_proxy.mjs` |
| Frozen daemon `/api/health` | PASS | version 0.1.10 (frozen smoke) |
| Installer lifecycle E2E | **PASS** | install `/S` exit 0 (7s); uninstall `/currentuser /S` exit 0 removed program files, HKCU key and Start-menu shortcut while keeping `%APPDATA%`; reinstall `/S` exit 0; see `install-e2e/07-upgrade-verified.txt`, `09-uninstall-reinstall.txt` |
| Electron/daemon packaged lifecycle | **PASS** | installed build: 5 processes, health 0.1.10, WS hello/subscribe, real model reply `收到` done, real tools list_dir/run_shell ok; graceful-quit cleanup still code-reviewed only |
| Code signing / owner acceptance | **PASS** | 所有者书面声明：自用、不签名（2026-12-10）；Authenticode=NotSigned（事实记录） |
| SmartScreen/user warning | **NOT VERIFIED** | cannot claim |
| Upgrade / rollback test | **PARTIAL** | upgrade 0.1.5 -> 0.1.13 PASS with data preserved; uninstall+reinstall round trip PASS; restore-from-backup rollback not exercised |
| Real model | **PASS (single turn)** | Magpie 127.0.0.1:3425 live: reply `收到`, status done; tools list_dir/run_shell ok — `install-e2e/ws_live.py`, `ws_tool.py`. Search/MCP still NOT RUN. |
| Real Office/user files | **NOT RUN** | hard boundary |
| Isolated Windows profile install | **PASS** | portable isolated run PASS (daily data untouched); upgrade installed over the existing per-user 0.1.5 |

## Required before any install discussion

1. Fresh whole-branch review with no Important findings.
2. Explicit user approval for isolated Windows profile install.
3. Packaged lifecycle smoke: daemon launch, WS connect, health version, empty workspace, mock approval, exit/cleanup.
4. Check SmartScreen/signing policy; do not ask user to disable security.
5. Keep candidate unsigned and local until release process approved.

This checklist is not a release approval and does not imply the installer was run.


## B14/B15 start criteria (status: NOT STARTED)

These are gates only; they do not authorize or start B14/B15.

| Criterion | PASS definition | FAIL definition | Status |
|---|---|---|---|
| Fresh whole-branch review | Reviewer records 0 Critical and 0 Important findings against the exact candidate source SHA. | Any Critical/Important, or review against another SHA. | NOT MET |
| Signing or owner acceptance | Authenticode verifies on the candidate, OR owner records written acceptance of an unsigned candidate by SHA. | Unsigned with no written acceptance, or signature invalid. | MET (owner declaration 2026-12-10; NotSigned) |
| Isolated Windows profile lifecycle E2E | From the exact candidate: install succeeds; daemon starts; WS auth/connect succeeds; `/api/health` reports 0.1.10; empty workspace write/read works; mock approval round-trip works; uninstall/cleanup leaves the test profile without app processes or files. | Any step fails, or the run uses the daily profile. | NOT RUN |
| Controlled real model/search/MCP | Each approved service returns a known-good result in a controlled test workspace; no unauthorized network destination; logs show request/response correlation. | Any service unverified, any unapproved destination, or no audit trail. | NOT RUN |
| Owner trigger | Written owner authorization names B14/B15, the candidate SHA, and the allowed environment. | Verbal/ambiguous approval, or SHA mismatch. | NOT PRESENT |

B14/B15 remain **NOT STARTED**. A future pass of every row still requires the owner trigger; this checklist is not a release approval.
