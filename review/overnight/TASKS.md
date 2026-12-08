# Overnight 2026-12-08 Task Board

Baseline: HEAD `4e1ca965` (0.1.12), origin/main `1aebd300`, ahead 35.
Boundaries: local fixtures/synthetic only; no install/sign/push/tag/release; no real services/accounts/user data.

| ID | Queue | Status | Priority | Owner | Verification |
|---|---|---|---|---|---|
| O0 | Baseline/workbench | in_progress | P0 | main | HEAD/status/origin; this board |
| A | B11 Chrome/CDP test stability | in_progress | P0 | BrowserStability | B11 focused + profile/process cleanup |
| B | M4 patch/attachment/approval/retry sweep | in_progress | P0 | SecuritySweep | focused Python/Web/B00 |
| C | Test launcher/count/profile manifest | in_progress | P1 | BuildHarness | JSON summary + baseline/local-browser profiles |
| D | M5 DOCX/XLSX local subset | in_progress | P1 | OoxmlLocal | synthetic reopen/hash/field tests |
| E | Offline benchmark matrix | done (local proxy) | P2 | main | `scripts/offline_cases.py` 9/9; real services not measured |
| F | Build metadata/health/release gate | in_progress | P1 | BuildHarness | build-order tests; frozen metadata/health |
| G | UI health/status synthetic | done (check-only) | P2 | main | existing ws/App/OpsDrawer tests; no new dashboard |

No percentage claims. Status is `planned / in_progress / done / blocked`.
