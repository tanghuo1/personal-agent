# Personal Agent 0.1.13 最终总结

日期：2026-12-10
范围：本轮 68d299f..5f0911c 可复核链；候选安装包 final11。

## 1. 结论

- **一句话：自用功能已具备，安装包可用性验证尚未执行；签名经所有者决定不再阻塞。**
- 候选：desktop **0.1.13** / CLI **0.1.10**
- 文件：`dist/installer/PersonalAgent-Setup-0.1.13.exe`
- size：**112,990,023 bytes**
- SHA-256：`82be7a0748c4b70c4e9546e200b69d3db9c0ca022d1b927ec86f6198e6d39300`
- Authenticode：**NotSigned**（所有者决定：自用、不签名；2026-12-10）
- 构建 HEAD：`5f0911cf86aa17d4f04e7382e1e78510476db929`
- 构建日志：`review/overnight/logs/candidate-build-0.1.13-final11.log`
- **安装 E2E 未跑**；未 push/tag/release。

## 2. 本轮可复核的八轮修复

| 批次 | 问题（一句话） | 提交 SHA | 验证 |
|---|---|---|---|
| R4 P0/P1/P2 | rejected 回执未按 session/request 隔离；retry/超时/OOXML 回归不足；write_file 父目录 TOCTOU、web dist 陈旧、冻结 gate 未含 OOXML | `fa4c114` `6eacedf` `34036fb`（兼容修复 `08a7466`） | state 29→31，B00 14→20，CLI 1418/1417/1，OOXML 22 |
| R5 abort 窗口 | abort-intent 把 activeRequestId 清空，Busy rejected 会误杀仍在跑的 R1 | `0c775d8` `b0853c0` `8cd26f6` | state 36，B00 23，CLI 1425/1424/1，write_file junction 19/19 |
| R6 reset 死锁 | 快照 lastSeq 重置后 abortSentFor 残留，新 prompt 被拒后 UI 永久“生成中” | `2969e3b` `dfcc433` | state 40→44，B00 25→26，CLI 1425/1424/1 |
| R7 P0 认领 | turn.start 只按最后同文本块认领，旧回合可误认领新回合/未知 requestId 抢块 | `2e7db50` | state 44，B00 25，旧逻辑/无认领/无去重变异失败 |
| R7 P1+补丁 | 空闲快照把乐观回合误置 false；text 回退跨 requestId 误认领 | `fcc372b` `ed4c2bc` | state 49，B00 26，CLI 1425/1424/1 |
| R8 P0 | hasOptimistic 未排除 rejected，空闲快照复活已拒 prompt | `93f1a4b` | state 51，B00 27，移除 `!rejected` 变异失败 |
| R8 P1 | 重试/“生成中”被裸 isStreaming 锁死；orphan streaming 无 activeRequestId | `a5634ae` | state 51，B00 28，回退门控变异失败 |
| R9 P0 | error 先于 turn.start 时未认领乐观块仍可被空闲快照复活 | `5f0911c` | state 53，B00 30，移除标记/误标已认领块变异失败 |

### git log 全链

```text
5f0911c fix: reject unclaimed optimistic blocks on pre-turn.start error
25fc2bf docs: record round-8 rejected-idle and retry-gate final10
79039e1 docs: record rejected-idle fix and live-turn retry gate
a5634ae fix: gate retry and 生成中 on the live-turn predicate
93f1a4b fix: do not revive rejected prompts on idle snapshots
5b13b4a docs: record round-7 claim fix and final9 candidate evidence
5120dbc docs: rewrite idle-snapshot and turn.start claim evidence
ed4c2bc fix: restrict text fallback to turn.start without requestId
fcc372b fix: keep optimistic prompts streaming through idle snapshots
2e7db50 fix: claim turn.start user block by requestId before text
21b2081 docs: correct idle-snapshot side effect 2 per probe
ae7c05a docs: record round-6 reset fix, idle-snapshot flicker and final8
ebbbc95 docs: correct reset residual direction and define B14/B15 gates
dfcc433 fix: replace activeRequestId on every new turn.start
2969e3b fix: clear abortSentFor when a snapshot resets or ends the turn
eac9568 docs: record round-5 abort fix and final7 candidate evidence
8cd26f6 fix: lstat-check write_file parent immediately before open
b0853c0 test: assert abort-intent cannot send a second abort
0c775d8 fix: keep aborted turns streaming through Busy receipts
8afd68a docs: record round-4 fixes, frozen gate and final5 candidate evidence
08a7466 fix: keep state tests compatible with ES2021 lib
34036fb fix: close write_file parent TOCTOU and audit build/runtime boundaries
6eacedf test: cover cross-session retry, timeout, receipts, send failure and OOXML
fa4c114 fix: scope rejected receipts to session and active request
```

报告提交紧随本文件，不改变候选源码。

## 3. 当前测试结果

