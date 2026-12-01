# 私人助理 Agent CLI

私人助理 Agent

本机命令行私人助理：通过 LangGraph 编排对话和工具，通过 OpenAI 兼容接口连接 Magpie 网关；记忆保存在本地 JSON 文件。交互模式有标题行、Hero 首屏、命令卡片与三列底部状态栏；用量按调用方标识归到 Magpie 用量页的 `personal-agent` 名下。

阶段 I（2026-12）已补齐：斜杠命令补全（prompt_toolkit）、文件写/编辑/目录浏览、受控 shell、联网搜索与 URL 抓取、事实记忆 `/memory`、会话快照 `/chat` 与 `/resume`。逐条实测见 [阶段 I 验收](docs/acceptance-phaseI.md)。

阶段 II 补上 MCP 客户端（`mcp.json` + `mcp__<server>__<tool>`）与技能/提示词模板（`/skills`、`/skill:<名称>`、`/prompts`、`/<模板名>`）；阶段 IV 第一批把首屏换成标题行 + Hero + 三列状态栏，并新增主题令牌层。见 [阶段 II 验收](docs/acceptance-phaseII.md)、[阶段 IV 验收](docs/acceptance-phaseIV.md)。

## 安装

需要 Python 3.11 或更高版本。建议创建并激活虚拟环境：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

开发模式安装后即可在终端运行 `personal-agent`。修改代码后重新执行 `python -m pip install -e .`。如果还要安装/验证项目列出的依赖，也可执行 `python -m pip install -r requirements.txt`；依赖清单与 `pyproject.toml` 一致。

依赖里包含 `rich>=13,<14`（CLI v3 新增），用于启动页、命令面板与状态栏的富文本展示；未安装 Rich、非 TTY（管道/重定向）或 `NO_COLOR=1` 时自动降级为纯文本，不影响功能。

依赖里还包含 `prompt-toolkit>=3.0,<4`（阶段 I-A 新增），用于斜杠命令补全下拉与输入历史；未安装或初始化失败时自动降级为裸 `input()`，功能不受影响。PDF 抓取用**可选**依赖 `pypdf`（故意不写进 `requirements.txt`）：需要时执行 `python -m pip install pypdf`；未安装时 `fetch_url` 返回「未安装 pypdf，无法提取 PDF 文本」的可读提示，不抛栈。

macOS/Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

## 配置

CLI 同时保留原 OpenAI 兼容配置与 Magpie 配置；网关模式优先使用 `MAGPIE_*`。编辑本机 `.env`，不要提交包含个人密钥的数据。

