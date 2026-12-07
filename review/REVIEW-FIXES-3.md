# Final Review 两项 Important 修复报告

日期：2026-12-07
基线：`0f0533ac`；修复后候选仍为 desktop **0.1.6** / CLI **0.1.3**
状态：**两项 Important 已修复；未 push、未 tag、未安装候选。**

## Important 1：出站代理语义

**决定：`fetch_url` / `download_url` 明确为 direct-only；不静默绕过组织代理。**

- `outbound_policy` 暴露 `OUTBOUND_MODE="direct-only"`、代理环境变量清单和统一提示。
- 检测 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY`，大小写不敏感；只报告变量名与是否非空，**不输出代理 URL、用户名或密码**。
- 新增 `outbound` 诊断检查：
  - 无代理变量：`ok`，`mode=direct-only`；
  - 检测到代理变量：`warn`，列出变量名并提示“工具出站固定直连，环境代理不会生效；需配置直连或明确接受 direct-only”。
- README 和桌面 README 已写明该策略；模型网关/公网搜索的代理配置是另一套，不受此 transport 影响。
- 未实现“代理仍保证目标 IP 校验”的模式；避免在未验证代理链的情况下引入 SSRF 绕过。

## Important 2：mutating handler/MCP 异常传播 unknown

- `graph._execute_tool`：
  - mutating handler 抛异常或返回畸形结果 → `side_effect_state="unknown"`、`retryable=false`、`error_code=handler_exception`/`invalid_result`；
  - 只读工具同类异常 → `side_effect_state="none"`；
  - 权限拒绝、schema/参数失败、未知工具发生在 handler 之前 → 显式 `side_effect_state="none"`。
- `mcp_bridge._make_handler`：超时 → `mcp_timeout`，其他调用/传输异常 → `mcp_transport_error`；均 `side_effect_state="unknown"`、`retryable=false`。MCP 远端可能已执行写操作。
- `tool_end` 事件携带同一 `data`，桌面 `errorData` 保留状态；整轮重试阻断条件生效。
- 回归覆盖 graph、MCP、Web 状态谓词和 B00 真实 App 重试流程：mutating 异常/MCP 超时阻止重发，只读异常允许重试。

## 验证

| 检查 | 结果 |
|---|---|
| CLI 全量 | **1234 tests OK** |
| Web | **134 tests / 12 files passed** |
| Electron app | **38 tests passed** |
| Web build | 通过 |
| B00 红测矩阵 | 6 项通过；retry 6 项通过 |
| 候选构建 | 0.1.6 重新构建；未签名、未安装、未发布 |

日志：`review/b00/logs/review3-*.log`。

## 残余风险与未决

- 直连策略在企业强制代理网络中可能导致联网失败；现在通过诊断明确提示，且不会静默绕过网络政策。真实企业代理环境未实测。
- HTTPS 真实 TLS/SNI 固定 IP 行为仍只有单测，没有测试证书 E2E。
- 候选 app 与 daemon/Web 版本匹配、隔离安装、基础桌面生命周期仍未跑。
- 真实模型、真实搜索、真实 MCP 未验收；B11 未开始。
- 候选未签名，安装会遇到 SmartScreen。

## 结论

两项 Important 已按“安全直连 + 明确提示”和“异常即 unknown”处理。仍 **NO-GO for 公开/日用发布**；等待新一轮 review 后，再按用户明确同意进入隔离测试 profile 的候选 UI 验证。不 push、不 tag、不安装、不开始 B11。
