# 0.1.10 Followup Evidence Index

日期：2026-12-08
基线：`ba69cc9` → 当前修复提交；候选源码 `064233aa50dd0b8ba8e48fdf805e5536e70fdedd`
原则：当前证据只引用当前源码运行日志；旧日志保留但明确标 stale。

## Current / 可引用

| 项目 | 日志 | 说明 |
|---|---|---|
| CLI 全量（含 WebSocket/token 回归） | `review/b00/logs/0.1.10-followup-full-cli.log` | unittest `Ran 1348 tests`，`OK (skipped=1)`，194.349s |
| 计数对账 | `review/b00/logs/0.1.10-count-audit.log` | discovered 1347，testsRun 1347，skip 1（该日志早于最后新增的 schema 回归；当前 loader 计数 1348） |
| WebSocket 后端 | `review/b00/logs/0.1.10-clean-venv.log` | 隔离 venv 仅按 `uvicorn[standard]` 声明安装；uvicorn 0.56.0，websockets 17.4，ws class 非空，真实握手 2 tests OK |
| 定向审批/patch/daemon | `review/b00/logs/0.1.10-followup-web.log` 等 | Web 142；CLI 相关包含在 full；schema 残留用例通过 |
| B11/B12/B13 focused | `review/b00/logs/0.1.11-m4-focused.log` | 97 tests OK，skipped=1（Windows symlink 权限） |
| Web | `review/b00/logs/0.1.11-m4-focused.log` + `0.1.10-followup-web.log` | 142/142，13 files |
| Electron | `review/b00/logs/0.1.11-app-current.log` | package 0.1.11，38/38 |
| Web build | `review/b00/logs/0.1.11-build-current.log` | 成功 |
| B00 retry | `review/b00/logs/0.1.10-followup-b00.log` | 10 passed |
| 候选构建 | `review/b00/logs/0.1.11-candidate-build.log` | 0.1.11，unsigned，helper/websockets 归档检查 |

## Stale / 不可作为当前通过证据

| 日志 | 原因 |
|---|---|
| `review/b00/logs/m4-review-fixes-targeted.log` | 修复前 stale：90 tests，1 failed，1 skipped（旧 `websockets` 依赖一致性）；已由 current targeted 取代 |
| `review/b00/logs/m4-review-app.log` | Electron 标题为 0.1.7；由 `0.1.11-app-current.log` 取代 |
| `review/b00/logs/m4-review-full-cli.log` | 历史 1322；不是当前源码 |
| `review/b00/logs/0.1.8-review-full-cli-current.log` | 历史 1339；不是当前源码 |
| `review/b00/logs/0.1.9-token-full-cli.log` | 历史 1345；不是当前源码 |
| `review/b00/logs/0.1.10-count-audit.log` | discovered/run 对账 1347，早于最后一条 schema 回归；当前 full 为 1348 |

## 计数说明

- 当前 `unittest.TestLoader().discover('tests').countTestCases()` = **1348**；当前全量 `testsRun` = **1348**，skip=1，failures/errors=0。
- 早前外部 wrapper 的 `DISCOVERED_TESTS=1345` / `Ran 1320` 与当前 loader/runner 不可复现；当前仓库没有该 wrapper 源码。current 对账以本表 full/loader 日志为准，不把 1345 或 1322 当作当前执行数。
- 当前唯一 skip：`test_attachment_tool.AttachmentToolCase.test_symlink_rejected`，原因 `WinError 1314`（当前账户无创建符号链接权限）；junction 拒绝路径已运行。

## 候选

- 源码：`064233aa50dd0b8ba8e48fdf805e5536e70fdedd`
- installer：`dist/installer/PersonalAgent-Setup-0.1.11.exe`
- size：112,949,936 bytes
- SHA-256：`c44bb58100bed87d7e2e8ee4ce8f9ff7639a7f06443b55165b176e30871a4a99`
- Authenticode：NotSigned
- frozen：`websockets` 目录存在，CDP helper 存在；**archive inspection 不等于安装 E2E**
- 未安装、未 push/tag/release。

## 0.1.12 更新（当前）

- CLI full：`review/b00/logs/0.1.12-final-full-cli.log` — **1349 tests OK，skipped=1**，175.901s。
- Web：`review/b00/logs/0.1.12-final-web.log` — 142/142；build `0.1.12-final-build.log`。
- Electron：`review/b00/logs/0.1.12-final-app.log` — package 0.1.12，38/38。
- Frozen daemon health：`review/b00/logs/0.1.12-frozen-health.log` — `/api/health` version 0.1.9。
- 候选：`dist/installer/PersonalAgent-Setup-0.1.12.exe`，112,949,584 bytes，SHA-256 `c2a79aa3bf9782fd96895cea9c11bcc58714170a83f96730989292fe5febdeab`，NotSigned。
- 0.1.11 installer/logs 保留为历史候选证据，不再作为当前候选。