| 环境变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `MAGPIE_BASE_URL` | 否 | `http://127.0.0.1:3425/v1` | Magpie 本机网关；使用网关提供的 HTTP 明文地址 |
| `MAGPIE_API_KEY` | 否 | `magpie-local-placeholder` | 本机网关占位 Key；不代表可提交真实密钥 |
| `MAGPIE_CALLER_ID` | 否 | `personal-agent` | 调用方标识；随请求以 `Authorization: Bearer magpie-<id>` 发出，Magpie 用量页按它归类 |
| `DEFAULT_MODEL` | 否 | 空 | CLI/provider 默认模型；为空时回退到 `AGENT_MODEL` |
| `AGENT_MODEL` | 否 | `gpt-4o-mini` | 兼容保留的默认模型名 |
| `AGENT_TEMPERATURE` | 否 | `0.7` | 模型温度 |
| `AGENT_MAX_TOKENS` | 否 | `1024` | 单次回复最大 token 数 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | 旧版 OpenAI 兼容网关地址 |
| `OPENAI_API_KEY` | 否 | 空 | 旧版 OpenAI 兼容密钥 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `3` | 单轮最大工具调用次数 |
| `REQUEST_TIMEOUT` | 否 | `30` 秒 | 模型/网关请求超时 |
| `DATA_DIR` | 否 | 项目根目录 `data/` | 本地记忆及日志目录 |
| `LOG_LEVEL` | 否 | `INFO` | `DEBUG`、`INFO`、`WARNING` 或 `ERROR` 日志级别 |
| `HISTORY_MAX_ENTRIES` | 否 | `500` | 历史 JSON 保留的最大条数，超出裁剪最旧记录；`<= 0` 表示不限制 |
| `PERSONAL_AGENT_DEBUG` | 否 | `0` | 设为 `1` 时在控制台额外显示工具原始 JSON（INFO 日志始终只写日志文件）；兼容 `AGENT_DEBUG`、`DEBUG` |
| `PERMISSION_MODE` | 否 | `ask` | 权限模式：`readonly`（shell 一律拒绝）、`ask`（只放行只读白名单命令）、`auto`（放行任意命令）；非法值回退 `ask`。当前只作用于 `run_shell` |
| `SHELL_TIMEOUT` | 否 | `30` 秒 | `run_shell` 默认超时；允许 1–600 秒（上限按 600 收敛），非数字回退默认 |
| `SHELL_MAX_OUTPUT_CHARS` | 否 | `8000` | `run_shell` 单次输出字符上限，超出截断并标 `truncated`；非正数回退默认 |
| `SEARCH_PROVIDER` | 否 | `tavily` | `web_search` 的搜索提供商，支持 `tavily`、`brave` |
| `SEARCH_API_KEY` | 否 | 空 | 搜索服务密钥；留空时按提供商回退 `TAVILY_API_KEY` / `BRAVE_API_KEY` |
| `TAVILY_API_KEY` | 否 | 空 | Tavily 专用密钥（`SEARCH_API_KEY` 留空时使用） |
| `BRAVE_API_KEY` | 否 | 空 | Brave 专用密钥（`SEARCH_API_KEY` 留空时使用） |
| `PERSONAL_AGENT_INPUT` | 否 | 空 | 交互输入模式：`plain`（或 `0/off/false/no/input/basic`）强制裸 `input()`；`prompt`（或 `1/on/true/yes`）强制 prompt_toolkit；留空按 TTY 自动判断 |
| `NO_COLOR` | 否 | 空 | 非空时关闭全部 ANSI 颜色 |
| `COLOR` | 否 | 空 | 显式开关颜色；`NO_COLOR` 优先 |
| `MCP_ENABLED` | 否 | 空 | MCP 客户端开关：`0/false/off/no` 关闭；`1/true/on/yes` 开启；留空时仅当 `<DATA_DIR>/mcp.json` 存在才启用 |
| `MCP_CONNECT_TIMEOUT` | 否 | `20` 秒 | 单个 MCP server 的连接超时；允许 1–300 秒，越界回退默认 |
| `MCP_CALL_TIMEOUT` | 否 | `60` 秒 | 单次 MCP 工具调用超时；允许 1–600 秒，越界回退默认 |
| `PERSONAL_AGENT_UI` | 否 | 空 | 布局/着色强制开关：`rich`（非 TTY 也画边框并着色，用于截图自检）、`plain`（强制纯文本）；留空按 TTY 自动判断 |

以上共 30 个变量，与 `agent/config.py`（含 `get_settings`、`get_permission_mode`、`get_shell_timeout`、`get_shell_max_output_chars`、`mcp_enabled`、`get_mcp_connect_timeout`、`get_mcp_call_timeout`）、`agent/logging_setup.py`、`agent/memory/history.py`、`tools/shell_tool.py`、`tools/web_tools.py`、`cli/render.py`、`cli/app.py` 实际读取的环境变量一致；Magpie 四项用于网关配置。`AGENT_MODEL` 的代码默认值是 `gpt-4o-mini`，而打包态首启生成的 `.env` 模板把兜底模型写成 Magpie 常驻的 `group/never-stuck`（见「Windows exe 打包」），`.env.example` 已与打包态口径对齐。

`MAGPIE_CALLER_ID` 已接线：`/models`、对话请求与用量查询都带 `Authorization: Bearer magpie-<caller_id>`，同时把 `User-Agent` 设为同一标识供网关回退归类；改成别的值时用量会记到新的 Agent 名下。

## 使用

```powershell
personal-agent
personal-agent "把这段内容总结成要点"
```

无参数时进入交互模式；提供一段文本时以一次性模式处理、打印回复并退出。一次性处理成功退出码为 `0`，处理失败为 `1`。输入普通文本交给 Agent；输入斜杠命令执行 CLI 功能。

### 启动页、命令面板与状态栏

阶段 IV 第一批起，交互首屏改为「标题行 → Hero 面板 → 分区/提示 → 每轮三列状态栏」，见下一节《界面布局》；本节记录的是 v3 的启动页与单行状态栏，对应 `cli/render.py` 的 `render_splash` / `render_status_bar`，REPL 已不再调用，仅保留给既有回归用例与外部调用。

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

### 界面布局（阶段 IV 第一批）

交互模式首屏顺序固定：标题行 → Hero 面板 → 元信息分区/警告树（数据源未接时整区隐藏）→ 提示横幅；之后每轮输入前打印三列状态栏，回复下方跟一行性能条。一次性模式不打印首屏与状态栏。

首屏实测（2026-12-01，`NO_COLOR=1`、`PERSONAL_AGENT_UI=rich`，标题行 `width=120`、Hero `width=100`）：

