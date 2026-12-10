# Overnight 2026-12-08 Evidence Index

Baseline HEAD: `4e1ca96`; candidate source: `08a7466e610a9f9a5d6dd3272b1d6c8b4354776c`.
All paths/tests are local synthetic unless noted; no real model/network/MCP/account.

## Current (this run)

| Area | Evidence | Result |
|---|---|---|
| CLI full | `review/overnight/summary-final-8.json`, `logs/summary-final-8.log` | discovered 1424 = testsRun 1424; passed 1423; skipped 1; failures/errors 0; 215.51s; reconciled true |
| Skip | `summary-final-8.json` | `test_attachment_tool.AttachmentToolCase.test_symlink_rejected`; Windows `WinError 1314`; junction path tested |
| B11 focused | `logs/b11-focused-baseline.log` | 29 tests OK |
| B11 sanitized env | `logs/b11-focused-sanitized.log` | 29 tests OK, 3 fresh profiles |
| B11 harness 3x | `logs/b11-harness-3x.log` | 3/3 exit 0; 5 tests each; pipe/origin/no-port/cleanup |
| B11 root-cause repro | `logs/b11-diagnosis.log`, `b11-synthetic-userprofile-repro.json` | Chrome 158 rejects synthetic USERPROFILE; `classification=userprofile_mismatch` |
| B11 missing Chrome manifest | `logs/b11-programfiles-removed.log`, `b11-manifest.json` | 27 run, 25 individual skip IDs (post-fix); no single class skip |
| M4 focused | `logs-focused-integration.log` | 144 tests OK, 2 skips at that point; later full includes additional tests |
| Web | `logs-web-final.log` | 148/148 |
| Electron | `logs-electron-final.log` | 38/38, package 0.1.13 |
| Web build | `logs-web-build-final2.log` | exit 0 |
| B00 retry | `logs-b00-final.log` | 20 passed (P0 scope, cross-session, timeout, receipts, send failure, OOXML) |
| P0 mutations | `logs-mutation-*.log` | 4/4 mutated tests failed as expected |
| write_file junction | `logs-write-junction.log` | 18 file-tool tests OK; real junction-after-resolve rejected |
| M5 OOXML | `logs-ooxml-final.log` | 22/22 OK; synthetic DOCX/XLSX read/write/reopen/security; no os.replace text assertion |
| Build metadata | `cli/tests/test_build_metadata.py`; `logs-build-gate.log` | 20 tests OK; web rebuild order and ooxml gate covered |
| Test summary self-test | `cli/tests/test_test_summary.py` | 7/7 OK |
| Clean install WS | `review/b00/logs/0.1.10-clean-venv.log` (historical, earlier source) | uvicorn 0.56/webockets 17.4; 2 handshake tests OK; not current candidate |
| Candidate build | `logs/candidate-build-0.1.13-final6.log` | HEAD before/after `08a7466`; frozen gate passed incl. ooxmlSafety; unsigned |
| Frozen health | `logs/frozen-health-final5.log` | `/api/health` version `0.1.10` |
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

- Source: `08a7466e610a9f9a5d6dd3272b1d6c8b4354776c`
- Installer: `dist/installer/PersonalAgent-Setup-0.1.13.exe`
- Size: 112,989,488 bytes
- SHA-256: `e03c6257b89d9c13632436674e74cfa5a723c18d73d0b58c101ab4d4613acdbe`
- Authenticode: NotSigned
- **Not installed, not signed, not pushed/tagged/released.**
