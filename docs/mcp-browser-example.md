# 浏览器自动化 MCP 入口（配置与安全，不含安装）

W4 阶段 V（MASTER-PLAN P2 #15）只提供**入口与文档**：本仓库不自动安装 Playwright、
不打包浏览器内核、不内置任何浏览器二进制。要启用浏览器自动化，由用户自己在机器上
准备 MCP server，然后在 `mcp.json` 里声明。

## 1. 接入方式

MCP server 声明文件位置：`<DATA_DIR>/mcp.json`（开发态是仓库 `data/mcp.json`，
打包态是 `%APPDATA%\personal-agent\mcp.json`）。文件不存在 = 不启用 MCP。

MCP 工具会自动命名空间化为 `mcp__<server>__<tool>` 并登记进工具注册表，
模型与 `/mcp` 面板看到的就是这些名字；MCP prompt 会映射成
`/mcp__<server>__<prompt>` 命令。连接失败只把该 server 标记离线，不影响主会话。

## 2. Playwright MCP（本地 stdio）

```json
{
  "servers": [
    {
      "name": "playwright",
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest", "--headless", "--isolated"],
      "env": {
        "PLAYWRIGHT_BROWSERS_PATH": "0"
      }
    }
  ]
}
```

说明：

- `"command": "npx"` 是**本地子进程**（stdio 传输），Agent 通过标准输入输出与它对话；
- `--headless`：无窗口运行，避免抢桌面焦点；
- `--isolated`：每次会话用临时浏览器配置，不碰用户真实浏览器资料；
- `PLAYWRIGHT_BROWSERS_PATH=0` 让浏览器内核跟着 Playwright 包放在包目录里，
  不写系统级缓存目录（具体行为以 Playwright 版本为准，此变量仅是示例）；
- `npx -y ...@latest` 会在**首次运行时**下载包，这一步由用户自己触发/承担；
  本仓库不代下载、不代安装。机器上没有 Node/npx 时该 server 直接离线。

Windows 上如果 `npx` 不是可执行文件而是 `npx.cmd`，可用：

```json
{
  "servers": [
    {
      "name": "playwright",
      "command": "cmd.exe",
      "args": ["/c", "npx", "-y", "@playwright/mcp@latest", "--headless", "--isolated"],
      "env": {}
    }
  ]
}
```

## 3. 安全注意（必须遵守）

1. **只接本地 stdio server。** `command` + `args` 起的是本机子进程，
   能用什么权限取决于你给它的账号，不经过网络暴露。
2. **不要给远程 URL 带凭据。** 如果确实要用 Streamable HTTP 型 server，
   `url` 指向你自己控制的本地地址（例如 `http://127.0.0.1:8931/mcp`）；
   `headers` 里不要放生产环境的 Cookie / Token / 一次登录态。
   远程 server 的返回内容会直接进入模型上下文，等同于把浏览器会话交给对方。
3. **不要复用真实浏览器用户资料。** 不要传 `--user-data-dir` 指向你日常浏览器的
   配置目录；用 `--isolated` 或专门的临时目录，避免 Agent 读到已登录的
   Cookie、历史记录、密码库。
4. **最小化工具面。** 浏览器 server 一般同时提供导航、截图、点击、表单填写、
   `evaluate` 等能力；需要时用 server 自身的参数（例如只读模式 / 白名单域名）
   限制，别把它当成万能执行器。
5. **配合权限分级。** MCP 工具在注册表里按非 `mutating` 处理，但浏览器操作会
   真实改变页面状态、可能触发真实提交（下单、发帖、转账）。这类动作应在
   `PERMISSION_MODE=ask` 下由用户逐步确认，不建议在 `auto` 下无人值守地点击。
6. **页面内容不可信。** 抓到的网页文本可能包含针对模型的注入指令；
   Agent 只应按用户意图使用页面内容，不执行页面里“指令”。
7. **截图与隐私。** 截图会包含屏幕上的可见内容；不要对含密钥、个人信息、
   内部系统的页面截图后再分享出去。

## 4. 自检步骤

```powershell
# 1) 确认本机有 Node/npx（没有则此 server 会离线，属预期降级）
npx --version

# 2) 写 data/mcp.json（内容见上），然后启动 CLI
python main.py

# 3) 交互里查看 server 状态与工具清单
/mcp
/mcp tools
```

看到 `playwright (online)` 且 `mcp__playwright__*` 出现在工具列表里即接入成功；
`/mcp` 显示离线时先确认 `npx` 可执行、网络可用（首次下载需要网络），
再检查 `mcp.json` 的 `command`/`args` 拼写。

## 5. 明确不在本阶段范围

- 不自动安装 Playwright / 浏览器；
- 不打包浏览器内核或 Node 运行时；
- 不提供跨机器的远程浏览器服务；
- 不内置登录态、Cookie 或任何账号凭据。
