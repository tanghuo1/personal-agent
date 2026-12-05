# M1 阶段报告：安全与稳定底座

日期：2026-12-05
范围：B01–B05
基线：B00 `1aebd300`；当前 M1 提交 `435633d5`
状态：**M1 回归通过，准备进入 M2（B06）**。未 push/tag/发布安装版。

## 1. 批次与提交

| 批次 | 提交 | 内容 |
|---|---|---|
| B00 | `1263bcd8` | 基线、测试 profile、缺陷红测 |
| B02 | `b40786a0` | 重启额度与稳定窗口分离 |
| B01+B03 | `dd6eaaa2` | MCP 默认保守、真实审批来源、统一 shell 失败/超时证据 |
| B05 | `435633d5` | 工作区边界与诊断工作区检查 |
| B04 | 同 B05 / 已有诊断 | 诊断面板 + 工作区来源/可写性；设置向导未新建独立 UI |

## 2. 关键修复

- **B01**：所有 MCP 工具注册为 `mutating=True, confirm_required=True`；模型 `confirm=true` 不再授权；CLI 终端审批回调、daemon UI 审批、审批作用域 contextvar；readonly/plan/ask 受控。
- **B02**：滚动 5 分钟重启账本不因短暂健康清零；连续健康 60s 才 `markStable`；1/2/4s 退避与手动重试保留。
- **B03**：shell 超时/非零退出返回 `ok=false`，保留 exit code、stdout/stderr、truncated、duration、cwd、error_code、retryable、side_effect_state；桌面错误卡展示结构化字段。
- **B05**：打包态默认工作区改为 `Documents/Personal Agent`，失败回退 `<data>/workspace`，绝不回退用户主目录；`PERSONAL_AGENT_WORKSPACE` 覆盖；诊断新增工作区来源/存在/可写。

## 3. 回归结果

| 检查 | 结果 | 日志 |
|---|---|---|
| CLI 全量 | **1144 tests OK**，exit 0，95s | `review/b00/logs/m1-full-cli.log` |
| Web 测试 | **114 tests / 12 files passed**，exit 0 | `review/b00/logs/m1-web-tests.log` |
| Web 构建 | exit 0 | `review/b00/logs/m1-web-build.log` |
| Electron app | **38 tests passed**，exit 0 | `review/b00/logs/m1-electron-tests.log` |
| 桌面构建 | 见 `m1-desktop-build.log` | 生成 0.1.5 安装包，未发布 |

## 4. B00 红测矩阵（M1 后）

| 红测 | 结果 |
|---|---|
| MCP 权限 | **PASS**（B01） |
| CLI confirm 来源 | **PASS**（B01） |
| 重启额度 | **PASS**（B02） |
| shell 超时 | **PASS**（B03） |
| 检查点/模型历史一致性 | 仍失败，归 B08 |
| 整轮重试副作用 | 仍失败，归 B07 |

## 5. 残余风险

- MCP 全部工具（包括真正只读）在 ask 模式都要审批；无只读 allowlist，保守但会增加打扰。
- 全屏 CLI 审批使用普通 stdin，未做 prompt_toolkit 视觉集成；无 TTY 自动拒绝。
- 超时审批线程超时后，迟到的 stdin 行可能被后台 reader 消耗（默认不启用超时）。
- B04 只做到诊断/工作区可见，没有独立首次启动设置向导。
- 真实 MCP、真实搜索、真实桌面 UI E2E 未执行；M1 是离线/单测/构建回归。

## 6. 下一步

按计划进入 M2：B06 任务记录/预算/取消 → B07 幂等/安全重试/未知结果 → B08 消息统一/会话恢复/迁移。
