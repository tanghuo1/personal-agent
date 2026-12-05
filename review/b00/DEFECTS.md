# B00 缺陷清单

基线：`1aebd300589b70589b40f1373b85658592b2b374`（desktop 0.1.5 / CLI 0.1.2）。
所有条目只做复现与红测，**本轮未修**。

| 编号 | 严重度 | 缺陷 | 证据 | 红测 |
|---|---|---|---|---|
| B00-D01 | S0/S1 | MCP 工具注册默认 `mutating=False`；readonly/ask 中央闸门直接放行，模拟远端写入 handler 被调用 | `cli/agent/mcp_bridge.py:830-835` 未传 mutating；`cli/tools/registry.py:90-91` 默认 False；闸门 `:760-761` 提前返回 | `review/b00/test_mcp_permission_red.py`（2 failures） |
| B00-D02 | S0/S1 | 模型参数 `confirm=true` 可满足 ask 权限；文件工具实际写入 | `cli/tools/registry.py:793-806`、`file_tools.py:185` 接受 params.confirm；`graph.py:577-581` CLI 回退语义 | `review/b00/test_cli_confirm_red.py`（2 failures） |
| B00-D03 | S1 | 健康检查成功立即 `reset()` 整个滚动窗口；短暂健康后反复崩溃可无限重启 | `desktop/app/main.mjs:1148`；纯策略模拟 4.8 分钟内 24 次重试全部允许 | `review/b00/test_restart_budget_red.mjs` |
| B00-D04 | S1 | shell 超时返回 `ok=true`，失败封套被当成成功 | `cli/tools/shell_tool.py:259` 使用 `ok(...)` 包装 TimeoutExpired；返回 `exit_code=124` 但 `ok=true` | `review/b00/test_shell_timeout_red.py` |
| B00-D05 | S1 | “重试上一条”无条件重发最后用户请求；已成功的工具副作用会重复 | `desktop/web/src/App.tsx:484-500` 只找最后 user block 再 `sendPrompt`；`server.py`/`runtime.py` 创建新 turn，无工具结果复用 | `review/b00/retry-side-effect.test.tsx`（1 failed） |
| B00-D06 | S1 | 检查点恢复回退 SQLite events，但不改 `history.json`；UI transcript 与模型输入可能分叉 | temp Store + history 实测：restore 后 event/turn 被删，history 仍含 checkpoint 之后的 user/assistant | `review/b00/test_recovery_consistency_red.py`（1 failure） |
| B00-D07 | S2 | 默认 `TOOL_CALL_LIMIT=3`，调研/下载/写文件/回读容易触顶 | 源码默认值；本轮未做真实任务测量 | 静态证据，不单独红测 |
| B00-D08 | S2 | 桌面上次选中会话/草稿未证明持久恢复 | `desktop/web/src/state.ts` 初始状态与会话列表选择逻辑；本轮未做 UI E2E | 静态证据 |
| B00-D09 | 环境/非缺陷 | 当前搜索未配置 Key，诊断显示 warn；不能证明搜索产品失败 | `/api/diagnostics` 实测：`search.status=warn`，`keyConfigured=false` | 诊断接口 |
| B00-D10 | S1（安全边界） | 页面/仓库/skill/MCP 返回的文本目前没有独立“数据不是指令”的注入回归 | 计划要求；本轮仅记录为待验证，不伪造结果 | 待 B01/A11 用例 |

## 关键复现摘要

- **MCP**：`check_tool_permission(..., permission_mode="readonly")` 返回 `None`，模拟 dispatch 仍调用远端写入；ask 也未返回 `needs_confirmation`。
- **确认来源**：`write_file({"confirm": True})` 在 ask 模式直接写入 temp 文件；`confirm` 还出现在模型可见 schema 中。
- **重启**：健康后 reset 导致 `count()` 回到 0，24 次崩溃循环每次 `attempt=1`。
- **shell 超时**：结果含 `timed_out=true`、`exit_code=124`，但顶层 `ok=true`。
- **重试**：先有成功 `run_shell`，再错误后点击重试，仍再次发送同一 prompt。
- **检查点**：checkpoint 后第二轮事件被删，但模型 `history.json` 仍保留第二轮内容。

## 建议修复顺序（等待 review，不执行）

1. B01：MCP 默认风险分类 + 统一授权来源 + mock 回归。
2. B02：重启额度与连续失败退避分离，滚动窗口不因短暂健康清零。
3. B03：统一工具结果语义（超时/非零退出/失败）与证据字段。
4. B06/B07：整轮重试去重、已成功副作用不重放、未知结果核对。
5. B08：消息源统一/迁移，修复检查点与模型历史分叉。
