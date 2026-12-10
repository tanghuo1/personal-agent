# Unsigned Candidate Release Checklist

Candidate: desktop 0.1.13 / CLI 0.1.10 (local unsigned)
Status: **NOT APPROVED for install or release.**

| Gate | Status | Evidence / note |
|---|---|---|
| Source commit recorded | PASS | `8cd26f6` |
| Build from clean HEAD | PASS | build log `review/overnight/logs/candidate-build-0.1.13-final7.log` |
| Frozen metadata version / uvicorn[standard] | PASS | frozen gate; PKG-INFO 0.1.10 |
| OOXML fail-closed symbols | PASS | gate `ooxmlSafety`: `_verify_output_parent`, `link_rejected`, error text in PYZ |
| Web dist freshness | PASS | `build_desktop.py` runs `npm run build` in `desktop/web` before copy |
| Abort/Busy scope | PASS | state 36/36, B00 23/23; abort keeps activeRequestId and abortSentFor |
| write_file pre-open lstat | PASS | real junction-after-verify test; 19 file-tool tests |
| WebSocket modules in frozen archive | PASS | PYZ archive inspection |
| CDP helper in frozen archive | PASS | `_internal/tools/cdp_pipe_proxy.mjs` |
| Frozen daemon `/api/health` | PASS | version 0.1.10 (frozen smoke) |
| Installer lifecycle E2E | **NOT RUN** | no install |
| Electron/daemon packaged lifecycle | **NOT RUN** | no install |
| Code signing | **NOT RUN / NOT AVAILABLE** | Authenticode NotSigned |
| SmartScreen/user warning | **NOT VERIFIED** | cannot claim |
| Upgrade / rollback test | **NOT RUN** | no install |
| Real model/search/MCP | **NOT RUN** | hard boundary |
| Real Office/user files | **NOT RUN** | hard boundary |
| Isolated Windows profile install | **NOT RUN** | requires explicit user approval |

## Required before any install discussion

1. Fresh whole-branch review with no Important findings.
2. Explicit user approval for isolated Windows profile install.
3. Packaged lifecycle smoke: daemon launch, WS connect, health version, empty workspace, mock approval, exit/cleanup.
4. Check SmartScreen/signing policy; do not ask user to disable security.
5. Keep candidate unsigned and local until release process approved.

This checklist is not a release approval and does not imply the installer was run.
