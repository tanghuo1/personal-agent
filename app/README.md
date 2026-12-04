# Personal Agent 桌面壳（Electron）

把本地 Python daemon 的 Web UI 装进 Electron 窗口，附带托盘、关闭到托盘、
回合完成通知和干净退出。

## 目录

```
app/
├── main.mjs          # 主进程：单实例、daemon 子进程、窗口、托盘、通知
├── preload.cjs       # 只暴露 { getConnection() }
├── ws-observer.mjs   # 极简 WS 客户端（通知观察者用，不引第三方依赖）
├── icons/            # tray.png / icon.ico（electron-builder 用）
└── package.json      # electron-builder NSIS 配置
```

## 开发态运行

前置：仓库根有 `.venv` 且 `pip install -e .` 完成；Node ≥ 22 / npm ≥ 10。

```powershell
cd D:\私人agent
.\.venv\Scripts\python.exe -m pip install -e .      # 首次
cd app
npm install                                        # 首次：electron + electron-builder
npm start
```

- 壳在 `app/` 的上一级（仓库根）执行 `main.py serve`，默认解释器为
  `.venv\Scripts\python.exe`；用环境变量 `PERSONAL_AGENT_PYTHON` 覆盖。
- Web UI 由 daemon 提供。构建它：`cd desktop && npm install && npm run build`；
  daemon 会依次找 `web_dir` 参数 → `PERSONAL_AGENT_WEB_DIR` → `<data_dir>/web`
  → `<exe_dir>/web` → 仓库 `desktop/dist`。缺少时 daemon 返回占位页。

## 打包

```powershell
.\.venv\Scripts\python.exe scripts\build_desktop.py --dry-run   # 只打印计划
.\.venv\Scripts\python.exe scripts\build_desktop.py             # 全量构建
```

步骤：PyInstaller（复用 `scripts/build_exe.py`）→ `desktop/dist` → `dist/personal-agent/web/`
→ `app/` 里 `npm install` + `npm run build`（electron-builder，NSIS 安装器 + 便携版）→
`app/release/*.exe|*.blockmap` 归集到 `dist/installer/`。

产物（名字含版本，版本取自 `app/package.json`）：

```
dist/installer/PersonalAgent-Setup-<version>.exe (+ .blockmap)
dist/installer/PersonalAgent-Portable-<version>.exe
```

开关：`--skip-exe`（复用现有 `dist/personal-agent`）、`--skip-npm`（只做
daemon + web + 归集）、`--install-only`（只把 `app/release` 的本版本产物归集到
`dist/installer`）。`PERSONAL_AGENT_NPM` 可指定 npm 可执行。

### 签名（可选，无凭据仍可构建）

签名由环境变量驱动，配置在 `app/electron-builder.config.cjs`：

| 环境变量 | 效果 |
|---|---|
| `CSC_LINK` / `WIN_CSC_LINK` + `CSC_KEY_PASSWORD` | signtool 签名 |
| `PA_AZURE_ENDPOINT`、`PA_AZURE_CERTIFICATE_PROFILE`、`PA_AZURE_CODE_SIGNING_ACCOUNT`（或 `AZURE_CODE_SIGNING_*` 同名变量）+ `AZURE_TENANT_ID` / `AZURE_CLIENT_ID` / 凭据 | Azure Trusted Signing |
| 都没有 | 未签名构建；脚本打印明确警告 |

有 `CSC_LINK` 时自动打开 `signAndEditExecutable`（否则 electron-builder 不会改/
签 exe）；无凭据时保持 `false`，沿用未签名行为。

安装后的布局（`%LOCALAPPDATA%\Programs\Personal Agent\`）：

```
Personal Agent/
├── Personal Agent.exe
└── resources/
    ├── app.asar      # main.mjs / preload.cjs / ws-observer.mjs / icons
    └── daemon/       # PyInstaller onedir：personal-agent.exe + _internal/ + skills/ + prompts/ + web/
```

## 文件位置

| 内容 | 路径 |
|---|---|
| 数据目录（默认） | `%APPDATA%\personal-agent` |
| 数据目录（覆盖） | `PERSONAL_AGENT_DATA_DIR`（壳同时以 `DATA_DIR` 传给 daemon） |
| daemon 端口 | `<data_dir>\daemon\port`（纯数字，原子替换写入） |
| daemon 令牌 | `<data_dir>\daemon\token`（URL-safe 文本，原子替换写入） |
| daemon 日志 | `<data_dir>\agent.log`；stdout/stderr 另由壳转发到控制台 |
| 壳日志 | `<data_dir>\shell.log`（超约 2MB 滚动为 `shell.log.1`） |
| 安装包 | `dist/installer/PersonalAgent-Setup-<version>.exe`、`dist/installer/PersonalAgent-Portable-<version>.exe` |

## 壳如何拿到 port/token

1. daemon 绑定 `127.0.0.1:0`，把真实端口写进 `daemon/port`、令牌写进
   `daemon/token`（均为 `os.replace` 原子替换）。
2. 主进程每 250ms 轮询这两个文件（最多 30s），容忍读到半截；拿到后加载
   `http://127.0.0.1:<port>/`（最多重试 10 次 × 400ms）。
3. `{port, token}` 存在主进程；渲染进程用 `window.personalAgent.getConnection()`
   取（preload 经 `ipcRenderer.sendSync("pa:get-connection")`）。
4. 壳另开一条 WS（客户端名 `personal-agent-shell-observer`）监听 `turn.end`，
   窗口不在前台时弹系统通知。

## 行为

- **单实例**：`requestSingleInstanceLock()`；第二个实例唤起已有窗口（托盘隐藏时
  先 show/restore）后退出。
- **关闭到托盘**：窗口 ✕ 只是隐藏；托盘菜单「显示主窗口 / 退出」；托盘单击同样
  唤起窗口。托盘「退出」先置 `quitting`，close 处理器不再拦截。
- **退出清场**：`before-quit` 先拦下 quit，`taskkill /pid <pid> /T` 礼送整棵树，
  4s 未退立刻 `/F` 强制；销毁托盘后才真正退出。非 Windows 对进程组
  先 SIGTERM 后 SIGKILL。`session-end`（注销/关机）同步强杀，避免孤儿。
- **daemon 缺失/超时/崩溃**：窗口显示内置错误页（原因 + 数据目录 + 壳日志路径 +
  「重试」按钮），不是白屏，也**不自动重启**（避免崩溃循环）；重试由用户触发，
  同一时刻只跑一个。
- **通知**：只监听 `turn.end`，窗口未聚焦时弹系统通知，点击通知唤起窗口；观察者
  用独立 WS 连接，断线按 1s→2s→…→15s 退避重连，并用首包 snapshot 的 `lastSeq`
  丢弃历史回放，避免每次启动把旧回合全弹一遍。
- **安全**：`contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`；
  preload 只暴露 `getConnection()`；只加载 `http://127.0.0.1:<port>/`。

## 常见问题

- `npm install` 装不下 electron 二进制（走 GitHub Release）：设
  `ELECTRON_MIRROR=https://npmmirror.com/mirrors/electron/` 后重试。
- 报「打包内缺少守护进程」：`resources\daemon\personal-agent.exe` 不存在 ——
  先跑 `scripts\build_desktop.py` 生成 `dist\personal-agent`，electron-builder 会
  以 `extraResources` 把它打进 `resources/daemon/`。
- 报「找不到 Python 解释器」：开发态没有 `.venv`，或指向了错误路径；用
  `PERSONAL_AGENT_PYTHON` 指定。