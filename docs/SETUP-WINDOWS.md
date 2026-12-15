# Windows 新机器安装指南

本文档说明在一台全新的 Windows 10/11 机器上从零跑起 Personal Agent 的完整步骤：Python 环境、CLI 安装、`.env` 配置、daemon 开机自启计划任务、桌面端启动。

## 1. 安装前置软件

1. **Python 3.11 或更高版本**：从 python.org 安装，安装时勾选「Add python.exe to PATH」。
2. **Git**（可选，用于拉取仓库）：确认 `git --version` 可用。
3. **Node.js 22+ / npm 10+**（仅桌面端开发态与 Web UI 构建需要）。

验证：

```powershell
py --version
node --version
npm --version
```

## 2. 获取代码并创建虚拟环境

```powershell
cd D:\
git clone <仓库地址> 私人agent
cd D:\私人agent
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

如果 PowerShell 禁止执行脚本，可先执行：

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

## 3. 安装 CLI

```powershell
cd D:\私人agent
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e cli
```

安装完成后可验证入口：

```powershell
.\.venv\Scripts\personal-agent.exe --help
```

## 4. 配置 `.env`

在 `cli\.env` 写入本机配置（可从 `cli\.env.example` 复制后修改）：

```powershell
Copy-Item cli\.env.example cli\.env
notepad cli\.env
```

至少确认以下变量：

| 变量 | 说明 |
| --- | --- |
| `MAGPIE_BASE_URL` | 本机 Magpie 网关地址，默认 `http://127.0.0.1:3425/v1` |
| `MAGPIE_API_KEY` | 本机网关占位 Key（默认值即可） |
| `DEFAULT_MODEL` | 默认模型 id；留空时回退 `config.json` → `AGENT_MODEL` |
| `AGENT_MODEL` | 兜底模型，默认 `group/never-stuck` |
| `MODEL_FALLBACKS` | 单轮请求的模型备用链（逗号分隔，可留空） |
| `FALLBACK_MODELS` | 网关巡检自愈备用模型（主模型连续 3 次失败时切到第一个可用模型，默认空 = 不切） |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` | 直连 OpenAI 兼容接口时填写；使用 Magpie 时可留空 |
| `PERMISSION_MODE` | `ask`（默认）、`readonly` 或 `auto` |
| `MAIL_ACCOUNTS` | 邮箱账号 JSON 数组（`user` / `imap_host` / `smtp_host` / 授权码等），不需要邮箱可留空 |
| `NOTIFY_DESKTOP` | `1` 开启桌面通知，`0` 关闭 |
| `PUSH_CHANNELS` | 外部推送渠道（`email` / `bark` / `ntfy` / `feishu`，逗号分隔，默认空 = 不推送） |
| `QUIET_HOURS` | 免打扰时段，例如 `23:00-08:00`，默认空 = 不启用 |
| `DATA_DIR` | 数据目录，默认仓库 `data/`；打包态默认 `%APPDATA%\personal-agent` |

邮箱配置可在桌面端通过「邮箱向导」测试连接：调用 `POST /api/mail/test` 会真实连接 IMAP 验证账号与授权码；预设见 `GET /api/mail/presets`。

## 5. 注册 daemon 开机自启（计划任务）

脚本位置：`scripts\install_windows_tasks.ps1`。以**当前用户**注册一个登录时触发的计划任务 `PersonalAgentDaemon`，执行 `.venv\Scripts\python.exe cli\main.py serve`。

先预览（不修改系统）：

```powershell
powershell -NoProfile -File scripts\install_windows_tasks.ps1 -WhatIf
```

确认输出包含 `Would register` 后正式注册（可重复执行，幂等覆盖）：

```powershell
powershell -NoProfile -File scripts\install_windows_tasks.ps1
```

如需指定解释器：

```powershell
powershell -NoProfile -File scripts\install_windows_tasks.ps1 -PythonPath "C:\Python312\python.exe"
```

卸载计划任务：

```powershell
powershell -NoProfile -File scripts\install_windows_tasks.ps1 -Uninstall
```

也可以手动查看任务：

```powershell
Get-ScheduledTask -TaskName PersonalAgentDaemon | Format-List TaskName, State, Actions
```

## 6. 构建/启动桌面端

### 6.1 构建 Web UI

```powershell
cd D:\私人agent\desktop\web
npm install
npm run build
```

### 6.2 开发态启动 Electron 壳

```powershell
cd D:\私人agent\desktop\app
npm install
npm start
```

Electron 壳会自动拉起本地 daemon（`cli\main.py serve`），并在 `%APPDATA%\personal-agent\daemon\port` 与 `token` 写入连接信息。

### 6.3 打包安装包（可选）

```powershell
cd D:\私人agent
.\.venv\Scripts\python.exe scripts\build_desktop.py --dry-run
.\.venv\Scripts\python.exe scripts\build_desktop.py
```

产物在 `dist\installer\`，安装后可从开始菜单启动 `Personal Agent`。

## 7. 验证与排错

```powershell
# CLI 编译与测试
cd D:\私人agent\cli
..\.venv\Scripts\python.exe -m compileall -q agent tools cli daemon tests main.py
..\.venv\Scripts\python.exe -m unittest discover -s tests -q

# 手动启动 daemon（不带计划任务）
..\.venv\Scripts\python.exe main.py serve --port 0
```

- daemon 日志默认写入 `<DATA_DIR>\agent.log`。
- 端口与令牌文件位于 `<DATA_DIR>\daemon\port`、`<DATA_DIR>\daemon\token`。
- 若计划任务启动失败，先在任务计划程序里查看 `PersonalAgentDaemon` 的最后运行结果，并确认 `-PythonPath` 指向有效的 Python 解释器。
