# 私人助理 Agent CLI

私人助理 Agent

本机命令行私人助理：通过 LangGraph 编排对话和工具，通过 OpenAI 兼容接口连接 Magpie 网关；记忆保存在本地 JSON 文件。交互模式（TTY）是四段全屏界面：12 行固定 Header、可滚动 Chat、3 行 Footer、底部圆角输入框；非 TTY / 一次性模式回退纯文本。用量按调用方标识归到 Magpie 用量页的 `personal-agent` 名下。

## 目录结构

仓库按运行形态分成两块，源码和发布产物不再混在一起：

```
cli/                  # 命令行 Agent（Python）
├── agent/            # 编排、模型、记忆、工具
├── cli/              # 终端 UI / 渲染
├── daemon/           # 本地 HTTP/WS 服务，桌面端复用
├── tests/            # CLI 与 daemon 测试
├── skills/ prompts/  # 随包只读资源
├── main.py
└── pyproject.toml    # CLI 版本与依赖（当前 0.1.32）

desktop/              # 桌面端（Electron + Web UI）
├── app/              # Electron 主进程 / 托盘 / 自动更新
├── web/              # Vite Web UI（daemon 提供静态页）
└── README.md

scripts/              # 两个形态共用的构建/诊断脚本
docs/                 # 验收与设计文档
```

发布标签也按形态分开，**两轨独立发布**（版本号互不绑定）：

- 桌面端：`desktop-v<version>`；当前版本 `0.1.36`（见 `desktop/app/package.json`）。
- CLI：`cli-v<version>`；当前版本 `0.1.32`（见 `cli/pyproject.toml`）。

桌面端 Release 只放 Electron 安装包、便携版、`latest.yml` 和 blockmap；CLI Release 只放 CLI 的 Windows onedir zip。旧的 `v0.1.x` 标签保留为历史桌面端发布，不再用于新版本。详细规则见 [RELEASES.md](RELEASES.md)。

阶段 I（2026-12）已补齐：斜杠命令补全（prompt_toolkit）、文件写/编辑/目录浏览、受控 shell、联网搜索与 URL 抓取、事实记忆 `/memory`、会话快照 `/chat` 与 `/resume`。逐条实测见 [阶段 I 验收](docs/acceptance-phaseI.md)。

阶段 II 补上 MCP 客户端（`mcp.json` + `mcp__<server>__<tool>`）与技能/提示词模板（`/skills`、`/skill:<名称>`、`/prompts`、`/<模板名>`）；阶段 IV 第一批把首屏换成标题行 + Hero + 三列状态栏，并新增主题令牌层；UI v3 L1 把首屏收敛为 12 行 Header（标题行与 Hero 合并），L2 再改成四段全屏 TUI（Header 固定 / Chat 滚动 / Footer 3 行 / Editor 底部）。后续批次：W1 权限闸门 / MCP prompts / `load_skill`，W2 L3 细节（鼠标 Copy / 折叠卡 / thinking / spinner），阶段 III `/plan` 与只读子代理，阶段 V 后台任务 / 多会话 / 桌面通知 / 浏览器 MCP 入口。验收：[阶段 III](docs/acceptance-phaseIII.md)、[阶段 IV](docs/acceptance-phaseIV.md)、[阶段 IV-L1](docs/acceptance-phaseIV-L1.md)、[阶段 IV-L2](docs/acceptance-phaseIV-L2.md)、[阶段 V](docs/acceptance-phaseV.md)、[W1–W2](docs/acceptance-extra.md)。

## 安装

需要 Python 3.11 或更高版本。建议创建并激活虚拟环境：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e cli
```

开发模式安装后即可在终端运行 `personal-agent`。修改代码后重新执行 `python -m pip install -e cli`。如果还要安装/验证项目列出的依赖，也可执行 `python -m pip install -r cli/requirements.txt`；依赖清单与 `pyproject.toml` 一致。

依赖里包含 `rich>=13,<14`（CLI v3 新增），用于启动页、命令面板与状态栏的富文本展示；未安装 Rich、非 TTY（管道/重定向）或 `NO_COLOR=1` 时自动降级为纯文本，不影响功能。

依赖里还包含 `prompt-toolkit>=3.0,<4`（阶段 I-A 新增），用于斜杠命令补全下拉与输入历史；未安装或初始化失败时自动降级为裸 `input()`，功能不受影响。PDF 抓取用**可选**依赖 `pypdf`（故意不写进 `requirements.txt`）：需要时执行 `python -m pip install pypdf`；未安装时 `fetch_url` 返回「未安装 pypdf，无法提取 PDF 文本」的可读提示，不抛栈。

事实记忆的混合检索（向量余弦 × 0.6 + 关键词 × 0.4）使用**可选**依赖 `fastembed`（同样故意不写进 `requirements.txt`）：需要时执行 `python -m pip install fastembed`，首次使用会自动下载 `bge-small-zh-v1.5` 模型并把向量缓存到 `DATA_DIR/fact_vectors.sqlite`；未安装时自动退回纯关键词检索，不报错。

macOS/Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e cli
```

## 配置

CLI 同时保留原 OpenAI 兼容配置与 Magpie 配置；网关模式优先使用 `MAGPIE_*`。编辑 `cli/.env`，不要提交包含个人密钥的数据。

