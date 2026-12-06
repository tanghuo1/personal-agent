# Review 第二轮阻塞修复报告

日期：2026-12-06
基线：`ae92cae`；本轮修复后候选仍为 desktop **0.1.6** / CLI **0.1.3**
状态：**3 项残余 review 修复已完成；未 push、未 tag、未安装候选包。**

## 修复项

| 发现 | 修复 | 回归 |
|---|---|---|
| `fetch_url` 可读 loopback/私网 | 新增共享 `outbound_policy`；逐跳校验、拒绝 loopback/private/link-local/multicast/unspecified/reserved/IPv4-mapped、HTTPS→HTTP、localhost；固定已验证 IP；最大 5 跳 | `test_i_c_web_tools`、B09 fixture、B10 下载测试 |
| 子代理 `allowed_tools` 执行端缺口 | 权限检查把 `allowed_tools` 判断放到非 mutating 快速放行之前；伪造 `spawn_subagent` 被拒且 handler=0 | `test_w3_plan_subagent` |
| 整轮重试未知/写入工具未保护 | `side_effect_state=unknown` 也阻止重试；`add_todo/complete_todo/download_url/MCP` 纳入副作用分类；UI 显示“请先核对实际状态” | state/App/B00 retry tests |
| CLI `allow_always` 语义 | 共享 `_approve_tool_call` 将 `allow_always` 降级为 `allow_once`；CLI 不再产生持久授权 | `test_approval_hook` |
| 检查点回滚 IO 窗口 | 恢复前若旧 history 读取失败，直接 500 且不写 DB/history；commit 失败仍恢复旧 bytes | checkpoint 故障注入测试 |
| 旧 request 指纹不可核对 | `/api/runs` 增加 `fingerprintKnown`，旧记录显示“旧记录（无法核对请求内容）” | b07/ops/drawer tests |

## 验证

| 检查 | 结果 |
|---|---|
| CLI 全量 | **1220 tests OK** |
| Web 测试 | **130 tests / 12 files passed** |
| Electron app | **38 tests passed** |
| Web build | 通过 |
| B00 红测矩阵 | 6 项全部通过 |
| 候选构建 | `PersonalAgent-Setup-0.1.6.exe` 重新构建成功；未签名、未安装、未发布 |

日志：`review/b00/logs/review2-full-cli.log`、`review2-web-tests.log`、`review2-app-tests.log`、`review2-candidate-build.log`。

## 残余风险

- 出站策略仍无法完全消除公网开放代理/网络层重路由风险；已逐跳校验、固定 IP、拒绝降级。
- 旧 fingerprint 为 NULL 的 run 无法核对内容，UI 已明确标记。
- 全屏 CLI 审批仍是普通 stdin；候选未签名，真实安装/模型/搜索/MCP E2E 未执行。
- B11 未开始。

## 结论

本轮 3 项 review 阻塞及追加的检查点/旧指纹/CLI 语义项已修复；等待 review 新 diff 后再决定 push/tag/安装候选。**不开始 B11。**
