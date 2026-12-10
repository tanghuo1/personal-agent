# Overnight 2026-12-08 Evidence Index

Baseline HEAD: `4e1ca96`; candidate source: `5f0911cf86aa17d4f04e7382e1e78510476db929`.
All paths/tests are local synthetic unless noted; no real model/network/MCP/account.

## Current (this run)

| Area | Evidence | Result |
|---|---|---|
| CLI full | `review/overnight/summary-final-13.json`, `logs/summary-final-13.log` | discovered 1425 = testsRun 1425; passed 1424; skipped 1; failures/errors 0; 358.59s; reconciled true |
| Skip | `summary-final-13.json` | `test_attachment_tool.AttachmentToolCase.test_symlink_rejected`; Windows `WinError 1314`; junction path tested |
| B11 focused | `logs/b11-focused-baseline.log` | 29 tests OK |
| B11 sanitized env | `logs/b11-focused-sanitized.log` | 29 tests OK, 3 fresh profiles |
| B11 harness 3x | `logs/b11-harness-3x.log` | 3/3 exit 0; 5 tests each; pipe/origin/no-port/cleanup |
| B11 root-cause repro | `logs/b11-diagnosis.log`, `b11-synthetic-userprofile-repro.json` | Chrome 158 rejects synthetic USERPROFILE; `classification=userprofile_mismatch` |
| B11 missing Chrome manifest | `logs/b11-programfiles-removed.log`, `b11-manifest.json` | 27 run, 25 individual skip IDs (post-fix); no single class skip |
| M4 focused | `logs-focused-integration.log` | 144 tests OK, 2 skips at that point; later full includes additional tests |
| Web | `logs-web-r9.log` | 170/170 |
| Electron | `logs-electron-r9.log` | 38/38, package 0.1.13 |
| Web build | `logs-web-build-r9.log` | exit 0 |
| B00 retry | `logs-b00-r9-final.log` | 30 passed (pre-turn.start error, rejected-idle, live-turn retry, claim/flicker coverage) |
| Round-5 mutations | `logs-r5-mutation-*.log` | reducer/App mutations fail as expected; repeated-abort mutation fails only with guard+canStop reverted |
| write_file lstat | `logs-write-lstat-r5.log` | 19 file-tool tests OK; junction-after-verify rejected |
| P0 mutations | `logs-mutation-*.log` | 4/4 mutated tests failed as expected |
| write_file junction | `logs-write-junction.log` | 18 file-tool tests OK; real junction-after-resolve rejected |
| M5 OOXML | `logs-ooxml-r9.log` | 22/22 OK; synthetic DOCX/XLSX read/write/reopen/security; no os.replace text assertion |
| Build metadata | `cli/tests/test_build_metadata.py`; `logs-build-gate.log` | 20 tests OK; web rebuild order and ooxml gate covered |
| Test summary self-test | `cli/tests/test_test_summary.py` | 7/7 OK |
| Clean install WS | `review/b00/logs/0.1.10-clean-venv.log` (historical, earlier source) | uvicorn 0.56/webockets 17.4; 2 handshake tests OK; not current candidate |
| Candidate build | `logs/candidate-build-0.1.13-final11.log` | HEAD before/after `5f0911c`; frozen gate passed incl. ooxmlSafety; unsigned |
| Frozen health | `logs/frozen-health-final10.log` | `/api/health` version `0.1.10` |
| Frozen archive | `logs/frozen-archive-list.txt` | `websockets`, `daemon.server`, `uvicorn.protocols.websockets.*` in PYZ; CDP helper on disk |
| Offline local cases | `offline-matrix.json`, `logs/offline-matrix.stderr.log` | 9/9 local proxy cases pass; real services not measured |
| Release checklist | `RELEASE-CHECKLIST.md` | lifecycle/signing/install explicitly NOT RUN |

## Stale / historical

| Path | Note |
|---|---|
| `review/b00/logs/m4-review-fixes-targeted.log` | pre-fix 90 tests/1 failure; superseded |
| `review/b00/logs/m4-review-app.log` | 0.1.7 Electron; superseded |
| `review/b00/logs/0.1.8-review-full-cli-current.log` | historical 1339 |
| `review/b00/logs/0.1.9-token-full-cli.log` | historical 1345 |
| `review/overnight/summary-final-2.json` | 1415 run/2 skips before real-archive test fix; superseded by final-3 |

## Candidate

- Source: `5f0911cf86aa17d4f04e7382e1e78510476db929`
- Installer: `dist/installer/PersonalAgent-Setup-0.1.13.exe`
- Size: 112,990,023 bytes
- SHA-256: `82be7a0748c4b70c4e9546e200b69d3db9c0ca022d1b927ec86f6198e6d39300`
- Authenticode: NotSigned
- **Not installed, not signed, not pushed/tagged/released.**

## Isolated portable lifecycle E2E (2026-12-10, main reviewer)

| Item | Evidence | Result |
|---|---|---|
| Portable launch + daemon | `install-e2e/REPORT.md`, `install-e2e/portable2.log` | Electron+daemon up; 1 portable wrapper + 4 Electron + 1 `personal-agent` |
| `/api/health` | `install-e2e/REPORT.md` | `{"ok":true,"version":"0.1.10","protocol":1}` |
| WS hello/subscribe | `install-e2e/ws_probe.py`, `install-e2e/ws_probe2.py` | `welcome` protocol 1; snapshot `isStreaming:false` |
| daemon crash self-restart | `install-e2e/REPORT.md` | killed 40316 -> new daemon 64148, new port 4247 |
| Isolation held | `install-e2e/REPORT.md` | daily `%APPDATA%\personal-agent` 7 entries unchanged |
| NSIS install/uninstall | not run | would overwrite the 0.1.5 HKCU uninstall key |
| 0.1.5 backup | `.e2e-backup/0.1.5` | 333 MB; Personal Agent.exe SHA matches source |

## Upgrade to installed 0.1.13 (2026-12-10, main reviewer)

| Item | Evidence | Result |
|---|---|---|
| Silent install | `install-e2e/05-install-result.txt` | `/S` exit 0, 7s |
| Uninstall key version | `install-e2e/07-upgrade-verified.txt` | `Personal Agent 0.1.5` -> `0.1.13` |
| Daily data preserved | `install-e2e/07-upgrade-verified.txt` | 7 entries, model config and 1 session unchanged |
| Installed app health | same | `{"ok":true,"version":"0.1.10","protocol":1}` |
| Real model turn | `install-e2e/ws_live.py` | reply `收到`, status `done` |
| Real tools | `install-e2e/ws_tool.py` | `list_dir` ok, `run_shell` ok |
| Baseline + rollback | `install-e2e/04-upgrade-baseline.txt`, `.e2e-backup/0.1.5` | 333 MB backup, exe SHA matches |
| Uninstall cleanup | `install-e2e/09-uninstall-reinstall.txt` | program files, HKCU key, shortcut removed; `%APPDATA%` kept |
| Reinstall | same | exit 0, 5s; new default path `Programs\Personal Agent`; health 0.1.10; history sessions present; live reply `收到` |
| Data backups | `.e2e-backup/appdata` (11 files), `.e2e-backup/0.1.5` (333 MB) | restore material present |