| 环境变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `MAGPIE_BASE_URL` | 否 | `http://127.0.0.1:3425/v1` | Magpie 本机网关；使用网关提供的 HTTP 明文地址 |
| `MAGPIE_API_KEY` | 否 | `magpie-local-placeholder` | 本机网关占位 Key；不代表可提交真实密钥 |
| `MAGPIE_CALLER_ID` | 否 | `personal-agent` | 调用方标识；随请求以 `Authorization: Bearer magpie-<id>` 发出，Magpie 用量页按它归类 |
| `DEFAULT_MODEL` | 否 | 空 | CLI/provider 默认模型；为空时回退到 `AGENT_MODEL` |
| `AGENT_MODEL` | 否 | `group/never-stuck` | 兼容保留的默认模型名 |
| `AGENT_TEMPERATURE` | 否 | `0.7` | 模型温度 |
| `AGENT_MAX_TOKENS` | 否 | `8192` | 单次回复最大 token 数 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | 旧版 OpenAI 兼容网关地址 |
| `OPENAI_API_KEY` | 否 | 空 | 旧版 OpenAI 兼容密钥 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `12` | 单轮工具调用预算；用完则本轮以 `paused_budget` 结束（回复里说明已完成什么、卡在哪、说什么能继续），不自动重放。**注意源码与打包态默认值不同**：源码 `cli/.env` 写的是 `3`，而打包后的桌面版实际用 `12`；源码态调试会因为预算更小而误以为工具能力弱，需要对齐时显式设置该变量 |
| `REQUEST_TIMEOUT` | 否 | `30` 秒 | 模型/网关请求超时 |
| `DATA_DIR` | 否 | 项目根目录 `data/` | 本地记忆及日志目录 |
| `LOG_LEVEL` | 否 | `INFO` | `DEBUG`、`INFO`、`WARNING` 或 `ERROR` 日志级别 |
| `HISTORY_MAX_ENTRIES` | 否 | `500` | 历史 JSON 保留的最大条数，超出裁剪最旧记录；`<= 0` 表示不限制 |
| `PERSONAL_AGENT_DEBUG` | 否 | `0` | 设为 `1` 时在控制台额外显示工具原始 JSON（INFO 日志始终只写日志文件）；兼容 `AGENT_DEBUG`、`DEBUG` |
| `PERMISSION_MODE` | 否 | `ask` | 权限模式：`readonly`（写类工具一律拒绝）、`ask`（写类工具需真实用户审批，shell 只放行只读白名单命令）、`auto`（放行）；非法值回退 `ask` |
| `SHELL_TIMEOUT` | 否 | `30` 秒 | `run_shell` 默认超时；允许 1–600 秒（上限按 600 收敛），非数字回退默认 |
| `SHELL_MAX_OUTPUT_CHARS` | 否 | `8000` | `run_shell` 单次输出字符上限，超出截断并标 `truncated`；非正数回退默认 |
| `SEARCH_PROVIDER` | 否 | `tavily` | `web_search` 的搜索提供商，支持 `tavily`、`brave` |
| `SEARCH_API_KEY` | 否 | 空 | 搜索服务密钥；留空时按提供商回退 `TAVILY_API_KEY` / `BRAVE_API_KEY` |
| `TAVILY_API_KEY` | 否 | 空 | Tavily 专用密钥（`SEARCH_API_KEY` 留空时使用） |
| `BRAVE_API_KEY` | 否 | 空 | Brave 专用密钥（`SEARCH_API_KEY` 留空时使用） |
| `PERSONAL_AGENT_BROWSER_ORIGINS` | 是（使用浏览器工具时） | 空 | 逗号分隔的精确 fixture origin，例如 `http://127.0.0.1:8765`；仅允许 http + 回环主机 + 显式端口。未配置时 `browser_open` 返回 `browser_origins_unconfigured`，无宽松回退 |
| `BROWSER_ALLOWED_ORIGINS` | 否 | 空 | 逗号分隔的真实网页域名白名单（如 `example.com,https://docs.example.org`）。默认空 = 维持只允许本地 fixture；设置后允许只读 `browser_open`/`browser_read`/`browser_screenshot`（独立临时 profile，不复用用户 Chrome 资料）；真实域名上的 `browser_click`/`browser_fill` 一律返回 `needs_confirmation`；页面出现登录/验证码/支付字样返回 `needs_human` 并停止。登录与低风险写属后续计划，尚未开放 |
| `BROWSER_TOOL_CHROME` | 否 | 空 | 指定 Chrome 可执行文件路径；留空自动查找系统 Chrome |
| `BROWSER_TOOL_NODE` | 否 | 空 | 指定 Node 可执行文件路径；留空从 `PATH` 查找。浏览器工具只经 Node helper 的 `--remote-debugging-pipe` 管道连接，不用调试 TCP 端口 |
| `PERSONAL_AGENT_INPUT` | 否 | 空 | 交互输入模式：`plain`（或 `0/off/false/no/input/basic`）强制裸 `input()`；`prompt`（或 `1/on/true/yes`）强制 prompt_toolkit；留空按 TTY 自动判断 |
| `NO_COLOR` | 否 | 空 | 非空时关闭全部 ANSI 颜色 |
| `COLOR` | 否 | 空 | 显式开关颜色；`NO_COLOR` 优先 |
| `MCP_ENABLED` | 否 | 空 | MCP 客户端开关：`0/false/off/no` 关闭；`1/true/on/yes` 开启；留空时仅当 `<DATA_DIR>/mcp.json` 存在才启用 |
| `MCP_CONNECT_TIMEOUT` | 否 | `20` 秒 | 单个 MCP server 的连接超时；允许 1–300 秒，越界回退默认 |
| `MCP_CALL_TIMEOUT` | 否 | `60` 秒 | 单次 MCP 工具调用超时；允许 1–600 秒，越界回退默认 |
| `PERSONAL_AGENT_UI` | 否 | 空 | 布局/着色强制开关：`rich`（非 TTY 也画边框并着色，用于截图自检）、`plain`（强制纯文本）；留空按 TTY 自动判断 |
| `PERSONAL_AGENT_TOOLBAR` | 否 | 空 | 输入框下方工具栏开关（仅行内输入控件用，L2 全屏模式由 Footer 承担状态区、不画工具栏）：`0/false/off/no` 关闭，其它值或留空保持启用 |
| `CONTEXT_WINDOW` | 否 | 空 | 上下文窗口上限兜底（token）：**优先取模型元数据**（网关 `/models` 的 `context_window`），元数据没有才用这个值；两者都没有时为「未知」，Footer 只显示已用 token |
| `SHOW_THINKING` | 否 | `0` | 设为 `1/true/on` 时在 Chat 里显示模型推理原文；默认只留一行 `…thinking…` 摘要，且受 `THINKING_LEVEL=off` 抑制 |
| `THINKING_LEVEL` | 否 | 空 | 推理档位：`off` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`，决定 thinking 行的令牌色；非法值按未知处理 |
| `NOTIFY_DESKTOP` | 否 | `1` | 后台任务完成时弹桌面通知（Windows toast / macOS osascript / Linux notify-send）；`0/false/off/no` 关闭，发送失败回退终端 bell |
| `BG_TIMEOUT` | 否 | `600` 秒 | 单个后台任务超时；允许 1–600 秒，越界收敛到区间 |
| `BG_MAX_TASKS` | 否 | `3` | 后台任务并发上限；允许 1–10，越界收敛到区间，超出的排队 |
| `SUBAGENT_TIMEOUT` | 否 | `60` 秒 | 子代理执行超时；上限固定 60 秒，小于 1 回退默认 |
| `SUBAGENT_MAX_DEPTH` | 否 | `1` | 子代理嵌套深度上限；只允许 0 或 1（1 = 主会话可派生一层，子代理内不能再派生） |

以上共 39 个变量，与 `agent/config.py`（含 `get_settings`、`get_permission_mode`、`get_shell_timeout`、`get_shell_max_output_chars`、`mcp_enabled`、`get_mcp_connect_timeout`、`get_mcp_call_timeout`、`get_show_thinking`、`get_thinking_level`、`get_notify_desktop`、`get_bg_timeout`、`get_bg_max_tasks`、`get_subagent_timeout`、`get_subagent_max_depth`）、`agent/logging_setup.py`、`agent/memory/history.py`、`agent/tasks.py`、`agent/subagents.py`、`tools/shell_tool.py`、`tools/web_tools.py`、`cli/render.py`、`cli/app.py`、`cli/completion.py`、`cli/notify.py` 实际读取的环境变量一致；Magpie 四项用于网关配置。`AGENT_MODEL` 的代码默认值是 `gpt-4o-mini`，而打包态首启生成的 `.env` 模板把兜底模型写成 Magpie 常驻的 `group/never-stuck`（见「Windows exe 打包」），`.env.example` 已与打包态口径对齐。

`MAGPIE_CALLER_ID` 已接线：`/models`、对话请求与用量查询都带 `Authorization: Bearer magpie-<caller_id>`，同时把 `User-Agent` 设为同一标识供网关回退归类；改成别的值时用量会记到新的 Agent 名下。

## 使用

> 不写代码的用户先看 [日常使用指南](docs/DAILY-USE.md)：推荐设置、审批卡片怎么看、做错了怎么补救。

```powershell
personal-agent
personal-agent "把这段内容总结成要点"
```

无参数时进入交互模式；提供一段文本时以一次性模式处理、打印回复并退出。一次性处理成功退出码为 `0`，处理失败为 `1`。输入普通文本交给 Agent；输入斜杠命令执行 CLI 功能。

### 启动页、命令面板与状态栏

UI v3 L2 起，TTY 下的交互不再逐段打印；首屏是一个常驻的四段全屏 Application：Header 12 行 → Chat（欢迎消息 + 对话，可滚动）→ Footer 3 行 → Editor；非 TTY / 管道 / 一次性模式才走 L1 的纯文本打印路径。见下一页《界面布局》；本节记录的是 v3 的启动页与单行状态栏，对应 `cli/render.py` 的 `render_splash` / `render_status_bar`，REPL 已不再调用，仅保留给既有回归用例与外部调用。

交互模式启动时先打一次启动页，再给一个命令面板，之后每轮输入前打印一行底部状态栏；一次性模式不打印启动页与状态栏，只输出回复。实测输出（终端宽度足够时）：

```text
      .-""""-.
     /  o   o  \
    |     ^     |
    |    '-'    |
     \  \___/  /
      '-.....-'
  私人助理
  随和陪伴型私人助理 · 工作干脆，闲聊放松
  模型: pdd/deepseek-v4.1-flash-1017 · 目录: C:\path\to\project · 待办: 0
  命令速览: /help  /models  /model  /usage  /todos  /memory  /chat  /resume  /config  /clear  /exit
会话状态
  模型：pdd/deepseek-v4.1-flash-1017
  目录：C:\path\to\project
  待办：0 项待完成
  轮次：0
命令（输入 /help 查看全部）
  /help    显示本帮助与全部命令列表
  ...
🤖 私人助理 | 模型: pdd/deepseek-v4.1-flash-1017 | 目录: C:\path\to\project (main) | 待办: 0
你：
```

- 有 Rich、是 TTY 且未关颜色时，面板走 Rich `Panel` + `Table`；管道/重定向、未装 Rich 或 `NO_COLOR=1` 时自动降级为上面这种纯文本分区。
- 终端过窄（如 `COLUMNS=46`）时启动页精简为两行：`🤖 私人助理 · 模型: … · 待办: 2` 与标语 + `/help` 提示。
- 状态栏字段顺序固定：助理标识 → 模型 → 工作目录（自动附 git 分支，非仓库时省略）→ 待办数 → token。`token` 已接通：拿到网关用量后显示本轮 token，会话有多轮时再带会话累计。实测单轮形如 `🤖 私人助理 | 模型: … | 目录: D:\私人agent (main) | 待办: 0 | tokens: 1186`，两轮后会话累计为 2374（形如 `tokens: 1117（会话 2223）`）；网关未返回用量时该字段自动省略，不显示假数字。
- INFO 级日志只写 `data/agent.log`，控制台只出现启动页/面板/状态栏/工具摘要/回复/可读错误；看详情用 `PERSONAL_AGENT_DEBUG=1`。

### 界面布局（UI v3 L2 全屏）

UI 按 `SPEC-UI-replica-v3.md` 分三层推进，L1 与 L2 均已合入：

- **L1 行式渲染（已合入）**：`cli/render.py` 的字符串渲染层——主题令牌、Header 12 行双列、资源分区、消息样式、Footer 去重、指标口径；非 TTY / 管道仍走这条纯文本路径。
- **L2 全屏 TUI（已合入）**：TTY 下改成一个 prompt_toolkit `Application` 管四段——Header 固定 12 行、Chat 可滚动、Footer 固定 3 行、Editor 固定底部；流式追加、后台线程重绘、缩放重排都在这一层。规格见 `SPEC-L2-v1.3.md`。
- **L3 细节未做**：鼠标区域 Copy、工具折叠卡片与预览面板、thinking 分级色、Markdown 代码块标题栏内嵌 Copy、spinner / 滚动条 / 窄屏截断细节。

本节描述 L1 + L2 已合入的行为。第一批（标题行 + Hero + 三列状态栏）快照见 [阶段 IV 验收](docs/acceptance-phaseIV.md)，L1 逐条结果见 [阶段 IV-L1 验收](docs/acceptance-phaseIV-L1.md)（14 条通过），L2 逐条结果见 [阶段 IV-L2 验收](docs/acceptance-phaseIV-L2.md)（六条 5 通过 / 1 部分，附遗留项）。

#### 落地状态

| 元素 | v3 依据 | 状态 |
| --- | --- | --- |
| 主题令牌 | 第 3 节 | **L1 完成**：v3 的用户消息 / 工具状态 / Markdown 三组令牌与规格逐项一致；Header / 分区 / 消息 / Footer / Editor 均不输出全屏背景 |
| Header（12 行双列 + Logo） | 4.1–4.6 | **L1 完成 / L2 固定**：12 行双列 + 三档宽度；L2 起由 `Window(height=D.exact(12))` 钉在顶部，消息再多也不滚走 |
| 资源分区数据源 | 5.1–5.4 | **L1 完成（L2 首屏未展示）**：`_meta_sections()` 接 `scan_skills()` / `scan_prompts()` / `list_mcp_servers()`，警告树接同名冲突 warnings；但 L2 全屏首屏只有 Header + Chat + Footer + Editor，分区与警告树仅在非 TTY 的 L1 打印路径出现（全屏下用 `/skills`、`/prompts` 查，属已知差异） |
| 消息样式 | 6.1–6.4 | **L1 完成 / L2 进 Chat 段**：用户整行 `#213b49` 底色 + 右下 `[Copy]`、助手无标题头；L2 由 `cli/messages.py` 的 `Message` / `Transcript` 驱动，追加后自动滚到底 |
| Editor 输入框 | 8.1 / L2 5.4 | **L1 完成 / L2 固定底部**：真实 prompt_toolkit 控件（`Frame` + `BufferControl`、补全菜单 `FloatContainer`），L2 起固定在四段最下方，Enter 提交不退出，流式期间顶边框显示 `⠋ working` |
| TTFT / TPS / 上下文上限 / 费用 | 9.1–9.4 / W5 | **已接线**：TTFT 只在流式时有值且只进消息 `usage`（不落屏）；上下文上限优先级 = 模型元数据 → `CONTEXT_WINDOW` → 未知；费用按网关单价估算并做会话累计 |
| Footer L1 去重 | 7.1 | **L1 完成 / L2 三行常驻**：环境签名（含宽度）不变时只重算状态行，第 2–3 行读缓存（带 TTL）；不再每轮重复打印整块 |
| 全屏 TUI（L2） | 11 L2 / 15 L2 | **已完成**：四段 HSplit、Chat 模型、后台线程 `call_soon_threadsafe`、流式追加、Footer 三行真实数据、独立性能条已删 |
| L3 细节 | 11 L3 / 15 L3 | **已完成**：鼠标 Copy（用户消息 / 代码块）、工具折叠卡（点击 / Ctrl+O，展开 ≤ 6 行）、代码块 Copy、thinking 分级色与 `SHOW_THINKING` / `THINKING_LEVEL`、spinner 10 帧 × 120ms、1 列滚动条 |

#### 全屏四段布局（L2）

TTY 下 REPL 不再是「打印一行、读一行」，而是一个常驻的 prompt_toolkit `Application`（`cli/completion.py::build_prompt_application(full_screen=True)`）：

```text
Header   12 行固定（render_header 字符串 → PT 片段）
Chat     剩余行数，可滚动（只读 FormattedTextControl，贴底显示最新消息）
Footer   3 行固定（状态行 / 模型行 / 环境行）
Editor   固定底部（圆角框 + BufferControl + 补全菜单浮层）
```

- **尺寸与降级**：行数由 `cli/l2layout.py::plan_layout(width, height)` 统一算，四段高度都是 callable，单帧生效。`120×24` → Header 12 / Chat 6 / Footer 3 / Editor 3（含框）；`高度 12` → Header 隐藏、Footer 1 行、Editor 裸一行、Chat 10；`高度 14–19` → Header 单行、Footer 1 行。宽度只在布局层算一次（`_FullScreenLayout`），四段共享，渲染函数不各自调 `terminal_width()`。
- **Chat**：数据源是 `cli/messages.py` 的 `Message`（`role` / `text` / `state` / `tool_name` / `usage` / `streaming` …）与 `Transcript`（唯一写入点，渲染取 `snapshot()`）；用户消息整行 `#213B49` 底色 + 右下 `[Copy]`，助手消息无标题头，工具为单行摘要，消息间空 1 行，追加后由 `get_vertical_scroll` 贴底。
- **后台线程**：一轮对话在工作线程跑，工作线程只改锁保护的消息 / Footer 快照，重绘经 `loop.call_soon_threadsafe(handle.invalidate)` 排回主线程；退出前 `wait_for_turns()` 收尾。
- **流式**：`agent/llm.py` 用 `stream=True` + `stream_options.include_usage`，算子拼接 `delta.content`、按 index 合并 `delta.tool_calls`，回调 `on_chunk` / `on_first_content` / `on_tool_state`；网关拒绝流式时降级重试并整段兜底（TTFT 留空，不伪造）。UI 侧由 `_ScreenRepl._stream_callbacks()` 追加到同一条消息，流式期间 Editor 顶边框显示 `⠋ working`，结束自动清除。
- **Footer**：三行常驻（版本 / 分支 / 耗时 / 上下文 / token · provider/model · 权限/MCP/网关），缺数据就留白；环境行按签名 + TTL 缓存，不每帧重扫。
- **缩放**：`before_render` 对比输出尺寸变化后重算 `LayoutPlan`（pt 3.0.53 无 `on_resize`），Windows 无 SIGWINCH 时靠 `terminal_size_polling_interval=0.5` 轮询；实测 70–200 列时 Header 始终 12 行且每行宽 = W，Footer 首行宽 = W。
- **键位**：`Enter` 提交（不退出 Application）/ 菜单开时 `Enter`·`Tab` 选中 / `Esc` 关菜单 / `↑↓` 历史与候选移动 / `Ctrl+C` 中断 / `Ctrl+D`（空输入）退出 REPL。
- **降级**：非 TTY、管道、一次性模式、`unittest` 进程内不进全屏（`_interactive_input_enabled()`），仍走 L1 纯文本打印；`NO_COLOR=1` 时 `_app_style()` 返回空规则，零 ANSI；prompt_toolkit 不可用时打 WARNING 并退回 L1。

#### Header（12 行双列）

`W` 为终端宽度，`innerWidth = W - 2`，Header 总高固定 **12 行 = 顶边框 1 + 内容 10 + 底边框 1**；左右两列逐行拼接，列之间固定 ` │ `（左右各 1 空格，gap = 3 列）。

```text
行 1      ╭─── 私人助理 v0.1.10 ───────────────────────────────  ← 顶边框 + 标题位
行 2–11   左列第 1–10 行 │ 右列第 1–10 行                       ← 列间固定 " │ "
行 12     ╰─────────────── ─ × innerWidth ────────────────╯     ← 底边框
```

- 边框字符 `╭ ╮ ╰ ╯ ─ │`，颜色走 `accent`；顶边框标题位形如 `╭─── <品牌名> v<版本号> ─────`，品牌名用 accent、版本号用 text；`W < 8` 或标题为空时退化为 `╭` + `─ × (W-2)` + `╮`；底边框 `╰` + `─ × innerWidth` + `╯`。
- 列宽算法使用固定数值，不自行调整：`MIN_LEFT_WIDTH = 28`、`MIN_TIPS_WIDTH = 16`、`MAX_TIPS_WIDTH = 28`、`COLUMN_GAP = 3`。`innerWidth <= 0` 时不出列；不够 `28 + 3 + 16` 时左列吃满整宽、右列不显示；否则右列先取 `round(innerWidth * 0.28)` 夹到 16–28，左列 = inner − gap − right，再按 v3 4.3 的两条兜底处理（左列不足 28 时抬到 28 并反算右列；左列不大于右列时按 65% / 35% 重分）。参考值：`W = 100 → inner 98 → right 27 / left 68`。

左列 10 行：

| 行 | 内容 | 样式 |
| --- | --- | --- |
| 1–7 | Logo 7 行，每行 center 到 leftWidth | `accent` |
| 8 | 标语（默认见下节品牌常量） | bold text |
| 9 | `<provider>/<model> · effort 或权限状态` | `muted` |
| 10 | 当前工作目录，home 段替换为 `~` | `dim` |

左列文字整块居中、不左对齐；待办数、轮次、会话状态不放进 Hero，统一移入 Footer。

右列 10 行：

| 行 | 内容 | 样式 |
| --- | --- | --- |
| 1 | 空 | — |
| 2 | `Welcome` | accent + bold |
| 3 | `Ask <品牌名> anything` | `muted` |
| 4 | `─ × max(8, min(rightWidth, 22))` | `accent` |
| 5 | `Commands` | accent + bold |
| 6–9 | 最多 4 条斜杠命令，只显示命令名 | `muted` |
| 10 | 空 | — |

命令描述只出现在 `/help` 与补全详情列，不进入 Header 卡片。

Logo 口径：实现数组固定 **7 行 × 12 列**，有效图形为第 3–6 行（前 2 行和末 1 行留白）；每行补齐到 12 列，渲染时先 center 到 leftWidth 再右补齐；笔画按 3 列色块对齐，颜色只走 `accent` 令牌。

#### 品牌常量（v3 4.6 待确认项）

品牌名、标语、Logo 字形集中在 `cli/render.py` 顶部常量里，渲染函数不硬编码文案，改名 / 换字形只动常量：

| 常量 | 默认值 | 出现位置 |
| --- | --- | --- |
| `ASSISTANT_NAME` | `私人助理` | Header 标题位、`Ask <品牌名> anything`、Footer 面包屑 |
| `SPLASH_TAGLINE` | `随和陪伴型私人助理 · 工作干脆，闲聊放松` | Hero 标语行 |
| `HERO_LOGO` | v3 候选 7×12 点阵 | Hero / Header 左侧 Logo |

v3 候选点阵（7 行 × 12 列，图形行第 3–6 行）：

```text
"            ",
"            ",
"█████████   ",
"   ███   ███",
"   ███   ███",
"   ███   ███",
"            ",
```

品牌名、标语与 Logo 字形属 v3 第 4.6 节的待确认项：确认后直接把常量改成最终值即可（**可由用户在常量处改名 / 换字形**），不需要改渲染逻辑，也不影响 `NO_COLOR` / 窄屏降级行为。

#### 资源分区：Skills / Prompts / Extensions

> L2 全屏布局没有分区段：四段固定为 Header / Chat / Footer / Editor，`[Skills]` / `[Prompts]` / `[Extensions]` 与警告树只在非 TTY 的 L1 打印路径出现；全屏下用 `/skills`、`/prompts` 查列表。下面的渲染规则与数据源仍适用于 L1 路径与后续 L3 首屏块。

数据源必须接真实注册表，不再返回空列表：

| 分区 | 数据源 | 展示字段 |
| --- | --- | --- |
| Skills | `agent.skills.scan_skills()` | 技能 name；项目目录优先、用户目录兜底 |
| Prompts | `agent.skills.scan_prompts()` | 模板名，映射为 `/<模板名>`；内置命令优先，同名模板不覆盖内置命令 |
| Extensions | `agent.mcp_bridge.list_mcp_servers()` | server name + online / offline 状态；无启用 server 时隐藏 |

- 标签写作 `[Skills]`、`[Prompts]`、`[Extensions]`，颜色 L1 先取 `dim`（真机核对后可切 `muted`）；资源名逗号分隔、一行排布，超宽自动换行续排，两行仍放不下时以 `+N` 省略，名称用 `accent`；分区之间空 1 行，标签与内容之间一个空格；文件路径、`(shaped)` / `(skipped)` 等括注用 `dim`。
- 只有对应注册表为空时整区隐藏，禁止输出空标题占位行。
- Skill warnings：标签 `[Skill warnings]` 用 muted / dim；汇总行 `⚠ N skill warning:` 用 `warning`；明细行缩进 2 空格、`×` 开头，路径 dim、`(skipped)` dim；无同名冲突时整区隐藏。数据来自技能扫描的 warnings（项目版本优先、用户版本被忽略）。
- 横幅复用 Package Updates 样式（warning 边框 + warning bold 标题 + text / muted 正文，链接走 `link`），用于版本更新、网关离线、配置缺失、待确认权限提示。
- 打包态把仓库 `skills/`、`prompts/` 复制到 `dist\personal-agent\`，打包态项目根 = exe 所在目录，所以 exe 里这三个分区有内容；MCP 分区仍取决于 `<DATA_DIR>/mcp.json`。

#### 消息样式

- 用户消息：整行底色 `user_message_bg = #213b49`，左右各 1 空格 padding，文字 `user_message_text = #dee0e1`；与上一块之间空 1 行；长文本按显示宽度折行（中文按 2 列）。`[Copy]` 固定在消息块最后一行下方、右对齐，默认 `dim`，终端不做 hover 高亮。L1 按整行底色实现，是否改为只铺内容宽度 + padding 留到 L3 评估。
- 助手消息：无底色、无头像、无标题头（不输出「私人助理 main 待办 N」这类头部）；正文常规字重，**不得整体 bold**，加粗只留给品牌、标签、选中态和成功标记；Markdown 颜色全部来自令牌（标题 `warning`、行内代码 `accent`、代码块绿 + muted 边框、列表符号 `accent`、链接 `link`）；与下一块之间空 1 行。
- 工具调用与结果：L1 只渲染次要色单行（调用名 + 结果摘要），底色按状态取 `tool_pending_bg` / `tool_success_bg` / `tool_error_bg`；不得插成醒目对话气泡，也不打断用户 / 助手消息层级；工具原始 JSON 只在 `PERSONAL_AGENT_DEBUG=1` 时显示；折叠工具卡片、预览面板、代码块标题栏内嵌 Copy 属 L3。
- `[Copy]` 标签固定带方括号；鼠标区域点击复制属 L3，L1 只提供静态标签。

#### Editor（输入框）

TTY 下输入框不是预打印的静态框，而是一个 prompt_toolkit 控件：L2 起它固定在四段布局最下方（`cli/completion.py::_build_full_screen_application`），圆角框里就是输入缓冲本身，补全菜单用 `FloatContainer` 浮层贴在 Footer 上方的预留行。形态：

```text
╭──────────────────────────────────────────────────────╮
│ > 输入的文本                                          │
╰──────────────────────────────────────────────────────╯
```

- 圆角边框 `╭ ╮ ╰ ╯ ─ │`，颜色走 `accent`；整体左缩进 2 列（`_EDITOR_LEFT_INSET`，渲染层对应 `EDITOR_FRAME_LEFT_INSET`）；高度不足时退化为裸一行输入。
- 框内提示符 `>` + 1 空格，走 `accent`；空输入显示 placeholder（默认「输入消息，/help 查看命令」）；流式 / 工具执行期间上边框嵌 `⠋ working`，结束清除。
- 补全菜单：输入 `/` 弹候选，`↑/↓` 移动、`Tab`/`Enter` 选中、`Esc` 关闭；菜单打开时 Chat 让出同等行数，不遮 Footer。
- 键盘语义：`Enter` 提交（不退出 Application，主循环追加消息后重绘）、`Ctrl+C` 中断、`Ctrl+D`（空输入）退出；历史用 `↑/↓` 回溯。输入框当前是单行（`multiline=False`），`Shift+Enter` 换行与 `↑ n more` 边框未做。
- 非 TTY、管道、一次性模式仍走裸 `input()`，不画框；prompt_toolkit 初始化失败时打 WARNING 并退回 L1 打印路径。
- `render_editor()` 静态渲染函数保留：仍可单独渲染圆角框（非 TTY 快照、`tests/test_ui_v3_l1.py` 的 `EditorTests`、截图自检用），但 TTY 下的 REPL 不再调用它。

#### 指标：TTFT / TPS / 上下文上限

- **TTFT**：记录模型请求发出时刻；收到首个流式文本块（或首个非工具结果内容）时记录首 token 时刻；`TTFT = 首 token 时刻 - 请求发出时刻`；非流式、没有首块事件时省略，不伪造。
- **TPS**：`TPS = 输出 token 数 / 生成耗时`，生成耗时取回复完整返回后的本轮耗时；输出 token 缺失或耗时 ≤ 0 时省略。
- **上下文上限**：优先级 = 模型元数据（`agent.provider.get_model_info()` 的 `context_window`，60s 缓存）→ 显式配置 `CONTEXT_WINDOW` → 未知。上限已知时 Footer 显示 `≡ █░░ 0.3% · 3.3k/1M`；未知时只显示已用 token（`≡ 3.3k`），不显示百分比与 `/limit`，也不反推假上限。实测 `pdd/deepseek-v4.1-flash-1017` 为 1,000,000 tokens。
- **性能字段去哪儿了**：L2.6 起独立性能条已从生产路径删除（`render_perf_strip()` 函数保留给 L1 快照 / 单测）；耗时与 `⬆入 ⬇出` token 进 Footer 第 1 行。TTFT / TPS 仍采集在后端指标快照里（流式才有），只存进消息 `usage`，**不落屏**——要在 Footer 显示需加字段。
- **费用（估算，不是账单）**：每轮按网关价目 `prompt_price` × 输入 token + `completion_price` × 输出 token 估一次，再累加到会话；Footer 右侧显示累计值（如 `$0.00051`，4–6 位小数，小额不四舍五入成 0）。**这是按网关单价算的估算值，不是 Magpie 用量页的账单**；单价缺失或本轮 usage 缺失时整段省略，不显示 `$0.00`。

#### Footer（三行常驻）

L2 起 Footer 固定在四段布局的第三段（`Window(height=D.exact(plan.footer_height))`，正常 3 行），内容由 `cli/app.py::_ScreenRepl.footer()` 提供：

```text
🤖 私人助理 v0.1.10  main  ✓ done 6s  ≡ █░░░░░░░░░ 0.3% · 3.3k/1M      ⬆3.3k  ⬇57  $0.00051
⌁ pdd/deepseek-v4.1-flash-1017
运行模式 交互 · 权限 确认 · 源码
```

上限未知时首行退化为 `≡ 3.3k`（无百分比、无 `/limit`）；单价或本轮 usage 缺失时不显示 `$` 段。

- 第 1 行：面包屑 / 版本号 → git 分支 → 待办 → 状态与耗时 → 上下文占用（上半部分）+ `⬆入` / `⬇出` / `$费用`（贴右；费用按网关单价估算，缺失时省略）；
- 第 2 行：`⌁ <provider> · <model>`；
- 第 3 行：运行模式 / 权限 / 打包态 / MCP 在线数 / 网关状态；
- 缺数据就留白：上限未配置时只显示 `≡ <已用>`，无费用不写 `$0.00`，无 token 不显 0。
- 去重与缓存：状态行每帧重算；第 2–3 行按 `_footer_env_signature(branch, width)` 缓存（含宽度，避免跨宽度复用），并带 TTL 限制重扫；环境变化才重算。
- 宽度：≥70 列时第 1 行铺满 W；<70 列时收成单行状态行（模型行 / 环境行隐藏）。

格式规则：字体 `dim`，分隔符 `●` / `|`；左右对齐用「左侧文本 + 至少 2 空格填充 + 右侧文本」；上下文占用 > 70% 走 `warning`、> 90% 走 `error`；超宽先截断右侧并以 `...` 结尾；所有字段使用本仓库真实数据，不照搬 Pi 的 LSP / RIK 概念：

| 字段位 | 本仓库数据源 |
| --- | --- |
| 运行时 / 版本号 | `read_version()` |
| 本轮耗时、`working Ns` | 本轮耗时；空闲时隐藏 |
| 上下文进度、`used/limit` | 上下文占用百分比与已用 / 上限 token |
| token | 累计输入 / 输出 token |
| 费用 | 网关返回的费用；无费用省略 `$` |
| provider / model / effort | 当前模型、供应商、effort 或权限状态 |
| 扩展计数 | 待办数、Skills / Prompts 数量 |
| 环境状态行 | 权限模式、打包态、MCP online / error 数、网关在线状态 |

L2 的 Footer 已按这套字段发布（第 2–3 行由 `_footer_tail()` 生成）：无扩展字段时只留 1 行，实际字段值与缺失省略规则见上。

#### L3 细节（鼠标 Copy / 折叠卡 / thinking / spinner）

全屏 TUI 上的 L3 交互（渲染层见 `cli/messages.py`，鼠标与按键见 `cli/completion.py`）：

- **鼠标 Copy**：用户消息末行的 `[Copy]` 与代码块围栏行的 `[Copy]` 都是可点击区域；点击后把**纯文本**（`copy_body`，代码块不含围栏与语言标记）写入剪贴板，状态行给反馈并 TTL 过期。
- **剪贴板后端**：Windows `clip`、macOS `pbcopy`、Linux `xclip` / `wl-copy`，全部不可用时退回 OSC52 转义（需终端支持）；失败不影响对话。
- **工具折叠卡**：工具行默认单行摘要（`✓ bash · ls -la · 0.4s ▸`），点击或 `Ctrl+O` 展开/折叠参数与结果，展开最多 6 行（超出末行 `…`）；只有工具消息可折叠。
- **thinking 分级色**：推理原文置灰斜体 + 按档位取色（`thinking_off` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`）；`THINKING_LEVEL=off` 或 `SHOW_THINKING=0`（默认）时只留一行 `…thinking…` 摘要。数据来自 `agent/llm.py` 的 `on_reasoning` 增量回调。
- **spinner**：`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` 10 帧 / 120ms，后台线程推进并经 `call_soon_threadsafe` 请求重绘，空闲停表；嵌在 Editor 顶边框。
- **滚动条**：Chat 宽度预留 1 列，内容不足时隐藏。
- 逐条证据见 [W1–W2 附加验收](docs/acceptance-extra.md) 第四节；L3 不做“选中任意区域复制”，只覆盖上述两个固定入口。

#### 宽度、降级与颜色

- 显示宽度：所有 pad / center / truncate / wrap 都按显示宽度计算，中文与全角符号计 2 列、emoji 按终端宽度规则处理；`_text_width` / `_pad` / `_truncate` / `_wrap_text` 需覆盖中文、emoji、全角标点的用例，避免边框错位。
- 宽度分级：≥100 列 Header 双列、命令名横向排列、进度条完整宽度；70–99 列 Header 堆叠、命令换行、路径缩写保留末两级；<70 列退化为纯文本行序列（Header 不再画框，布局仍按 12 行占位）。
- 高度分级（L2，`plan_layout`）：≥21 行 Header 12 / Footer 3 / Editor 带框；17–20 行 Footer 压 1 行、Editor 裸一行；14–16 行 Header 退单行；<14 行隐藏 Header（Chat 仍至少 1 行）。
- 降级：非 TTY、管道、日志重定向、`PERSONAL_AGENT_INPUT` 一次性模式一律不进全屏布局，走 L1 纯文本 print；`NO_COLOR` 无 ANSI 颜色但布局文本可读；`PERSONAL_AGENT_UI=rich|plain` 保留为截图 / 粘贴自检开关；Windows 老 conhost 的 truecolor 降色需在 Windows Terminal / ConPTY 真机回归。
- 颜色：全部来自 `cli/theme.py` 令牌，渲染函数不写死色值。第一批已合入 `bg` / `surface` / `border` / `text` / `muted` / `accent` / `success` / `warning` / `error` / `link` 10 个深色基准令牌；v3 第 3.2 / 3.3 节的用户消息、工具状态、Markdown 令牌随 L1 扩展。**不输出全屏背景填充**：`bg` 只作文档参考令牌，渲染层不得输出清屏背景块，局部底色只用于用户消息、工具状态和自定义消息；非 TTY、管道、`NO_COLOR` 模式不输出背景 ANSI。
- 终端背景跟随用户终端主题，不用 `bg` 铺满全屏；这是与 v2 方案差异最大的一条，回归时按「输出里没有背景 ANSI 与清屏序列」核对。

### 权限闸门与计划模式（阶段 III）

权限由 `PERMISSION_MODE` 全局三档控制，闸门统一在分发前的 `tools/registry.py::check_tool_permission()`（不是各工具自查）：

| 模式 | 写文件 / 编辑 | `run_shell` | 待办写入 | 后台任务 |
| --- | --- | --- | --- | --- |
| `readonly` | 一律拒绝 | 一律拒绝 | 拒绝 | 拒绝 |
| `ask`（默认） | 需 `confirm=true` | 只读白名单免确认，其余需 `confirm=true` | 放行（非高风险写） | 需 `confirm=true` |
| `auto` | 放行 | 放行 | 放行 | 放行 |

- **确认协议（`ask`）**：工具先返回 `needs_confirmation`（带动作 / 目标 / 「用户同意后带 `confirm=true` 重试」），模型把要做什么告诉用户，用户明确同意后再带 `confirm=true` 重试同一工具；`confirm` 不是布尔一律拒。终端里没有单独的 y/n 弹窗，确认是“模型转述 + 二次调用”。
- **风险分级**：写文件 / 编辑标 `confirm_required`，待办写入只标 `mutating`（不需确认）；`run_shell` 只读白名单（`readonly_call`）免确认。
- **计划模式**（`/plan` 进、`/apply` 退）：会话级只读态，与权限模式**叠加**（`auto + plan` 仍只读）。进入后 mutating 工具从下发 schema 里消失，直接点名调用也会被闸门拒（`permission_blocked=plan`），系统提示要求先给计划与步骤；全屏 Footer 环境行会多出「计划模式」。会话态不落盘，重启回 `normal`。
- 逐条结果见 [阶段 III 验收](docs/acceptance-phaseIII.md) 与 [W1–W2 附加验收](docs/acceptance-extra.md)。

### 子代理（`spawn_subagent`）

- 工具 `spawn_subagent(task)`：把一次**只读**子对话的最终回复作为工具结果返回主会话（参数只有 `task`，本身不是 mutating 工具，不触发权限确认）。
- 限制：只读工具子集（`readonly_tool_names(exclude={"spawn_subagent"})`，不能写文件 / 跑命令 / 再派生）、最大深度 1（`SUBAGENT_MAX_DEPTH`）、超时 60 秒（`SUBAGENT_TIMEOUT`，上限固定 60）、不落主历史（`persist_history=False`）。
- 失败 / 超时 / 空回复都转可读 `ok:false`，主对话继续；任务太大只能拆小重试。用例 `tests/test_w3_plan_subagent.py`（32 例），见 [阶段 III 验收](docs/acceptance-phaseIII.md)。

### 斜杠命令补全（阶段 I-A）

交互终端里输入 `/` 立即弹出命令下拉，第二列是与 `/help` 同源的命令说明；继续输入按命令名做大小写不敏感子串过滤，`↑/↓` 移动高亮，`Tab`/`Enter` 选中，`Esc` 关闭；已进入参数态（命令词后有空格）不再弹命令菜单。候选表来自 `cli/commands.py` 的 `COMMAND_HELP`，`cli/completion.py` 的 `register_commands()` 已留好技能/模板/MCP prompts 的追加位置（阶段 II）。

实测（`cli/completion.py` 的 `CommandCompleter`，2026-12-01）：

```text
'/mem'          → memory  查看偏好与记忆计数；/memory add|list|forget 管理事实记忆
'/CH'           → chat    会话快照：/chat save <标签> 保存当前会话，/chat list 列出
'/'             → 11 条命令（help models model usage todos memory chat resume config clear exit）
'/memory add x' → 无候选（已进入参数态，不弹命令菜单）
```

- 只在真正的交互终端启用：管道/重定向、一次性模式、`unittest`/`pytest` 进程内一律退回裸 `input()`；`PERSONAL_AGENT_INPUT=plain` 强制降级，`=prompt` 强制启用。
- prompt_toolkit 未安装或初始化/读取失败时打一条 WARNING 并永久降级到 `input()`，不中断 REPL。

### 命令

| 命令 | 用途 |
| --- | --- |
| `/help` | 列出命令帮助 |
| `/models` | 从网关刷新并列出可用模型 |
| `/model` | 显示当前模型 |
| `/model <模型名>` | 切换当前进程会话模型；重启后不保留 |
| `/usage` | 查看 token 用量汇总（请求次数、输入/输出/缓存 token、费用） |
| `/usage requests <n>` | 查看最近 n 条请求记录（时间、模型、状态、输入/输出、耗时） |
| `/config` | 展示网关地址（Key 掩码）、当前/默认模型、日志级别、数据目录、历史上限 |
| `/todos` | 查看待办及状态 |
| `/memory` | 查看偏好和记忆条目计数 |
| `/memory add <内容>` | 新增一条事实记忆（写入 `memory.json`） |
| `/memory list` | 列出全部事实（id、时间、正文） |
| `/memory forget <id>` | 按 id 删除一条事实 |
| `/skills` | 列出可用技能（项目 `skills/` 优先，用户目录兜底，带来源标签与同名冲突警告） |
| `/skill:<名称>` | 手动把该技能正文追加到本轮系统提示（一次性，下一行输入后清空）；也可让模型自己调 `load_skill` |
| `/prompts` | 列出提示词模板（`prompts/*.md` → `/<模板名>`） |
| `/<模板名> <参数>` | 执行提示词模板：`$ARGUMENTS` 替换为参数；无占位符时参数追加到末尾 |
| `/mcp` | MCP 面板：server 状态 / 工具数 / prompt 数；无配置时给配置指引 |
| `/mcp tools` | 已注册的 MCP 工具清单（`mcp__<server>__<tool>`） |
| `/mcp prompts` | 各 server 的 prompt 及斜杠命令名（`/mcp__<server>__<prompt>`） |
| `/mcp__<server>__<prompt> [参数=值 …]` | 取回该 MCP prompt 并作为本轮用户输入发送给模型 |
| `/tasks` | 列后台任务（状态 / 耗时 / 命令摘要）；`/tasks show <id>` 看输出尾部 |
| `/session` | 显示当前会话（id / 名称 / 历史条数） |
| `/session new [名称]` | 新建并切换到新会话（独立历史与会话模型；待办/记忆共享） |
| `/session list` | 列出全部会话，`*` 标当前 |
| `/session switch <id 或 名称>` | 切换会话（恢复其历史与会话模型） |
| `/plan` | 进入计划模式：只读规划，写文件与执行命令被禁用 |
| `/apply` | 退出计划模式，恢复写文件与执行命令 |
| `/chat save <标签>` | 保存会话快照（历史 + 待办 + 模型） |
| `/chat list` | 列出会话快照 |
| `/resume <标签>` | 恢复快照：写回历史与待办、会话模型；覆盖前自动备份 `*.bak` |
| `/clear` | 清空当前会话上下文，不删除持久化历史 |
| `/exit`、`exit`、`quit`、`退出` | 退出交互模式 |

命令名忽略大小写；命令参数会 trim 首尾空白。未知命令显示提示并引导输入 `/help`。

技能与模板命令是动态的：`/skills`、`/prompts` 来自 `COMMAND_HELP` 与目录扫描，模板文件名直接成为命令名（如 `prompts/writing.md` → `/writing`）。内置命令优先：同名模板不会盖掉 `/help` 这类内置命令。技能名/模板名只允许小写字母、数字与 `.` `-` `_`（大小写不敏感）；会话快照标签只允许字母、数字、下划线、短横线，长度 1–32。

### 记忆与会话快照

- 事实记忆：`DATA_DIR/memory.json`，条目形如 `{"id": "fact_001", "text": "…", "created_at": "2026-12-01T10:50:46"}`；id 取「现存最大编号 + 1」，删除最大编号后该编号会被下一条新增复用。启动时把最近 20 条、单条截断 200 字注入系统提示的 `[长期记忆]` 段落。
- 会话快照：`DATA_DIR/sessions/<标签>.json`，含 `tag`、`saved_at`、`model`、`history`、`todos`，不含任何 API Key 或网关地址。`/resume` 只把快照里的模型写回当前会话（与 `/model` 一致，不改配置文件），并把被覆盖的 `history.json` / `todos.json` 先备份为 `*.bak`。
- 实测输出（2026-12-01，`DATA_DIR` 指向临时目录）：

```text
> /memory add 偏好用中文回答，简洁一点
已记住（fact_001）：偏好用中文回答，简洁一点
> /memory list
事实记忆（1 条）：
  fact_001  [2026-12-01 10:50:46]  偏好用中文回答，简洁一点
> /memory forget fact_001
已忘记：fact_001
> /chat save work
已保存会话快照「work」（2026-12-01 10:50:46）：
  历史：0 条 · 待办：0 条 · 模型：maas-qianwenaiapi/deepseek-v4.1-flash-1017
> /resume work
已恢复会话快照「work」（保存于 2026-12-01 10:50:46）：
  历史：0 条 · 待办：0 条
  模型：maas-qianwenaiapi/deepseek-v4.1-flash-1017（已写入当前会话，未改动配置文件）
  覆盖前备份：无（原数据文件不存在）
```

### `/config`

展示当前运行配置，敏感值全程掩码。实测输出：

```text
运行配置：
  网关地址：http://127.0.0.1:3425/v1
  API Key：magp****holder
  当前会话模型：pdd/deepseek-v4.1-flash-1017（默认）
  默认模型：pdd/deepseek-v4.1-flash-1017
  日志级别：INFO
  数据目录：C:\path\to\project\data
  历史上限：10
```

- “当前会话模型”会标出来源（默认配置 / 会话切换）。
- 未设任何 Key 时也能查看，Key 行会给可读占位而不是报错。

### `/usage` 用量查看

命令形态：`/usage` 看汇总，`/usage requests <n>` 看最近 n 条记录（`n` 省略时默认 5，上限 200）；数据只读本机网关，且只取 `MAGPIE_CALLER_ID` 对应的记录，不展示其他应用的请求。

实测 `/usage` 输出（2026-11-30，本机 Magpie）：

```text
用量汇总（period=30d · agent=personal-agent）：
  请求次数：26
  输入 token：12,445
  输出 token：468
  缓存读 token：9,344
  缓存写 token：0
  错误：0
  费用：0.001628
  统计起点：2026-11-01 00:00:00
```

实测 `/usage requests 2` 输出：

```text
最近请求（period=30d · agent=personal-agent · 共 26 条）：
  时间                模型                            状态  输入/输出      耗时
  2026-11-30 17:01:38 sn-deepseek-v4-1-flash-1017    200   44/28         1.9s
  2026-11-30 17:00:20 sn-deepseek-v4-1-flash-1017    200   67/26         3.8s
```

- 汇总区会先标 `period` 与 `agent`；逐条表字段为时间 / 模型 / 状态 / 输入输出 token / 耗时。
- 费用只在网关返回 cost 时展示；字段缺失（如未返回 `session`）不补 0。
- 网关的 `/magpie/usage` 忽略 `agent=` 参数，汇总取的是响应里 `agents[]` 的 `personal-agent` 分项（`scope=agent`）；查不到该 Agent 时字段为 `None`。
- 网关不可达/非 200/坏 JSON 时返回可读中文提示（`/usage 失败：…`），不中断 REPL、不打印堆栈。

需要直查数据层时也可以用：

```powershell
python -c "from agent import provider; print(provider.get_usage_summary())"
```

### 工具

CLI 注册表包含：`summarize_items`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file`，阶段 I 的 `write_file`、`edit_file`、`list_dir`、`run_shell`、`web_search`、`fetch_url`，以及后续新增的 `download_url`（安全下载到 artifacts）、`load_skill`（技能自动加载）、`spawn_subagent`（只读子代理）、`run_in_background`（后台任务）、`propose_patch`（只读预览补丁）与 `apply_patch`（原子应用补丁），以及 B11 的 `browser_open` / `browser_read` / `browser_click` / `browser_fill`（**仅限用户授权本地 fixture origin** 的无头 Chrome CDP 管道能力）；另有示例工具 `echo_params`。`echo_params` 标为 `hidden`，不下发给模型；实际可见条目以运行时 `get_tool_schemas()` 为准（还会按权限模式/工具子集过滤）。待办写入统一走 `add_todo`；工具通过 `tools/registry.py` schema 供模型选择，并统一返回 `{ok, data, message}`；写操作与 shell 受全局权限闸门约束（见《权限闸门与计划模式》）。

| 工具 | 用途 | 参数 | 结果重点 |
| --- | --- | --- | --- |
| `summarize_items` | 汇总文本、提取 URL 和后续动作 | `items: list[str]` | `topic`、`key_points`、`follow_ups`、`count`、`links`、`actions` |
| `add_todo` | 唯一待办写入入口 | `text: str` | 新 todo 条目 |
| `list_todos` | 列出或按状态筛选待办 | `status?: pending/done` | todos 与 count |
| `complete_todo` | 将指定待办标为完成 | `id: str` | 更新后 todo |
| `read_text_file` | 按固定项目根读取文本，拒绝越界 | `path: str` | 文本与截断信息 |
| `write_file` | 在项目根内新建/覆盖 UTF-8 文本；默认不覆盖已存在文件 | `path`、`content`、`overwrite?` | 字节数、`created`/`overwritten` |
| `edit_file` | 精确字符串替换：`old` 必须唯一命中，0 次或多次直接报错 | `path`、`old`、`new` | `replacements`、字节数 |
| `list_dir` | 目录树（类型/字节/行数；深度 ≤ 3，排除 `.git`/`.venv`/`__pycache__`） | `path?`、`depth?` | `entries` 与 `count` |
| `run_shell` | 受控执行一条命令（不经 shell 解释器，不支持管道/重定向） | `command`、`timeout?`（1–600 秒） | `exit_code`、`stdout`、`stderr`、`truncated`、`timed_out`、`duration_ms` |
| `web_search` | 联网搜索（Tavily / Brave，按 `SEARCH_PROVIDER`） | `query`、`time_range?`（day/week/month/year） | 标题、链接、摘要、时间 |
| `fetch_url` | 抓取 URL 正文（HTML 去导航/广告；PDF 走可选 pypdf） | `url`、`max_chars?` | `title`、`content`、`chars`、`truncated` |
| `read_attachment` | **只读**读取工作区内的合成附件（CSV/TSV/文本 PDF/图像头）；无 OCR、无视觉、无模型上传 | `path`、`max_chars?` | `format`、`bytes`、`columns`/`rows`/`row_count` 或 `text`/`width`/`height`、`truncated`、`side_effect_state=none` |
| `download_url` | 下载 http/https 文件到工作区 `artifacts/`（HTML 错误页/超限/路径穿越直接拒绝） | `url`、`filename?`、`max_bytes?`、`overwrite?` | `path`、`bytes`、`sha256`、`content_type`、`final_url`、`side_effect_state` |
| `propose_patch` | **只读**解析工作区内受限 unified diff：仅限已存在 UTF-8 文本文件，拒绝越界/链接/二进制，返回规范预览与前后 sha256，不写文件 | `patch: str` | `files`、`additions`、`deletions`、`hunks`、`preview`、`applied=false` |
| `apply_patch` | 原子应用工作区内受限 unified diff：任一 hunk/校验/写入失败回滚全部文件；readonly 拒绝、ask 必须真实审批 | `patch: str` | `files`（前后 sha256）、`additions`、`deletions`、`side_effect_state`、`rolled_back` |
| `echo_params` | 注册表插拔示例，仅用于测试/演示（`hidden`，不下发给模型） | JSON object | 回显的 data |
| `load_skill` | 按名载入一个技能的完整正文（模型自动加载） | `name: str` | `name`、`description`、`source`、`body` |
| `spawn_subagent` | 派生一个**只读**子对话并返回其最终回复 | `task: str` | `reply`、`depth`、`duration_ms`、`allowed_tools` |
| `run_in_background` | 提交一条后台命令（受 `PERMISSION_MODE` 约束） | `command: str` | `task_id`、`status`、`command`、`max_tasks` |
| `browser_open` | 无头 Chrome 打开**用户已授权的本地 fixture** 页面：origin 必须精确出现在 `PERSONAL_AGENT_BROWSER_ORIGINS`（http + 回环主机 + 显式端口）；未配置返回 `browser_origins_unconfigured`。CDP Fetch 按精确 origin 拦截文档/重定向/子资源，Chrome 只走 `--remote-debugging-pipe` 私有管道 | `url`、`max_chars?` | `title`、`url`、`final_url`、`text`、`truncated`、`untrusted_content=true` |
| `browser_read` | 读取当前已授权 fixture 页面（只读、有界） | `max_chars?` | `title`、`url`、`text`、`truncated`、`untrusted_content=true` |
| `browser_click` | 按 CSS 选择器点击已授权 fixture 页面（mutating + confirm_required；CAPTCHA/登录/支付标记 → `needs_human`） | `selector` | `selector`、`url`、`side_effect_state=clicked` |
| `browser_fill` | 填写非密码文本输入框（mutating + confirm_required；密码框/登录标记 → `needs_human`；真实域名一律 `needs_confirmation`） | `selector`、`text` | `selector`、`chars`、`url`、`side_effect_state=filled` |
| `browser_screenshot` | 当前页面截图保存到 `artifacts/`（只读页面；授权 fixture 或 `BROWSER_ALLOWED_ORIGINS` 真实域名；登录/验证码/支付标记 → `needs_human`） | `filename?` | `path`、`bytes`、`sha256`、`url`、`untrusted_content=true` |

工具参数由 registry schema 在 handler 前校验，非法参数不会进入 handler。新增工具须新增 handler 并登记 `ToolSpec`，不需要改 graph 节点。`save_note` 与待办写入重叠，已移除，由 `add_todo` 统一处理。

边界与权限（阶段 I）：

- 文件工具（`read_text_file`/`write_file`/`edit_file`/`list_dir`）一律限定在项目根内，拒绝 `../` 越界与根外绝对路径。
- `run_shell` 受 `PERMISSION_MODE` 约束：`readonly` 拒绝全部命令；`ask`（默认）只放行 `dir/ls/cat/type/head/tail/where/which/echo`、`git status|log|diff`、`python --version`，且拒绝重定向、管道、命令串联、反引号与 `$` 等元字符；`auto` 放行任意命令。命令解析成 argv 直接启动进程，因此管道与重定向天然不生效。
- 权限模式（`PERMISSION_MODE`）对**写类工具**同样生效（阶段 III）：`readonly` 全拒；`ask` 下 `write_file` / `edit_file` / `run_shell`（非只读白名单）/ `download_url` 必须由真实用户审批（内核建立 `approved_tool_call` 作用域），模型自行补 `confirm` 不构成授权；`auto` 放行。实现见 `tools/registry.py::check_tool_permission()` 与各 handler 的第二层权限检查，详见《权限闸门与计划模式》。
- `download_url` 的产物固定保存在 `<workspace>/artifacts/`：先写同目录临时文件，校验大小/内容类型后再原子改名；HTML 错误页、超过上限、HTTP 错误或超时会删除临时文件，不留半截产物；默认不覆盖已有文件，下载的内容不会被执行。
- `propose_patch` / `apply_patch` 只接受工作区内**已存在**的 UTF-8 文本文件：最多 256 KiB 补丁、8 个文件、32 个 hunk、单 hunk 400 行，单文件读写上限 1 MiB；拒绝 `..` 穿越、根外绝对路径、符号链接/目录联接点、`/dev/null` 新建/删除、重命名/复制/模式变更与二进制/NUL 内容。`apply_patch` 先内存计算全部 hunk，再写同目录临时文件并原子改名；上下文校验或写入失败会回滚已替换文件并返回 `side_effect_state=none`、`partial_changes=false`，不会留下半截改动。`propose_patch` 不运行测试；诊断/重测流程必须以真实重测结果为准，补丁应用后测试仍失败时不得报告为已修复。
- `web_search` 未配置密钥时返回可读失败（「未配置搜索 API Key：请设置环境变量 `SEARCH_API_KEY`（当前提供商 tavily），或 `TAVILY_API_KEY`」）；对外 HTTP 失败、非 2xx、二进制内容、非法 scheme 都转成可读提示，不抛栈。
- `browser_*` 仅服务**用户显式授权的本地 fixture**：origin 必须逐项写在 `PERSONAL_AGENT_BROWSER_ORIGINS`（精确 `http://<loopback>:<port>`，逗号分隔）；未配置时 `browser_open` 返回 `browser_origins_unconfigured`，不存在“任意回环端口”回退。Chrome 以 `--headless` 启动、使用临时 `--user-data-dir`（尽力收紧到当前用户 ACL），并用 `--host-resolver-rules` 阻断非回环 DNS；CDP Fetch 对文档、302/JS 重定向与子资源逐请求复核**精确 origin**，未授权 origin 直接 `failRequest`，不会接触目标端口。CDP 只通过 Node helper（`tools/cdp_pipe_proxy.mjs`）以 `--remote-debugging-pipe` 的 fd3/fd4 私有管道传输，不读取 DevTools 活动端口文件、不连接任何调试 TCP/WebSocket；Node/helper/管道不可用时返回 `browser_transport_unavailable`，不回退到无认证端口。页面标题/正文始终标记 `untrusted_content=true`，是数据而不是指令，不能据此自我授权、审批或读取工作区文件。`browser_open` 属 mutating 但 `confirm_required=false`；`browser_click` / `browser_fill` 属 mutating + confirm_required，`ask` 下必须由真实用户/UI 审批（`tools.registry.approved_tool_call`），模型参数里的 `confirm`/`approved` 不构成授权，`readonly` 一律拒绝。动作前命中 CAPTCHA/登录/支付标记或目标为密码框时返回 `needs_human` 且不执行；缺失选择器返回安全错误。退出时终止 Chrome/Node 并删除临时 profile。该能力需要本机已安装 Chrome 与 Node（无需 npm 安装依赖），缺失时返回精确错误，不会自动下载或安装任何东西。

实测样例（2026-12-01，工作目录与 `DATA_DIR` 均指向临时目录）：

```text
write_file notes/a.txt              → {"ok": true, "path": "notes/a.txt", "bytes": 20, "created": true}
edit_file notes/a.txt "第二行"→"第二行（已改）" → {"ok": true, "replacements": 1, "bytes": 32}
list_dir notes depth=2              → 1 个条目：a.txt 32 字节 2 行
run_shell "git log --oneline -1"    → exit_code 0，stdout 一行，duration_ms 108
fetch_url https://example.com       → 已抓取 example.com：Example Domain，正文 156 字符
```

`echo_params` 是插拔验证用的示例工具，已在注册表里标为 `hidden=True`：仍可登记与直接调用（测试用），但**不随 `get_tool_schemas()` 下发给模型**；模型实际可用的工具以上面非 hidden 条目为准，数量随阶段扩充。

### 附件读取（`read_attachment`，B13 安全子集）

`read_attachment` 只读取工作区内已存在的附件，全部处理在本地完成：

| 类型 | 读取方式与上限 | 返回重点 |
| --- | --- | --- |
| CSV / TSV | 标准库 `csv` **严格解析**（坏引号即 `invalid_csv`）；最多 1000 个数据行；单元格一律按文本返回，`=SUM(...)`、`@cmd` 等公式样内容保留字面量，**绝不求值/执行** | `columns`、`rows`、`row_count`、`truncated` |
| 文本 PDF | 只抽取未压缩或 `FlateDecode` 内容流中的简单 `Tj` / `TJ` 文本操作数；不依赖 `pypdf`，不安装额外依赖 | `text`、`total_chars`、`max_chars`、`truncated` |
| PNG / JPEG / GIF / BMP / WebP | 只读文件头，返回格式与宽高；文件头无效或扩展名不符即 `invalid_image` | `width`、`height`、`vision_supported=false`、`ocr=false` |
| 其它/二进制/可执行文件 | 拒绝，不转储任何内容 | `unsupported_type` |

限制与边界：

- 单文件最大 **5 MiB**，超限返回 `file_too_large`，不会先读入内存再判断。
- 路径必须位于 `config.workspace_root()` 内；拒绝 `..` 穿越、根外绝对路径、符号链接与 Windows 联接点（junction）。
- `max_chars` 默认 8000，必须是正整数，超过 20000 按上限收敛；PDF 文本与 CSV/TSV 单元格总量超出时截断并置 `truncated=true`。
- 加密、损坏、扫描件、非 PDF 文件头或使用不支持编码的 PDF 抽不出文本时统一如实返回 `pdf_text_unsupported`（`detail` 区分原因），**不编造内容**。
- **仅文本抽取 / 视觉不支持**：图像只返回文件头元数据（`vision_supported=false`），不做 OCR；不上传云端、不调用 OCR 服务或模型、不发起网络请求。
- 工具只读：所有结果都带 `side_effect_state="none"`，不写文件、不修改附件。

验收测试全部使用临时合成的 CSV/TSV/PDF/图像夹具：

```powershell
cd cli
..\.venv\Scripts\python.exe -m unittest tests.test_attachment_tool -v
```

### Office 文档（M5 本地 DOCX/XLSX 子集）

M5 新增 `tools/ooxml_tool.py`，只用标准库 `zipfile` + `xml.etree.ElementTree`
读取/生成最小 DOCX/XLSX。它**不是**完整 Office 库：不保留样式、图片、页眉页脚、
批注、域、修订、合并单元格、图表或数据透视表，不计算公式，不做 OCR，也不声称
与 Office 往返一致；旧版 `.doc`/`.xls` 不支持。全部处理在本地完成，不联网、
不调用模型。

| 类型 | 读取（`read_office_document`） | 生成（`write_office_document`） |
| --- | --- | --- |
| DOCX | `word/document.xml` body 下的段落（`w:t`/`w:tab`/`w:br`）与简单表格（行/单元格文本） | 段落 + 表格行 → 最小 DOCX；输出必须是新路径，随后可被本工具读回 |
| XLSX | `xl/workbook.xml` 工作表名、`xl/_rels/workbook.xml.rels`、`xl/sharedStrings.xml`、`xl/worksheets/sheet*.xml` 的共享/内联字符串、数字、布尔、错误字面量与公式缓存值 | 工作表名称 + 行/单元格值（`str`/`int`/`float`/`bool`/`None`）→ 最小 XLSX；字符串用内联字符串，`None` 表示空单元格 |

返回结构统一为 `{"ok", "data", "message"}`：DOCX 读取返回 `paragraphs`、
`tables`、`paragraph_count`、`table_count`、`truncated`；XLSX 返回
`sheet_names`、`sheets`（每项含 `name`/`rows`/`row_count`/`column_count`）、
`sheet_count`。失败带 `error_code` 与 `side_effect_state="none"`；写入成功带
`created=true`、`bytes` 与 `sha256`。

限制与安全边界：

- 输入文件最大 **10 MiB**；ZIP 条目数 ≤ **256**、单条目解压 ≤ **8 MiB**、
  全部条目解压合计 ≤ **32 MiB**、单条目压缩比 ≤ **500**。超限直接失败，不做
  “尽量解析”。
- 拒绝 ZIP 条目穿越（`..`）、绝对路径（`/`、盘符、反斜杠）、重复名称、符号
  链接条目、加密条目、`vbaProject.bin` 宏，以及任何外部关系
  （`TargetMode="External"` 或带 URI scheme 的 `Target`）。
- 解析 XML 前先拒绝 `<!DOCTYPE` / `<!ENTITY`，避免 DTD/XXE 与实体膨胀；
  ElementTree 不获取外部实体。XML 部件仅按 UTF-8 解析，UTF-16/UTF-32
  直接拒绝，避免用其他编码绕过声明扫描。
- 路径必须位于 `config.workspace_root()` 内，拒绝 `..` 穿越、根外绝对路径、
  符号链接与 Windows 联接点（junction）。
- 写入先在同目录临时文件中完成并 `fsync`，再用硬链接/原子改名提交；目标已
  存在时直接返回 `output_exists`，绝不覆盖；任何失败都会删除临时文件，不留
  半截产物。生成后会用读取端同一套 ZIP 上限自检，保证刚写出的文件可被读回。
- 读取数量上限：DOCX 段落 10000、表格 100、表格行 50000、表格单元格
  100000（超出截断并置 `truncated=true`）；XLSX 工作表 64、每表 20000 行、
  256 列、200000 单元格、单元格文本 32767 字符（超出返回 `limits_exceeded`）。
- **明确不支持**：OCR、扫描件、复杂 Office 保真、公式计算/重算、宏、外部
  链接资源、旧版二进制 Office 格式。

验收测试全部使用临时合成的 DOCX/XLSX/ZIP 夹具，包含读回、哈希不变与恶意
ZIP/XML 用例：

```powershell
cd cli
..\.venv\Scripts\python.exe -m unittest tests.test_ooxml_tool -v
```

### 技能与提示词模板（阶段 II）

技能：`skills/<名称>/SKILL.md`（项目根；开发态是仓库根，打包态是 exe 所在目录）优先，其次 `%APPDATA%\personal-agent\skills\<名称>\SKILL.md`。文件开头可写 frontmatter：

```markdown
---
name: example
description: 一句话说明这个技能做什么
---
技能正文：模型拿到后会照着执行的指令。
```

- 只解析 `---` 块里的 `key: value`（`name`、`description`），不引入 pyyaml；`name` 缺省用目录名。frontmatter 缺结束分隔符、正文为空、名称不合法（只允许小写字母、数字与 `.` `-` `_`）的条目会被跳过并记 WARNING，不影响启动。
- 同名冲突：项目版本优先，用户版本被忽略；`/skills` 的「警告」段与日志里的 WARNING 都会列出两份路径。两个扫描根解析到同一物理目录时只扫一次（避免打包/回退布局把同一目录误判成两份）。
- `/skills` 实测输出（仓库自带的 `skills/example/`）：

```text
可用技能（1 个）：
  example  [项目]  示例技能：把口语化的草稿改写成可以直接发出去的书面表达
用 /skill:<名称> 载入该技能完整指令（一次性，本轮生效）。
```

- `/skill:<名称>`：把技能正文一次性附加到本轮系统提示（`[已加载技能 <名称>]` + 正文）；下一行输入自动清空，尚未使用前不会丢。系统提示另有一段 `[可用技能]`（最多 8 条、描述截断 120 字），供模型判断何时提示用户加载技能。
- **自动加载（`load_skill` 工具）**：`[可用技能]` 段会把模型引向 `load_skill(name)` —— 模型遇到匹配的任务时直接调工具拿回完整正文继续作答，不要求用户先手动 `/skill:`；两者共用同一份扫描结果（大小写不敏感、精确名优先、同名按项目优先）。

提示词模板：`prompts/<名称>.md`（项目）与 `%APPDATA%\personal-agent\prompts\<名称>.md`（用户），文件名即命令名；同样项目优先，同名冲突记 warning。

- `/prompts` 实测输出（仓库自带的 `prompts/writing.md`）：

```text
提示词模板（1 个）：
  /writing  [项目]  把给定的文字改写得更通顺、更适合直接发送
用法：/<模板名> <参数>（模板中的 $ARGUMENTS 替换为参数；无占位符时追加到末尾）。
```

- `/<模板名> <参数>`：把模板正文渲染后作为**本轮用户输入**交给内核（照常走一轮对话、进历史）。正文含 `$ARGUMENTS` 时全部替换为参数；不含时把参数追加到末尾；参数为空则原样执行。内置命令优先，同名模板不会覆盖 `/help` 等内置命令。
- 技能与模板都会追加到斜杠命令补全候选（`skill_command_entries()` / `prompt_command_entries()`），与 `/help` 同源。

### MCP 客户端（阶段 II）

MCP server 声明放在 `<DATA_DIR>/mcp.json`（开发态仓库 `data/`，打包态 `%APPDATA%\personal-agent\`）。文件不存在 = 不启用 MCP，默认行为完全不变。

```json
{
  "servers": [
    {
      "name": "filesystem",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/tmp"],
      "env": {}
    },
    {
      "name": "remote",
      "url": "https://example.com/mcp",
      "headers": {"X-Example": "1"}
    }
  ]
}
```

- 两种传输：stdio 型用 `command`/`args`/`env`；Streamable HTTP 型用 `url`（可选 `headers`）。条目缺 `name`、或既无 `command` 又无 `url` 会被忽略；配置文件坏 JSON/结构不对只记 WARNING，不影响启动。
- 工具命名：`mcp__<server>__<tool>`（非法字符替换为 `_`，总长 ≤ 64）；description 取 MCP 的说明，`parameters` 取其 `inputSchema`。MCP 工具与内置工具走同一张注册表、同一套参数校验与 `{ok, data, message}` 返回；调用结果的文本块放在 `data.content`，`isError` 为真时 `ok=false`。
- 失败只影响单个 server：命令不存在、URL 连不上、握手超时都会把该 server 标为 `offline` 并记 WARNING（`get_mcp_status()` 的 `errors` 里可查），其余 server 照常注册、主会话不中断。连接超时用 `MCP_CONNECT_TIMEOUT`（默认 20 秒），单次工具调用超时用 `MCP_CALL_TIMEOUT`（默认 60 秒）。
- 开关：`MCP_ENABLED` 留空时**仅当 `mcp.json` 存在才启用**；`0/false/off/no` 强制关闭，`1/true/on/yes` 强制开启（仍需配置文件）。
- 生命周期：首轮对话前注册一次（`ensure_mcp_registered()`，进程内幂等），退出时 `shutdown_mcp()` 关闭会话与 stdio 子进程。注册后模型可见工具 = 内置 14 个 + MCP 工具；实测接入官方 filesystem server（16 个工具）后为 30 个，工具名形如 `mcp__filesystem__read_text_file`。
- **prompts（阶段 II / W1）**：除了 tools，MCP 的 prompt 能力也接入了：`list_prompts()` 聚合在线 server 的 prompt（离线 server 跳过，`get_mcp_status()` 带 prompt 计数），`get_prompt()` 把 messages 拼成纯文本；每个 prompt 映射成斜杠命令 `/mcp__<server>__<prompt>`，参数写 `key=value`，取回的内容作为本轮用户输入。`/mcp` 看总览、`/mcp tools` 看工具、`/mcp prompts` 看 prompt 及命令名；没有 `mcp.json` 时面板给配置指引。

## 阶段 V：后台任务、多会话与桌面通知

### 后台任务（`run_in_background` + `/tasks`）

- 工具 `run_in_background(command, confirm?)` 提交一条后台命令，返回 `task_id` / `status` / `max_tasks`；权限口径与其它写类工具一致：`readonly` 拒绝、`ask` 需 `confirm=true`、`auto` 放行。
- 并发上限 `BG_MAX_TASKS`（默认 3，范围 1–10），超出的排队（`queued`）；单任务超时 `BG_TIMEOUT`（默认 600 秒，范围 1–600），超时标失败；任务输出只保留尾部 2000 字符。
- 状态：`queued` / `running` / `ok` / `error`（排队 / 运行中 / 完成 / 失败）。`/tasks` 列任务（状态 / 耗时 / 命令摘要），`/tasks show <id>` 看输出尾部；空列表会提示如何提交。
- 任务完成会触发监听：刷新界面，并按 `NOTIFY_DESKTOP` 推一条桌面通知。

### 多会话（`/session`）

- `/session` 看当前会话（id / 名称 / 历史条数）；`/session new [名称]` 新建并切换；`/session list` 列出全部（`*` 标当前）；`/session switch <id 或 名称>` 切换。
- **隔离**：历史文件（默认会话仍用 `DATA_DIR/history.json`，非默认用 `DATA_DIR/sessions/<id>/history.json`，靠 `HISTORY_FILE` 覆盖实现）、界面消息模型、会话模型（`active_model`）。
- **共享**：待办 / 事实记忆 / 偏好仍然只有一份（`DATA_DIR/todos.json` 等），切会话不会拆开它们。
- 当前会话指针落 `DATA_DIR/current_session.json`，下次启动回到该会话；全屏 Footer 只在切换过会话后显示会话名；`/clear` 只清当前会话上下文，不删会话。

### 桌面通知（`NOTIFY_DESKTOP`）

- 默认开启；触发点是后台任务完成（标题「私人助理 · 后台任务完成」，正文带任务 id / 状态 / 命令摘要）。
- Windows 走 PowerShell `Windows.UI.Notifications` toast（脚本先检查通知设置是否为 `Enabled`）；macOS 用 `osascript display notification`；Linux 用 `notify-send`。
- 任一通道失败（未安装 / 超时 / 非零退出 / 通知被关）一律回退终端 bell，不影响对话；`NOTIFY_DESKTOP=0` 关闭。

### 浏览器自动化 MCP（入口）

本仓库只提供**入口与文档**：[浏览器自动化 MCP 入口](docs/mcp-browser-example.md) 给出 Playwright MCP 的 `mcp.json` 示例（stdio + `npx`、`--headless`、`--isolated`、Windows `npx.cmd` 变体、`PLAYWRIGHT_BROWSERS_PATH=0`）。仓库不自动安装 Playwright、不打包浏览器内核；机器上没有 Node/npx 时该 server 直接离线（属预期降级），工具与 prompt 仍走 `mcp__<server>__<tool>` / `/mcp__<server>__<prompt>` 通道。

### 模型元数据（上下文上限与费用）

- 数据源：`provider.list_model_details()` / `get_model_info(model_id)` 解析网关 `/models` 的 `context_window`（兼容 `context_length`）、`max_output_tokens`、`pricing.prompt` / `pricing.completion`、`owned_by`；缺失字段一律 `None`（不补 0），按 id 精确匹配 + `provider/model` 前缀剥离后的唯一名回退，缓存 60 秒 TTL，网关失败不抛栈。
- **上下文上限**：`cli/app.py::_context_limit()` 的优先级是 **模型元数据 → `CONTEXT_WINDOW` → 未知**。实测 `pdd/deepseek-v4.1-flash-1017` 元数据给 1,000,000 tokens，Footer 显示 `≡ █░░ 0.3% · 3.3k/1M`；元数据与配置都没有时只显示 `≡ 3.3k`。
- **费用**：`_estimate_round_cost()` 按 `prompt_price` / `completion_price` × 本轮输入 / 输出 token 估算，`_add_cost()` 做会话累计，Footer 右侧显示如 `$0.00051`。这是**按网关价目的估算，不是 Magpie 用量页的账单**；单价缺失、或本轮 usage 缺失时整段省略（不写 `$0.00`），4–6 位小数避免小额被抹成 0。
- **`/config` 增两行**：`模型上下文窗口：1,000,000 tokens`（取不到显示「未知」）与 `模型单价：输入 $0.15 / 1M tokens（$0.00000015 / token） · 输出 $0.60 / 1M tokens（…）`（取不到显示「未知」）。网关不可用时只降级这两行，不影响命令本身。
- 逐条证据见 [阶段 V 验收](docs/acceptance-phaseV.md) 第五节（`tests/test_w5_ui_meta.py` 20 例）。

## Magpie 网关与代理

Magpie 默认监听 `127.0.0.1:3425`，OpenAI 兼容 Base URL 为 `http://127.0.0.1:3425/v1`，协议是本机 HTTP 明文，不要改成 HTTPS。模型列表通过 `{MAGPIE_BASE_URL}/models` 获取；选择优先级是当前会话模型、持久化默认模型（`.env` 的 `DEFAULT_MODEL` 或 `data/config.json` 的 `default_model`）、`AGENT_MODEL`。

本地地址应绕过系统代理。在 Bash 中可运行：

```sh
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost
```

PowerShell 可设置当前会话环境变量：

```powershell
$env:NO_PROXY = "127.0.0.1,localhost"
```

### 联网工具出站：固定直连（direct-only）

`fetch_url` 与 `download_url` 在 SSRF 校验后把连接固定到已校验 IP，传输层使用
`httpx.HTTPTransport(trust_env=False)`：**不读取** `HTTP_PROXY` / `HTTPS_PROXY` /
`ALL_PROXY` / `NO_PROXY`（含小写形式）。需要代理才能访问外网的企业网络可能无法
使用这两个工具；请为它们配置直连出口，或接受只能直连。诊断面板的 `outbound`
检查在检测到上述变量时返回 `warn`，只列出变量名与是否设置，不显示代理 URL、
用户名或密码。

模型网关与 `web_search` 的代理是另一套配置：本机网关请求绕过系统代理，公网
搜索仍由 httpx 的环境代理设置控制；上面的 `NO_PROXY` 说明只影响这些走 httpx
默认代理的客户端。

网关关闭或模型列表请求失败时，CLI 应显示可读提示，不输出未捕获异常堆栈。

### 在 Magpie 的 Agents 页选模型（插件）

仓库里的 `magpie-plugin/` 是一个 Magpie **agent 插件**（`kind: agent`）：装好后 Magpie 的 Agents 页会多一行「私人助理」，在那里选定模型，Magpie 把模型 id 写进 `%APPDATA%\personal-agent\config.json`（`{"default_model": "pdd/deepseek-v4.1-flash-1017"}`），CLI 下次启动照它跑。不改 Magpie 源码。

```powershell
magpie plugin add ./magpie-plugin   # 在仓库根目录；也可 magpie plugin add ./magpie-plugin/personal-agent.agent.js
magpie ls                           # Agents 列表应出现「私人助理」
magpie personal-agent <模型 id>      # 等价于在 Agents 页选模型
magpie personal-agent default       # 断开：Magpie 把写过的键还原
magpie plugin rm magpie-plugin      # 卸载插件
```

- 模型优先级：`.env` 的 `DEFAULT_MODEL`（人工设置）> `<DATA_DIR>/config.json` 的 `default_model`（开发态是仓库 `data/`）> `%APPDATA%\personal-agent\config.json` 的 `default_model`（插件写入）> `AGENT_MODEL`；`/model` 的会话覆盖不回写文件。
- 启动日志会写 `使用持久化默认模型（来自 …data/config.json）`，`/config` 的「默认模型」也会显示该值。
- 插件只声明“模型存在哪”，不写网关地址与调用方标识（那些来自 `.env`），所以不需要 `connect`。
- 插件不写死本机目录：`dir` 依次取环境变量 `PERSONAL_AGENT_DIR`、PATH 中 `personal-agent` 所在目录，两者都没有时回退 `~`（家目录占位）；换机器或换路径时设 `PERSONAL_AGENT_DIR` 即可，定位命令仍以 `bin` 为第一依据。
- `magpie ls` 里若该行显示 `CLI not found`，说明 `personal-agent` 不在 PATH：把虚拟环境 `Scripts` 目录加进 PATH，或改用打包好的 exe。
- 打包态（exe）的数据目录就是 `%APPDATA%\personal-agent\`，与插件写的 `config.json` 同一处，所以 Magpie 选定的模型对 exe 同样生效，不再需要改插件里的 `config`（详见 `magpie-plugin/README.md`）。

所有网关请求都带调用方标识：`Authorization: Bearer magpie-<MAGPIE_CALLER_ID>`（默认 `magpie-personal-agent`），并把 `User-Agent` 设为同一个值；Magpie 用量页据此把请求归到 `personal-agent`，而不是归到 SDK 的 `python-httpx` 名下。用量数据接口为 `GET /v1/magpie/usage`（汇总）与 `GET /v1/magpie/usage/requests`（逐条，`agent=` 过滤生效）。

## Windows exe 打包

阶段 H（PyInstaller onedir 打包）已合入，`scripts/build_exe.py` 可从仓库直接重建。

```powershell
python scripts/build_exe.py                # 构建（读取 pyproject.toml 的版本与依赖）
python scripts/build_exe.py --dry-run      # 只打印 PyInstaller 参数，不构建
.\dist\personal-agent\personal-agent.exe --version
.\dist\personal-agent\personal-agent.exe "你好"
```

本机实测（Windows，2026-11-30）：

- exe 本体 `dist\personal-agent\personal-agent.exe` **13.4 MB**（14,091,969 字节）。
- 分发目录 `dist\personal-agent\` **41.1 MB**（43,089,237 字节，共 116 个文件，含 `_internal\`）。
- 构建耗时约 **2.5 分钟**（含隐藏导入收集）。
- 首启在 `%APPDATA%\personal-agent\` 生成数据：`.env`（默认网关配置）、`agent.log`、`history.json`（用过工具后还会出现 `todos.json`、`preferences.json`）。

约定：

- 形态为 **onedir**（目录分发，启动快），保留控制台窗口（CLI 是终端应用，不打无控制台版本）；onefile 只作备选。
- 产物路径：`dist\personal-agent\personal-agent.exe`；中间目录 `build\`；两者已在 `.gitignore` 中，不入库。
- 数据外置：`.env`、记忆 JSON、日志、配置 JSON 不打进 exe；默认放 `%APPDATA%\personal-agent\`，首启自动生成默认 `.env`。
- 随包资源：构建时把仓库 `skills/`、`prompts/` 复制到 `dist\personal-agent\`（`copy_data_dirs()`，先删后拷，仓库里删掉的技能不会残留）；打包态项目根 = exe 所在目录，所以 exe 里 `/skills`、`/prompts`、`/skill:<名称>` 有内容。用户技能/模板目录仍是 `%APPDATA%\personal-agent\skills|prompts\`，与安装目录不重合时两边都会列出。
- 需要覆盖的隐藏导入：`openai`、`httpx`、`httpcore`、`h11`、`anyio`、`certifi`、`idna`、`sniffio`、`dotenv`、`langgraph`、`langchain_core`、`rich`（脚本已显式声明）。
- Magpie 网关本体不打包；exe 仍连 `127.0.0.1:3425`，网关未启动时只给可读提示。
- 杀软误报：PyInstaller 产物可能被 Microsoft Defender 等误报（常见为 generic/heuristic 报毒）；建议自行构建并保留构建来源，必要时只对构建输出目录 `dist\` 做本地排除，不要为此关整机防护或下载来源不明的 exe。
- exe 只能在 Windows 构建；macOS / Linux 需在各自平台打包。

`scripts/build_desktop.py` 在 PyInstaller **之前**执行
`pip install --no-deps -e cli` 刷新 editable 元数据；pip 失败会立即终止构建，
不会把旧版本/旧依赖的 `PKG-INFO` 打进 `_internal/`。`--skip-exe` 与
`--install-only` 复用/只归集已有产物，计划与执行都不会声称刷新元数据。
构建成功后脚本调用 `verify_frozen_archive()` 做文件级自检：入口 exe、包元数据
版本与 `Requires-Dist: uvicorn[standard]`、`_internal/websockets`、B11 的
`_internal/tools/cdp_pipe_proxy.mjs`、以及 `_internal/daemon/server.*`。
**该自检只检查归档内容，不是已安装端到端（E2E）验证**：不启动 daemon、不连
端口、不验证运行期导入；真正的安装后冒烟需单独执行。版本只有
`cli/pyproject.toml` 一个来源，`agent.__version__`、冻结 `PKG-INFO` 与
daemon `/api/health` 的 `version` 都应与它一致（测试
`cli/tests/test_build_metadata.py` 从该文件读取期望值，不写死候选版本号）。

### 桌面端工作区

打包态桌面端的文件 / shell 工具沙箱默认是系统「文档」目录下的
`Personal Agent`（首次启动自动创建），由桌面壳以 `AGENT_WORKSPACE` 传给
daemon；`PERSONAL_AGENT_WORKSPACE` 可覆盖。默认目录创建失败时壳写
`<DATA_DIR>\shell.log` 并改用 `<DATA_DIR>\workspace`，绝不把整个用户目录当
工作区。开发态 `electron .` 仍用仓库根，除非显式设置该变量。诊断面板
（`/api/diagnostics`）的 `workspace` 项会显示路径、来源与可写性。

### 桌面端自动更新

Electron 桌面端用 `electron-updater` + GitHub Releases。发布时 `desktop/app/package.json` 的 `version` 递增，并把同一版本的 `PersonalAgent-Setup-<ver>.exe`、`.blockmap` 和 `latest.yml` 上传到 Release；缺少 `latest.yml` 或文件名不一致，更新检查会失败。

- 应用启动后延迟自动检查（`autoUpdater.autoDownload = false`），托盘「检查更新」可手动检查。
- 发现新版本弹「下载 / 稍后」；下载完成弹「重启安装 / 稍后」；确认后调用 `quitAndInstall(true, true)` 静默安装并重启。
- 首次从旧版本升级若差分校验失败，会自动回退完整下载。
- 内部构建未签名，Windows SmartScreen 可能拦截；公开分发前应做代码签名（Azure Trusted Signing / OV 证书），否则用户需手动放行。

## 本地验证

```powershell
cd cli
python -m unittest discover -s tests -v
python -m compileall -q agent tools cli daemon tests main.py
cd ..
python scripts/dry_run.py
python cli/tests/e2e/daily_drill.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run   # 只看 exe 打包参数，不实际构建
python scripts/test_summary.py         # JSON 摘要 → stdout，一行摘要 → stderr
node --test magpie-plugin/personal-agent.test.mjs   # 插件自检 5 项
```

`scripts/test_summary.py` 是 `unittest discover` 的机器可读包装，默认跑
`cli/tests` 全量、**不过滤**，并在执行测试时切到 `cli/`（与 CI 的
`cd cli && python -m unittest discover -s tests` 对齐；`--cwd` 可覆盖），
输出字段 `{commit, python, cwd, command, discovered, testsRun, passed, skipped,
failures, errors, skip_ids, duration, exit}`（另含 `skippedClasses`、
`reconciled`、`skippedClassTests`、`profile`；`invokedCwd` 记录启动位置，
`cwd` 记录实际测试工作目录）。计数口径容易误读，
文档与 JSON 里都固定为：

- `testsRun` 包含普通跳过（装饰器/`skipTest`），但不包含 `setUpClass`
  `SkipTest` 的整类伪跳过（unittest 只记一条 `setUpClass (...)`，`testsRun`
  为 0）；因此 `discovered == testsRun + 整类展开测试数`。
- `skipped` 是 unittest 汇总行口径（普通跳过 + 整类伪跳过条目）；
  `skippedTestCases` 是普通跳过数，`skippedClassTests` 是整类跳过展开后的
  测试数；`passed == testsRun - skippedTestCases - failures - errors -
  expectedFailures - unexpectedSuccesses`。
- `skip_ids` 把整类跳过展开成具体测试 ID；`skippedClasses` 保留类 ID、原因与
  测试数。缺 Chrome 的 B11 不再显示为含义模糊的 `1 skip`。

`--profile baseline|local-browser` 只标记环境，默认 `auto` 按调用方环境探测：
Chrome 取 `BROWSER_TOOL_CHROME` / `CHROME_PATH`、`PROGRAMFILES` /
`PROGRAMFILES(X86)` / `LOCALAPPDATA` / `APPDATA` 与 `PATH`，不写死用户目录；Node 取
`PATH`。`--json PATH` 把 JSON 写入文件（`-` 等价于默认 stdout）。未找到
Chrome/Node 时 profile 为 `baseline`，`profile.b11` 列出该类全部跳过测试 ID
或明确的 class count；退出码与 unittest 一致（失败/错误为 1）。

CLI/provider 的离线单测会使用 mock；真实 Magpie 联调需要网关本机运行。`scripts/selfcheck_provider.py` 可离线自检本机地址判定、鉴权头优先级与隐藏工具不下发。回归基线：测试数不减少、0 失败，最近一次见 docs/AUTOFIX-PROGRESS.md；其余离线自检现状：`compileall` 退出码 0、`scripts/dry_run.py` 退出码 0、`cli/tests/e2e/daily_drill.py` 全部通过、`scripts/fault_injection.py` 退出码 0 并打 `FAULT_INJECTION_OK`、`scripts/selfcheck_provider.py` 退出码 0、`scripts/build_exe.py --dry-run` 退出码 0（只打印参数不构建）、`node --test magpie-plugin/personal-agent.test.mjs` 为 **5 项 pass / 0 fail**。逐条结果见 [阶段 I 验收](docs/acceptance-phaseI.md)、[阶段 II 验收](docs/acceptance-phaseII.md)、[阶段 III 验收](docs/acceptance-phaseIII.md)、[阶段 IV 验收](docs/acceptance-phaseIV.md)、[阶段 IV-L1 验收](docs/acceptance-phaseIV-L1.md)、[阶段 IV-L2 验收](docs/acceptance-phaseIV-L2.md)、[阶段 V 验收](docs/acceptance-phaseV.md)、[W1–W2 附加验收](docs/acceptance-extra.md)。

## 常见问题

- **本机网关连不上：** 确认 Magpie 正在监听 `127.0.0.1:3425`，`MAGPIE_BASE_URL` 包含 `/v1`，并检查 `NO_PROXY` 是否包含 `127.0.0.1,localhost`。
- **模型列表为空或请求失败：** 检查 `/models` 响应；兼容数据字段包括 `id`、`name`、`model`。请求失败会提示网关不可用，模型名可按 `DEFAULT_MODEL`/`AGENT_MODEL` 回退。
- **Windows 控制台中文乱码：** 设置 `PYTHONUTF8=1`，或在命令提示符运行 `chcp 65001` 后重启 CLI。
- **必须填 OpenAI Key 吗：** 不需要。Magpie 网关模式下只需要 `MAGPIE_BASE_URL` 和一个模型 id（`DEFAULT_MODEL`，或用 `/model` 现场切换）；`MAGPIE_API_KEY` 填占位值即可，网关不校验。`OPENAI_API_KEY` 只是旧 OpenAI 兼容配置的遗留项，留空也能正常启动。
- **不希望泄露密钥：** 真实密钥只放在本机 `.env` 或安全环境变量中，不提交 `.env`；Magpie 占位 Key 不需要换成个人密钥。
- **本机服务要求 HTTP：** 不要为 Magpie 强制设置 HTTPS；协议按配置地址原样使用。
- **查看原始工具结果：** `cli/render.py` 已合入，默认只显示工具调用与业务摘要；需要看原始 JSON 时设 `PERSONAL_AGENT_DEBUG=1`（兼容 `AGENT_DEBUG`、`DEBUG`）再启动。
- **联网搜索报未配置 Key：** 设 `SEARCH_API_KEY`（或按提供商设 `TAVILY_API_KEY` / `BRAVE_API_KEY`），`SEARCH_PROVIDER` 可选 `tavily`（默认）或 `brave`；`fetch_url` 抓网页不需要 Key。
- **`run_shell` 提示权限模式：** 默认 `ask` 只放行只读白名单命令；要执行其它命令把 `PERMISSION_MODE` 设为 `auto`，`readonly` 一律拒绝。命令不经 shell 解释器，所以管道、重定向、`&&` 都不会生效。
- **PDF 抓取失败：** `fetch_url` 的 PDF 文本提取靠可选依赖 `pypdf`，装一下再试：`python -m pip install pypdf`。
- **补全没出现：** 确认是真正的交互终端（非管道/重定向），且 `PERSONAL_AGENT_INPUT` 不是 `plain`；非 TTY 下 CLI 主动降级为裸输入。
- **写文件 / 执行命令一直被拒：** 先看 `PERMISSION_MODE`：`readonly` 全拒；`ask`（默认）需要模型先征得同意再带 `confirm=true` 重试（终端里没有 y/n 弹窗）；显式只读需求可用 `/plan` 临时进入计划模式。
- **任务完成没看到系统通知：** Windows 的专注助手 / 通知开关会抑制 toast，macOS 需要“允许通知”；关闭状态一律回退终端 bell。检查 `NOTIFY_DESKTOP` 是否为 `0`。
- **切了会话怎么待办还是同一份：** 多会话只隔离历史、界面消息与会话模型；待办 / 事实记忆 / 偏好是全局共享的一份。
- **浏览器 MCP 一直离线：** 需要本机自行准备 Node/npx（`npx --version` 能跑），仓库不代装；配置示例见 [浏览器自动化 MCP 入口](docs/mcp-browser-example.md)。
- **Footer 里的 `$` 和 Magpie 账单对不上：** Footer 是**本地估算**（网关返回的模型单价 × 本轮 token，再按会话累加），不含缓存折扣、阶梯价、汇率与网关账单口径；核对金额请看 `/usage` 或 Magpie 用量页。网关没给单价或本轮没有 usage 时 Footer 不显示 `$`。
- **上下文百分比从哪来的 / 为什么有时没有：** 上限优先取网关 `/models` 的 `context_window`（实测 pdd 模型 1M），其次 `CONTEXT_WINDOW` 配置；两处都没有时视为未知，只显示 `≡ 已用 token`，不显示百分比与 `/limit`。

## 验收记录

- [CLI v2 阶段 A 验收](docs/acceptance-phaseA.md)
- [CLI v2 阶段 B 验收](docs/acceptance-phaseB.md)
- [基础工具阶段验收](docs/acceptance-phase3.md)
- [稳定性阶段验收](docs/acceptance-phase4.md)
- [CLI v2 阶段 C 人设验收](docs/acceptance-phaseC.md)
- [CLI v2 阶段 D 工具验收](docs/acceptance-phaseD.md)
- [CLI v2 阶段 E 稳定性验收](docs/acceptance-phaseE.md)
- [CLI v3 阶段 F CLI 外观验收](docs/acceptance-phaseF.md)
- [CLI v3 阶段 G Magpie 用量验收](docs/acceptance-phaseG.md)
- [CLI v3 阶段 H Windows exe 验收](docs/acceptance-phaseH.md)
- [v4 阶段 I 基础能力验收（补全/文件/shell/联网/记忆/快照）](docs/acceptance-phaseI.md)
- [v4 阶段 II MCP / Skills / Prompts 验收](docs/acceptance-phaseII.md)
- [v4 阶段 IV UI 第一批验收](docs/acceptance-phaseIV.md)
- [v4 阶段 IV-L1 UI v3 行式渲染验收（已回填）](docs/acceptance-phaseIV-L1.md)
- [v4 阶段 IV-L2 全屏 TUI 验收](docs/acceptance-phaseIV-L2.md)
- [v4 阶段 III Plan 模式 / 权限分级 / 子代理验收](docs/acceptance-phaseIII.md)
- [v4 阶段 V 后台任务 / 多会话 / 通知 / 浏览器 MCP / 模型元数据验收](docs/acceptance-phaseV.md)
- [W1–W2 附加验收（权限闸门 / MCP prompts / Skills 自动加载 / L3）](docs/acceptance-extra.md)

## 许可证

本项目采用 MIT 许可证，详见 [LICENSE](LICENSE)。