| 套件 | 结果 |
|---|---|
| CLI full `summary-final-13` (`--profile local-browser`) | **1425 discovered / 1425 run / 1424 passed / 1 skipped / 0 failures / 0 errors**，358.59s |
| 唯一 skip | `test_attachment_tool.AttachmentToolCase.test_symlink_rejected`：Windows 当前账户无创建 symlink 权限（`WinError 1314`）；junction 路径已单独测试 |
| OOXML | **22/22** |
| Web | **170/170** |
| B00（App 级重试/审批/流状态） | **30/30** |
| Electron | **38/38** |
| Web build | **exit 0** |
| 冻结 health | `/api/health` → `{ok:true, version:"0.1.10", protocol:1}` |
| 冻结 gate | **OK**；含 `ooxmlSafety`（`_verify_output_parent`、`link_rejected`、错误文案） |

## 4. 剩余风险

| 现象 | 后果 | 可达性 | 为何不修 |
|---|---|---|---|
| 旧 daemon 完全不发 `requestId` 时，turn.start 只能按同文本认领 | 两个同文本并发回合可能认领错/等待认领 | 仅旧 daemon 兼容路径；protocol-v1 带 requestId 的路径已不可达 | 为兼容旧 daemon 保留 text 回退；移除会破坏旧版本 |
| OOXML `_verify_output_parent` 最后 check 与 `os.link` 非原子 | 极窄窗口内父目录被换 junction，硬链接可能越界 | 真实 junction 测试覆盖 check 前替换；最后指令窗口未复现 | Windows 没有可移植的“目录句柄相对 no-replace 链接”API；需重写平台层 |
| `_write_atomic` 按路径清 `.tmp`，且未 fsync 父目录 | 崩溃可能丢目录项；同目录恶意换路径可能在清理时删别的文件 | 需要同目录竞态/崩溃时序；合成测试未覆盖 | 需要平台句柄 API 与崩溃测试；当前临时名随机且同目录 |
| write_file lstat 复核与 `open()` 之间仍有窗口 | 最后 lstat/open 间隙父目录被换 junction 可越界 | 真实 junction-after-verify 测试覆盖复核前替换；最后指令窗口未复现 | 可移植 `open()` 无 `openat`/目录句柄等价物；lstat 只能收窄 |
| 无活跃回合时允许重试 | 可能向服务端发一个实际正在跑的会话请求 | 重试仅在无 activeRequestId 时放行；服务端 Busy/requestId 冲突/幂等检查兜底 | 这是为修复“永久禁用重试”选择的恢复行为；不做本地重放保证 |
| 重连快照与本地 abort 标记竞态 | 空闲快照先于 turn.end 到达时，本地清 active/abort，服务端可能仍在收尾 | 需要断开/重连与回合结束交错 | 快照是服务端权威；abort 已发出，新 prompt 由 Busy 拒绝；turn.end/error 最终收口 |

## 5. 日用可用性判定

### 什么能用

- 本地 daemon + WebSocket 桌面壳；会话列表、流式事件、快照/重连续传。
- 本地工具：读/写/编辑文件、shell、待办、审批卡片（单次批准）、重试/停止、检查点、错误卡片。
- 本地 OOXML DOCX/XLSX 子集读写（无 OCR、无复杂格式、无公式重算）。
- 离线/合成环境的搜索、下载、浏览器 local fixture 测试路径（真实服务未验证）。
- B00–B13 范围内的本地安全边界、workspace containment、下载/抓取出站校验。

### 什么没验证

- 真实模型、真实搜索、真实 MCP、外站、账号登录。
- 安装器安装、卸载、升级/回滚、Electron/daemon 打包生命周期 E2E。
- B14/B15（判定标准已写入 RELEASE-CHECKLIST，状态 **NOT STARTED**）。
- 真机 Office/PDF/用户文件。

**结论：自用功能可用，但安装 E2E 未跑；是否先装由所有者决定。**

## 6. 下一步选项

| 选项 | 做法 | 代价 | 风险 |
|---|---|---|---|
| A 直接安装试用 | 在隔离 Windows profile 安装 final11，记录启动/WS/health/空工作区/审批/退出 | 约 30–60 分钟 | 未签名 SmartScreen；安装/卸载问题只能在试用中暴露；不得连真实账号/服务 |
| B 先补安装 E2E 再装 | 按 RELEASE-CHECKLIST 在隔离 profile 跑完整生命周期并出记录，再决定日常安装 | 约 1–2 小时 | 低；仍不连接真实模型/账号 |
| C 继续攒功能 | 暂不安装，继续 B14/B15 或功能开发 | 高时间成本 | 安装路径持续未验证，后续改动可能加大安装回归面 |

建议：**B**。若希望尽快自用且能接受未签名与安装未验证，选 A；不建议在未做安装 E2E 的情况下直接作为唯一日用环境。

---

本文件不是发布声明；安装、签名（已由所有者接受）、真实服务验证均以 RELEASE-CHECKLIST 为准。

## 7. 交付记录

- 代码修复提交：`5f0911c`（R9 error 标记）；本轮完整代码链见第 2 节 git log。
- 证据提交：`2313e2cdc0`（报告、证据索引、RELEASE-CHECKLIST、final11 日志）。
- 本报告文件随后的 docs 提交；候选产物仍对应构建 HEAD `5f0911c`，不因 docs 提交改变。