```text
私人助理 v0.1.0 ──────────────────────────────────────────────────────────────────────────────────────── ● online │ 确认
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│                        ▄▄▄▄▄▄▄▄                         ┌─────────────────────────────────────┐ │
│                        █ ▄▄▄▄ █                         │ Welcome                             │ │
│                        █ ████ █                         │ Ask 私人助理 anything …             │ │
│                        █▄▄▄▄▄▄█                         │ ─────────────────────────────────── │ │
│                                                         │ Commands                            │ │
│        随和陪伴型私人助理 · 工作干脆，闲聊放松          │ /help 显示帮助                      │ │
│            ⌁ maas/deepseek-v4.1-flash-1017              │ /usage 查看用量                     │ │
│                      D:/私人agent                       └─────────────────────────────────────┘ │
│                会话状态 待办 0 · 轮次 0                                                         │
└─────────────────────────────────────────────────────────────────────────────────────────────────┘
```

一轮对话后的状态栏与性能条（`COLUMNS=100`，真实取值）：

```text
🤖 私人助理  tanghuo1/pi-tests  待办 2  待命  ≡ 1.2k                                      ⬆900  ⬇286
C:\Users\aaa\orca\workspaces\私人agent\pi-tests
⌁ maas · deepseek-v4.1-flash-1017
运行模式 交互 · 权限 确认 · 源码
(✓ 3.4s | ⬆ 1.2k | ⬇ 268)
```

