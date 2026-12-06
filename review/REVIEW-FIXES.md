# Review 阻塞修复报告

日期：2026-12-06
基线：`a2ea403`；修复提交：`7dc6c1d`；候选版本：desktop **0.1.6** / CLI **0.1.3**
状态：**5 项 review 阻塞已修，本地提交；未 push、未 tag、未安装候选包。**

## 1. 修复项

| 发现 | 修复 | 回归 |
|---|---|---|
| 权限闸门缺失/异常 fail-open | `_check_permission` 返回 `permission_unavailable` 拒绝；审批回调不会绕过；handler 不执行 | `test_approval_hook` 缺失/抛异常用例 |
| 下载重定向可达 loopback/内网 | 关闭自动重定向，逐跳验证目标；解析全部 IP，拒绝 loopback/private/link-local/multicast/unspecified/reserved/IPv4-mapped；拒绝 HTTPS→HTTP；连接固定已验证 IP | `test_b10_download_tool` 23 项，含 redirect 到 loopback 目标端 hit=0 |
| allow_always 范围过宽 | daemon 把 allow_always 降级为 allow_once，持久化也只存 once；旧授权忽略并清理；桌面只保留允许一次/拒绝 | daemon/UI/协议测试 |
| 检查点创建与活动 turn 不一致 | create checkpoint 与 restore 一样获取 session lock，活动/streaming 返回 409；不写检查点 | checkpoint 活动 turn/锁用例 |
| requestId 不同 payload 静默复用 | turns 增加 request fingerprint（prompt/mode/model/permission）；同 ID 不同 payload 返回 `request_id_reused`（WS rejected receipt + error），同 payload 幂等 | B07 测试：文本/模式/模型/权限冲突 |

## 2. 验证

| 检查 | 结果 |
|---|---|
| CLI 全量 | **1203 tests OK** |
| Web 测试 | **126 tests / 12 files passed** |
| Electron app | **38 tests passed** |
| Web build | 通过 |
| B00 红测矩阵 | 6 项全部通过 |
| 候选构建 | `PersonalAgent-Setup-0.1.6.exe` 构建成功，未签名、未安装、未发布 |

## 3. 新版本

- `desktop/app/package.json`：`0.1.6`
- `cli/pyproject.toml`：`0.1.3`
- 候选包：`dist/installer/PersonalAgent-Setup-0.1.6.exe`
- 没有 tag、没有 Release、没有替换本机安装版。

## 4. 残余风险

- 下载器仍无法完全消除“公网 IP 作为开放代理/网络层重路由”的理论风险；已做逐跳 IP 校验、IP 固定和 HTTPS 降级拒绝，并保留文档。
- 旧 `turns.request_fingerprint` 为 NULL 时按幂等处理，无法检测旧请求的 payload 变更（保守偏向不重放）。
- 全屏 CLI 审批仍是普通 stdin，未集成 prompt_toolkit 视觉。
- 真实模型、真实搜索、真实 MCP、真实安装包桌面 E2E 仍未执行。
- 候选未签名，安装需 SmartScreen 放行；本轮未安装。

## 5. 结论

Review 的 5 个阻塞项已修复并通过回归；等待 review 新 diff 后再决定是否 push/tag/安装候选包。B11 仍未开始。
