# 隔离 profile 打包生命周期 E2E — Portable 0.1.13

日期：2026-12-10
执行方：主评审（本机实跑，非 44544 转述）
候选：`desktop/app/release/PersonalAgent-Portable-0.1.13.exe`
SHA-256：`6ea53533eba0f5aa056755eb8e422d8e21e751c1dbb83c44b8b6940a1bc6510a`
安装包（未使用于本报告）：`dist/installer/PersonalAgent-Setup-0.1.13.exe` = `82be7a07…9300`，size 112,990,023，NotSigned

## 为什么用 Portable 而不是安装器

预检发现本机已安装 **Personal Agent 0.1.5**：
- 程序目录 `C:\Users\aaa\AppData\Local\Programs\PersonalAgent\`
- HKCU 卸载键 `18eca414-5fa0-54e3-84e8-8403ff14fc86`（Publisher tanghuo1）
- 日常数据 `%APPDATA%\personal-agent\`：Magpie 网关 127.0.0.1:3425、模型 `opencode-zen/deepseek-v4.1-flash-free`、1 个会话、agent.log/shell.log

0.1.13 与 0.1.5 共享同一 `appId`（`com.personal-agent.desktop`），NSIS 卸载键 GUID 由 appId 派生 → **安装/卸载 E2E 会覆盖同一个注册表键**，无法真正隔离。经所有者确认改走：**先 Portable 验证运行时，通过后再升级日常安装**。

已备份 0.1.5 程序目录到 `D:\私人agent\.e2e-backup\0.1.5`（333 MB，`Personal Agent.exe` SHA-256 与源一致 `5c53fc33…c9bd`）。

## 结果

| 步骤 | 结果 | 证据 |
|---|---|---|
| 候选 SHA-256 / size | PASS | `82be7a07…9300` / 112,990,023 |
| Mark-of-the-Web | 无（本地构建） | `Get-Item -Stream *` 仅 `:$DATA` |
| 隔离启动（APPDATA/LOCALAPPDATA 重定向） | PASS | 数据全落 `.e2e-profile`；日常 `%APPDATA%` 7 项未变 |
| Electron 主进程 + daemon 启动 | PASS | 6 进程：1 portable 包装 + 4 Electron + 1 `personal-agent` |
| `/api/health` | PASS | `{"ok":true,"pid":40316,"version":"0.1.10","protocol":1}` |
| WS 握手 hello | PASS | `welcome`，protocol 1，capabilities `[stream, reasoning, tool_events, approval, abort, replay]` |
| WS subscribe + snapshot | PASS | `{"type":"snapshot","sessionId":"e2e-session","isStreaming":false,"pendingApprovals":[]}` |
| daemon 崩溃自愈 | PASS | 强杀 40316 → 自动重启 64148，新端口 4247，health 正常 |
| 空工作区工具往返 | NOT VERIFIED | 协议无“直连工具”消息；prompt 必经模型，受“不连真实服务”约束无法触发 |
| 审批卡片往返 | NOT VERIFIED | 同上，需真实工具调用才会产生审批 |
| 优雅退出清场 | PARTIAL | 见下 |
| 卸载/清理 | NOT RUN | 未安装（改用 portable），无卸载对象 |
| 升级/回滚 | NOT RUN | 待阶段二 |

## 优雅退出：结论与证据

- 关闭窗口（WM_CLOSE）→ **进程全部保留**：设计如此，关闭即最小化到托盘；`main.mjs:560` 有 `if (!quitting && tray)` 拦截，`tray` 在 596 行创建。
- 强行 `Stop-Process -Force` 主进程 → daemon 与 Electron 辅助进程残留：**绕过 `before-quit`**，不是产品缺陷，是测试方法错误。
- `before-quit`（main.mjs:1318-1331）与 `session-end`（1352-1367）两条清场路径**代码存在**：`event.preventDefault()` → `shutdown()` → `daemonProcess.stopAndWait()` → `signalTree(pid, true)` → taskkill `/T /F`。
- 外部无法可靠触发这两条路径：无 CLI quit 标志（`grep process.argv` 为空），WM_ENDSESSION 对 Electron 不生效，托盘菜单点击需要真实鼠标事件。
- 因此「优雅退出不留孤儿」**只能由代码走读支持，未获运行时证据**。记为 PARTIAL，不写成 PASS。

## 关键判定

- **运行时打包链路可用**：Electron 能从 `app.asar` 拉起冻结 daemon，health/WS/订阅/崩溃自愈全部工作。
- **安装器本体仍未验证**：NSIS 安装、卸载、注册表写入、开始菜单、SmartScreen 均未跑（因与日常 0.1.5 冲突）。
- **未验证项不是失败**：工具往返与审批需要真实模型，属于既定禁区。

## 下一步（需所有者决定）

A. 升级日常安装到 0.1.13（覆盖 0.1.5，保留 `%APPDATA%` 数据；回滚靠本报告备份）。
B. 先补 NSIS 安装/卸载 E2E（需临时移除或改名日常 0.1.5 的注册表键，风险更高）。
C. 保持 0.1.5 日用，暂不升级。