- 标题行（`render_title_row`）：左品牌 + 版本，右 `● online` / `○ offline` + 权限模式，中间用分隔线填满；宽度 `<70` 时只显示品牌名。
- Hero（`render_hero`）：左区方块 Logo（自有标记，不复制别家图形）、标语、模型行、目录、会话状态；右区 Welcome 卡片（Welcome / Ask / Commands），命令取自 `COMMAND_HELP`，与 `/help` 同源。
- 三档降级：`>=100`（`WIDE_WIDTH`）双列 + 命令表两列；`70–99`（`STACK_WIDTH`）上下堆叠 + 命令一行逗号分隔；`<70` 纯文本行序列，不画边框。非 TTY（管道/重定向）时任何宽度都不画边框。
- 三列状态栏（`render_footer_bar`）：左列面包屑 → git 分支 → 待办数 → 状态/耗时；中列 `≡ ████░░░░░░ 40.0% · 400/1k`（上下文上限未知时只显 `≡ 已用`，如上面实测的 `≡ 1.2k`）；右列 `⬆入` / `⬇出` / `$费用`（费用只在网关返回时显示）。下方依次是 cwd 行、`⌁ <提供商> · <模型>` 行、环境行（运行模式/权限/源码）。`<70` 列时收成一行 + cwd 行：进度块退化为 `≡ 已用/上限`、费用省略、模型行与环境行隐藏。
- 性能条（`render_perf_strip`）：`(↻ TPS … | ⚡ TTFT … | ✓ 3.4s | ⬆ 1.2k | ⬇ 268)`，字段缺失即省略，全空时不打印。当前只喂了耗时与输入/输出，`tps` / `ttft` 尚未接线。
- 分区（`render_sections`）与同名冲突警告树（`render_warning_tree`）的渲染层已就绪，但 `_meta_sections()` / `_skill_warnings()` 第一批仍返回空列表，所以真实 REPL 里 `[Skills]` 等分区整区隐藏（技能/模板列表仍可用 `/skills`、`/prompts` 查）。
- 颜色全部来自 `cli/theme.py` 的 10 个令牌（`bg`/`surface`/`border`/`text`/`muted`/`accent`/`success`/`warning`/`error`/`link`，深色基准），`cli/render.py` 不再写死色值，未知令牌直接 `KeyError`。
- `NO_COLOR=1` 时标题行、Hero、状态栏都不含 ANSI（ESC 计数 0）；非 TTY 自动走纯文本且不着色。`PERSONAL_AGENT_UI=rich` 在非 TTY 下强制画边框并着色（截图/粘贴自检），`=plain` 强制纯文本；配合 `COLUMNS` 可模拟不同宽度。
- 打包态（exe）把仓库 `skills/`、`prompts/` 复制到 `dist\personal-agent\`，打包态项目根 = exe 所在目录，所以 exe 里 `/skills`、`/prompts`、`/skill:<名称>` 直接有内容（见「Windows exe 打包」）。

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
| `/skill:<名称>` | 把该技能正文追加到本轮系统提示（一次性，下一行输入后清空） |
| `/prompts` | 列出提示词模板（`prompts/*.md` → `/<模板名>`） |
| `/<模板名> <参数>` | 执行提示词模板：`$ARGUMENTS` 替换为参数；无占位符时参数追加到末尾 |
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

CLI 注册了十二个工具：`summarize_items`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file`，加上阶段 I 新增的 `write_file`、`edit_file`、`list_dir`、`run_shell`、`web_search`、`fetch_url`；另有示例工具 `echo_params`。`echo_params` 标为 `hidden`，所以实际下发给模型的只有前 11 个（实测 `get_tool_schemas()` 为 11 条，注册表 12 条）。待办写入统一走 `add_todo`；工具通过 `tools/registry.py` schema 供模型选择，并统一返回 `{ok, data, message}`。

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
| `echo_params` | 注册表插拔示例，仅用于测试/演示（`hidden`，不下发给模型） | JSON object | 回显的 data |

工具参数由 registry schema 在 handler 前校验，非法参数不会进入 handler。新增工具须新增 handler 并登记 `ToolSpec`，不需要改 graph 节点。`save_note` 与待办写入重叠，已移除，由 `add_todo` 统一处理。

边界与权限（阶段 I）：

- 文件工具（`read_text_file`/`write_file`/`edit_file`/`list_dir`）一律限定在项目根内，拒绝 `../` 越界与根外绝对路径。
- `run_shell` 受 `PERMISSION_MODE` 约束：`readonly` 拒绝全部命令；`ask`（默认）只放行 `dir/ls/cat/type/head/tail/where/which/echo`、`git status|log|diff`、`python --version`，且拒绝重定向、管道、命令串联、反引号与 `$` 等元字符；`auto` 放行任意命令。命令解析成 argv 直接启动进程，因此管道与重定向天然不生效。
- 权限模式目前只拦 `run_shell`；`write_file`/`edit_file` 仍只受项目根限制（完整三档文件权限属阶段 III）。
- `web_search` 未配置密钥时返回可读失败（「未配置搜索 API Key：请设置环境变量 `SEARCH_API_KEY`（当前提供商 tavily），或 `TAVILY_API_KEY`」）；对外 HTTP 失败、非 2xx、二进制内容、非法 scheme 都转成可读提示，不抛栈。

实测样例（2026-12-01，工作目录与 `DATA_DIR` 均指向临时目录）：

```text
write_file notes/a.txt              → {"ok": true, "path": "notes/a.txt", "bytes": 20, "created": true}
edit_file notes/a.txt "第二行"→"第二行（已改）" → {"ok": true, "replacements": 1, "bytes": 32}
list_dir notes depth=2              → 1 个条目：a.txt 32 字节 2 行
run_shell "git log --oneline -1"    → exit_code 0，stdout 一行，duration_ms 108
fetch_url https://example.com       → 已抓取 example.com：Example Domain，正文 156 字符
```

`echo_params` 是插拔验证用的示例工具，已在注册表里标为 `hidden=True`：仍可登记与直接调用（测试用），但**不再随 `get_tool_schemas()` 下发给模型**，模型实际可用的是上面 11 个工具。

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
- 生命周期：首轮对话前注册一次（`ensure_mcp_registered()`，进程内幂等），退出时 `shutdown_mcp()` 关闭会话与 stdio 子进程。注册后模型可见工具 = 内置 11 个 + MCP 工具；实测接入官方 filesystem server（16 个工具）后为 27 个，工具名形如 `mcp__filesystem__read_text_file`。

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

## 本地验证

```powershell
python -m unittest discover -s tests -v       # 338 项
python -m unittest tests.test_mcp_bridge tests.test_skills_prompts tests.test_ui_v4 -v   # 阶段 II/IV 用例（77 项）
python -m compileall -q agent tools cli scripts tests main.py
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run   # 只看 exe 打包参数，不实际构建
node --test magpie-plugin/personal-agent.test.mjs   # 插件自检 3 项
```

CLI/provider 的离线单测会使用 mock；真实 Magpie 联调需要网关本机运行。`scripts/selfcheck_provider.py` 可离线自检本机地址判定、鉴权头优先级与隐藏工具不下发。最近一次全量回归（2026-12-01，Windows / Python 3.12.10）为 **338 项通过、0 失败**（含阶段 II/IV 新增的 MCP / Skills / UI 用例），`node --test` 为 3 项 pass；逐条结果见 [阶段 I 验收](docs/acceptance-phaseI.md)、[阶段 II 验收](docs/acceptance-phaseII.md)、[阶段 IV 验收](docs/acceptance-phaseIV.md)。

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
