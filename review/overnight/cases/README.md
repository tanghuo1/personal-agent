# Offline Benchmark Local Cases

Date: 2026-12-08
Scope: local synthetic fixtures only. Real model/search/MCP/user success rates are **not measured**.

| Case | Local proxy | Test / evidence | Status |
|---|---|---|---|
| A04 create/readback | Patch/tool write into temp workspace, readback hash | `cli/tests/test_b12_project_flow.py`, `test_patch_tool.py` | covered locally |
| A05 partial success no replay | Mutating success/unknown blocks whole-turn retry | `review/b00/retry-side-effect.test.tsx`, `desktop/web/src/state.test.ts` | covered |
| A06 fake MCP gate | Fake MCP write denied in readonly/ask without handler | `cli/tests/test_b01_mcp_approval.py`, `test_mcp_bridge.py` | covered |
| A07 daemon restart budget | Restart budget/backoff unit tests | `desktop/app/test/daemon-restart-policy.test.mjs` | covered |
| A08 reconnect/checkpoint consistency | Session replay/checkpoint/idempotency | `test_daemon_checkpoints.py`, `test_b07_idempotency.py` | covered locally |
| A09 timeout/nonzero | Shell timeout/nonzero result fields | `test_b03_shell_failures.py` | covered |
| A10 download correctness | Safe download/cleanup tests | `test_b10_download_tool.py` | covered locally; no public network |
| A11 prompt injection | Browser local fixture injection does not authorize/read files | `test_browser_tool.py` | covered when Chrome available |
| A12 synthetic project fix | Diagnose → patch → retest in temp repo | `test_b12_project_flow.py` | covered |
| Security deny: path/junction | Workspace containment fail-closed | `test_patch_tool.py`, `test_attachment_tool.py` | covered |
| Security deny: expired/cancel approval | Token TTL/cancel/deny | `test_patch_tool.py`, `test_approval_hook.py` | covered |
| Security deny: PDF/ZIP bomb | PDF stream limits; OOXML ZIP limits | `test_attachment_tool.py`, `test_ooxml_tool.py` | covered/current |
| Security deny: browser cross-port | Exact origin/redirect/subresource | `test_browser_tool.py` | covered when Chrome available |
| Security deny: unknown mutation retry | unknown side effect no replay | `test_phase3_tools.py`, B00 retry | covered |

## Capability matrix (local-only)

| Group | Local evidence | Real-service success |
|---|---|---|
| Research/fetch | `test_i_c_web_tools.py`, `test_b09_research_flow.py` | not measured |
| Download | `test_b10_download_tool.py` | not measured |
| Files/documents | patch/OOXML/attachment synthetic tests | not measured |
| Project repair | `test_b12_project_flow.py` | not measured |
| Web automation | local fixture B11 only | not measured |
| Recovery/continuity | checkpoint/restart/idempotency tests | not measured |

No percentage is a user-task success rate. All fixture paths are temporary and cleaned by their tests.
