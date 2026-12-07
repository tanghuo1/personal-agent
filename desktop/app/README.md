# Personal Agent 桌面壳（Electron）

把本地 Python daemon 的 Web UI 装进 Electron 窗口，附带托盘、关闭到托盘、
回合完成通知和干净退出。

## 目录

```
app/
├── main.mjs          # 主进程：单实例、daemon 子进程、窗口、托盘、通知
├── workspace-path.mjs # 打包态工作区选择（默认「文档/Personal Agent」）
├── preload.cjs       # 只暴露 { getConnection() }
├── ws-observer.mjs   # 极简 WS 客户端（通知观察者用，不引第三方依赖）
├── icons/            # tray.png / icon.ico（electron-builder 用）
└── package.json      # electron-builder NSIS 配置
```

## 开发态运行

前置：仓库根有 `.venv` 且 `pip install -e cli` 完成；Node ≥ 22 / npm ≥ 10。

```powershell
cd D:\私人agent
.\.venv\Scripts\python.exe -m pip install -e cli    # 首次
cd desktop/app
npm install                                        # 首次：electron + electron-builder
npm start
```

- 壳在 `cli/` 目录执行 `main.py serve`，默认解释器为
  `.venv\Scripts\python.exe`；用环境变量 `PERSONAL_AGENT_PYTHON` 覆盖。
- Web UI 由 daemon 提供。构建它：`cd desktop/web && npm install && npm run build`；
  daemon 会依次找 `web_dir` 参数 → `PERSONAL_AGENT_WEB_DIR` → `<data_dir>/web`
  → `<exe_dir>/web` → 仓库 `desktop/web/dist`。缺少时 daemon 返回占位页。

## 打包

```powershell
.\.venv\Scripts\python.exe scripts\build_desktop.py --dry-run   # 只打印计划
.\.venv\Scripts\python.exe scripts\build_desktop.py             # 全量构建
```

步骤：PyInstaller（复用 `scripts/build_exe.py`）→ `desktop/web/dist` → `dist/personal-agent/web/`
→ `desktop/app/` 里 `npm install` + `npm run build`（electron-builder，NSIS 安装器 + 便携版，带
`--publish never`：构建过程永不上传）→ `desktop/app/release/*.exe|*.blockmap|latest.yml` 归集到
`dist/installer/`。

产物（名字含版本，版本取自 `desktop/app/package.json`）：

```
dist/installer/PersonalAgent-Setup-<version>.exe (+ .blockmap)
dist/installer/PersonalAgent-Portable-<version>.exe
dist/installer/latest.yml        # electron-updater 更新清单（version / path / sha512）
```

`latest.yml` 由 electron-builder 按 `package.json` 的 `build.publish`（GitHub，
owner `tanghuo1`，repo `personal-agent`）生成；缺它时脚本会明确报错 —— 客户端
没有它就无法发现新版本。发布时把 `.exe`、`.blockmap`、`latest.yml` 一并上传到
同一个 GitHub Release（CI 的 tag 任务自动完成）。

开关：`--skip-exe`（复用现有 `dist/personal-agent`）、`--skip-npm`（只做
daemon + web + 归集）、`--install-only`（只把 `desktop/app/release` 的本版本产物归集到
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

## 自动更新（electron-updater）

只在安装版（`app.isPackaged`）且 `PA_UPDATE_DISABLED !== "1"` 时启用；开发态
`electron .` 不联网检查。更新源是公开仓库的 GitHub Release，因此**不需要 token**：
electron-builder 打包时把 `build.publish` 写进 `resources/app-update.yml`
（provider=github / owner=tanghuo1 / repo=personal-agent）。

- 启动后约 8 秒检查一次，之后每 6 小时一次；托盘菜单「检查更新」可手动触发
  （手动检查且已是最新时会弹提示）。
- 发现新版本：系统通知 + 对话框「发现 vX，是否下载」；用户确认后才
  `downloadUpdate()`（`autoDownload=false`），进度每 10% 写一行 `shell.log`。
- 下载完成：对话框「重启安装 / 稍后」。选「稍后」时
  `autoInstallOnAppQuit=true` —— 下次正常退出时装。
- 版本号含 `-`（如 `0.2.0-beta.1`）时 `allowPrerelease=true`，否则只收正式版。
- 所有更新异常只写 `<data_dir>/shell.log`（`[updater/*]` 行），不崩溃、不重试循环。

发布一个新版本：把 `desktop/app/package.json` 的 `version` 提升 → 打 `desktop-v<version>` 标签 →
CI 构建并创建 GitHub Release（含 `latest.yml`、`.blockmap`、安装包）。标签含
`-` 时自动标为 prerelease。若 Release 里少了 `latest.yml`，客户端永远看不到
更新 —— 这是最常见的更新失效原因。

## 工作区（文件 / shell 工具的可读写范围）

打包态 daemon 的 `AGENT_WORKSPACE` 由壳显式传入：

- 默认：系统「文档」目录下的 `Personal Agent`（通常为
  `%USERPROFILE%\Documents\Personal Agent`）；首次启动自动创建。不要用整个用户目录或项目安装目录当工作区。
- 覆盖：`PERSONAL_AGENT_WORKSPACE`（绝对路径优先；相对路径按壳进程 cwd 解析）。
- 默认目录创建失败：壳写 `shell.log`（`创建默认工作区失败…`），改用
  `<data_dir>\workspace` 并再记一行 `改用数据目录工作区…`；绝不回退到 home /
  `USERPROFILE`。若备用目录也失败，仍以该路径启动 daemon，由 daemon 自己报错。
- 开发态 `electron .` 沿用仓库根的 daemon 默认；只有显式设置
  `PERSONAL_AGENT_WORKSPACE` 时才把它作为 `AGENT_WORKSPACE` 传入。

` /api/diagnostics ` 的 `workspace` 检查给出实际路径、`exists`、`writable` 与
`source`（`PERSONAL_AGENT_WORKSPACE` / `packaged default` / `cwd`），不含密钥。
`outbound` 检查说明 `fetch_url` / `download_url` 固定直连（direct-only）：
不读取 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY`；需要代理的
企业网络可能无法使用这两个工具，请配置直连或接受 direct-only。该检查只列
变量名与布尔值，不显示代理 URL、用户名或密码；模型网关 / 公网搜索的代理是
另一套配置。

## 文件位置

| 内容 | 路径 |
|---|---|
| 数据目录（默认） | `%APPDATA%\personal-agent` |
| 数据目录（覆盖） | `PERSONAL_AGENT_DATA_DIR`（壳同时以 `DATA_DIR` 传给 daemon） |
| 工作区（默认，打包态） | 系统「文档」目录下的 `Personal Agent`；失败退到 `<data_dir>\workspace` |
| 工作区（覆盖，打包态） | `PERSONAL_AGENT_WORKSPACE`（创建失败只记日志，仍使用该路径） |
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