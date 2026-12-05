# M1–M3 连续执行总结（B00–B10）

日期：2026-12-05
状态：**B00–B10 本地完成，等待统一 review。未 push、未 tag、未发布安装版。**
基线：`1aebd300`（desktop 0.1.5 / CLI 0.1.2）。当前 HEAD：`195be0db`。

## 1. 提交清单

| 批次 | 提交 | 主题 |
|---|---|---|
| B00 | `1263bcd` | 基线、测试 profile、缺陷复现 |
| B02 | `b40786a` | 重启额度与稳定窗口分离 |
| B01+B03 | `dd6eaaa` | MCP/CLI 真实审批 + 结构化工具失败 |
| B05+B04 | `435633d` | 工作区边界与诊断 |
| M1 报告 | `3b2d970` | M1 回归记录 |
| B06 | `bd89048` | Run 记录、工具预算、paused_budget |
| B07 | `5c4defd` | 请求幂等、outcome_unknown、重试保护 |
| B08 | `7f7049f` | 检查点同时恢复模型历史 |
| B10 | `e440b36` | 受控下载与产物卡片 |
| B09 | `195be0d` | 引用约束与调研/报告闭环 |

## 2. 关键结果

- **B01**：MCP 工具默认 `mutating/confirm_required`；模型 `confirm=true` 不再授权；CLI 终端审批 + daemon UI 审批；readonly/plan/ask 回归。
- **B02**：5 分钟滚动重启额度不因短暂健康清零；连续健康 60s 才重置。
- **B03**：shell 超时/非零退出 `ok=false`，保留退出码、输出、时长、错误码、可重试、副作用未知状态；桌面错误卡展示。
- **B05**：打包默认工作区收窄到 `Documents/Personal Agent`，失败回退 `<data>/workspace`；诊断显示来源/存在/可写。
- **B06**：`turns` 作为 Run 记录；`/api/runs`；工具预算默认 12；耗尽标记 `paused_budget`；任务页签显示运行记录。
- **B07**：重复 `(sessionId, requestId)` 返回原 run；中断 run 标 `outcome_unknown`；已有成功副作用时禁止“重试上一条”。
- **B08**：检查点保存/恢复 `history.json`；UI events 与模型历史一起回退；旧检查点给 warning。
- **B09**：系统提示要求只引用真实抓取来源、区分事实/推断；本地 fixture 跑通搜索→抓取×2→写报告→回读（5 次工具，预算 12，不暂停）。
- **B10**：`download_url` 流式下载到 `workspace/artifacts`，大小/类型/超时/HTML/路径限制，SHA-256 + 原子落盘；桌面产物卡；下载列入重试副作用保护。

## 3. 最终回归

| 检查 | 结果 | 日志 |
|---|---|---|
| CLI 全量 | **1185 tests OK**，exit 0 | `review/b00/logs/final-full-cli.log` |
| Web 测试 | **124 tests / 12 files passed** | `review/b00/logs/final-web2-tests.log` |
| Web 构建 | exit 0 | `review/b00/logs/final-web2-build.log` |
| Electron app | **38 tests passed** | `review/b00/logs/final-app2-tests.log` |
| 桌面构建 | exit 0；生成 0.1.5 安装包（候选） | `review/b00/logs/final-desktop-build.log` |

B00 红测矩阵最终全部通过：
MCP 权限、CLI confirm、shell 超时、检查点/历史一致性、重启额度、整轮重试副作用。

## 4. 已有验收证据

- B09：`cli/tests/test_b09_research_flow.py`，本地 HTTP fixture，5 次工具调用，报告写读回，预算 `used=5/exhausted=false`。
- B10：`cli/tests/test_b10_download_tool.py`，本地 `http.server`，16 项；成功、大小上限、HTML、路径穿越、覆盖、超时、权限、注册表契约。
- B06：6 次工具调用完成；预算耗尽 `paused_budget`；取消不重放。
- B07：重复 request 只产生一个 run；恢复 `outcome_unknown`；重试保护。
- B08：checkpoint 回退 events + history；legacy checkpoint warning。

## 5. 残余风险与未完成

1. **B06 是最小任务模型**：`turns` 即 Run；没有独立 Step/Attempt 表、预算续跑/扩预算、任务级审批等待状态。
2. **B07 并发窗口**：两个真正同时到达的重复请求，在首个 turn 插入前仍可能拿到 BusyError；不会产生第二次执行。
3. **B08 非原子边界**：SQLite 与 history 文件无法同一事务；实现有回滚/补偿，但崩溃窗口仍存在。
4. **B09/B10 未做真实网络**：本地 fixture 证明工作流和契约，不代表真实搜索、真实站点、真实大文件下载已验收。
5. **B10 无产物数据库**：只有文件与工具卡元数据，未建 Artifact 表/打开目录 IPC。
6. **MCP 全量审批**：所有 MCP 工具（含只读）在 ask 模式都需审批，暂无只读 allowlist。
7. **CLI 全屏审批**：使用普通 stdin，未做 prompt_toolkit 视觉集成；超时 reader 可能消费迟到输入。
8. **B11 未开始**：浏览器自动化、真实账号、表单提交不在本次授权内。
9. **候选安装包未发布、未安装**：本机仍为 0.1.5；B10/B09 等新功能未进入正式安装版。

## 6. 结论

B01–B10 的最小闭环已实现并通过现有测试与构建；但没有把本地 fixture 测试冒充真实任务验收。等待 review 后再决定是否发候选安装版、补真实环境 E2E，以及是否进入 B11。
