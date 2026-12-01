# 私人助理 Agent CLI

私人助理 Agent

本机命令行私人助理：通过 LangGraph 编排对话和工具，通过 OpenAI 兼容接口连接 Magpie 网关；记忆保存在本地 JSON 文件。交互模式有启动 branding 页、命令面板与底部状态栏；用量按调用方标识归到 Magpie 用量页的 `personal-agent` 名下。

## 安装

需要 Python 3.11 或更高版本。建议创建并激活虚拟环境：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

开发模式安装后即可在终端运行 `personal-agent`。修改代码后重新执行 `python -m pip install -e .`。如果还要安装/验证项目列出的依赖，也可执行 `python -m pip install -r requirements.txt`；依赖清单与 `pyproject.toml` 一致。

依赖里包含：`rich>=13,<14`（外观）、`prompt-toolkit>=3.0,<4`（斜杠命令补全与交互输入）、`mcp>=1.0,<2`（MCP 客户端）。未安装 Rich、非 TTY（管道/重定向）或 `NO_COLOR=1` 时自动降级为纯文本；prompt_toolkit 不可用时退回裸 `input()`；两者都不影响功能。`pypdf` 仍是**可选**依赖：未安装时 `fetch_url` 遇到 PDF 会返回“未安装 pypdf”的可读提示（`pip install pypdf` 后生效），不写进依赖清单。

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
| `PERSONAL_AGENT_DEBUG` | 否 | `0` | 设为 `1` 时在控制台额外显示工具原始 JSON（INFO 日志始终只写日志文件） |
| `NO_COLOR` | 否 | 空 | 非空时关闭全部 ANSI 颜色 |
| `COLOR` | 否 | 空 | 显式开关颜色；`NO_COLOR` 优先 |
| `PERSONAL_AGENT_UI` | 否 | 自动 | `rich` 强制绘制边框/着色（非 TTY 也能看线框），`plain` 强制纯文本；默认按 TTY 自动选 |
| `PERSONAL_AGENT_INPUT` | 否 | 自动 | `prompt` 强制用 prompt_toolkit（含补全），`plain` 强制裸 `input()` |
| `PERSONAL_AGENT_TOOLBAR` | 否 | 开启 | 设为 `0` 关闭 prompt_toolkit 底部工具栏（省一行） |
| `PERMISSION_MODE` | 否 | `ask` | `readonly` 拒绝写文件与 shell；`ask` 仅放行只读白名单命令；`auto` 放开 shell（写文件仍限项目根） |
| `SHELL_TIMEOUT` | 否 | `30` 秒 | `run_shell` 单次命令超时（1–600 秒） |
| `SHELL_MAX_OUTPUT_CHARS` | 否 | `8000` | `run_shell` 输出截断上限 |
| `SEARCH_PROVIDER` | 否 | `tavily` | 联网搜索提供商：`tavily` / `brave` |
| `SEARCH_API_KEY` | 否 | 空 | 搜索服务密钥；留空时按提供商回退 `TAVILY_API_KEY` / `BRAVE_API_KEY` |
| `MCP_ENABLED` | 否 | 自动 | `0`/`false`/`off` 关闭 MCP；`1`/`true`/`on` 开启；未设置时“`<DATA_DIR>/mcp.json` 存在即启用” |
| `MCP_CONNECT_TIMEOUT` | 否 | `20` 秒 | 单个 MCP server 连接超时（1–300 秒） |
| `MCP_CALL_TIMEOUT` | 否 | `60` 秒 | 单次 MCP 工具调用超时（1–600 秒） |

以上共 29 个变量，与 `agent/config.py`、`agent/memory/history.py`、`cli/render.py`、`cli/app.py`、`tools/` 实际读取的环境变量一致；Magpie 四项用于网关配置，`MCP_*` 见下方 MCP 一节。

`MAGPIE_CALLER_ID` 已接线：`/models`、对话请求与用量查询都带 `Authorization: Bearer magpie-<caller_id>`，同时把 `User-Agent` 设为同一标识供网关回退归类；改成别的值时用量会记到新的 Agent 名下。

## 使用

```powershell
personal-agent
personal-agent "把这段内容总结成要点"
```

无参数时进入交互模式；提供一段文本时以一次性模式处理、打印回复并退出。一次性处理成功退出码为 `0`，处理失败为 `1`。输入普通文本交给 Agent；输入斜杠命令执行 CLI 功能。

### 启动画面与状态栏

交互模式启动时先打标题行、Hero 面板与分区，之后每轮：回复 + 性能条 + 三列底部状态栏（细节见下方「界面（UI 第一批）」）。一次性模式不打印这些，只输出回复。管道/非 TTY 下的纯文本实测（`NO_COLOR=1`，截断示例）：

```text
🤖 私人助理
C:\path\to\project
⌁ maas-qianwenaiapi · deepseek-v4.1-flash-1017
运行模式 交互 · 权限 确认 · 源码
你：
```

- 有 Rich、是 TTY 且未关颜色时，Hero 走双列 + 边框；管道/重定向、未装 Rich 或 `NO_COLOR=1` 时降级为上面的纯文本行。
- 终端宽度 `>= 100` 双列、`70–99` 堆叠、`< 70` 纯文本行序列（见 `docs/acceptance-phaseIV.md` 的三种宽度实测）。
- 底部三列状态栏：左面包屑/分支/待办/状态，中上下文进度条与 `已用/上限`，右出/入 token 与费用；下面依次是 cwd 行、模型行、环境行（窄屏隐藏后两行）。
- INFO 级日志只写 `data/agent.log`，控制台只出现界面、工具摘要、回复与可读错误；看详情用 `PERSONAL_AGENT_DEBUG=1`。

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
| `/memory` | 查看偏好和记忆计数 |
| `/memory add <内容>` | 新增一条事实记忆（长期记忆，启动时注入系统提示） |
| `/memory list` | 列出事实记忆 |
| `/memory forget <id>` | 删除指定事实记忆 |
| `/chat save <标签>` | 保存当前会话快照（历史 + 待办 + 模型） |
| `/chat list` | 列出会话快照 |
| `/resume <标签>` | 恢复会话快照，写回历史、待办与模型 |
| `/skills` | 列出可用技能（`skills/<名称>/SKILL.md`，项目目录优先） |
| `/skill:<名称>` | 载入该技能完整指令到本轮系统提示（一次性） |
| `/prompts` | 列出提示词模板（`prompts/*.md`） |
| `/<模板名> <参数>` | 执行提示词模板：正文里的 `$ARGUMENTS` 替换为参数 |
| `/clear` | 清空当前会话上下文，不删除持久化历史 |
| `/exit`、`exit`、`quit`、`退出` | 退出交互模式 |

命令名忽略大小写；命令参数会 trim 首尾空白。未知命令显示提示并引导输入 `/help`；输入 `/` 时弹出命令补全（prompt_toolkit 可用时，`↑↓` 选择、`Tab`/`Enter` 确认）。技能与模板命令也进补全列表，与 `/skills`、`/prompts` 同源。

### Skills 与提示词模板

- **技能**：放在 `skills/<名称>/SKILL.md`（项目目录优先，其次 `%APPDATA%\personal-agent\skills/`）。`---` 之间的 frontmatter 只解析 `name` 与 `description`（不引入 pyyaml），正文在 `/skill:<名称>` 后注入本轮系统提示，**一次性**，下一行输入前清空。同名技能两处都有时保留项目版本并给出一条 WARNING（`/skills` 输出里也会列在「警告」下）。
- **提示词模板**：`prompts/<文件名>.md` 自动成为 `/文件名` 命令；正文里的 `$ARGUMENTS` 替换为用户参数（多处全部替换），没有占位符时把参数追加到末尾。
- 两个目录都可缺省；缺省即表示没有技能/模板，不影响启动。
- 仓库自带最小示例：`skills/example/SKILL.md`、`prompts/writing.md`。实测：`/skills` → `可用技能（1 个）：example [项目] …`；`/prompts` → `提示词模板（1 个）：/writing [项目] …`；`/writing 我觉得这个方案可能不太行吧` 会按模板改写并在末尾给出改动说明。

### MCP 扩展

把标准 MCP server 的工具接进现有注册表，内核无需改动：

1. 在数据目录写 `<DATA_DIR>/mcp.json`（开发态是仓库 `data/`，打包态是 `%APPDATA%\personal-agent\`）：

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
      "headers": {}
    }
  ]
}
```

- `command`/`args`/`env` 为 **stdio** 型（本地子进程）；`url`（可选 `headers`）为 **Streamable HTTP** 型。
- 工具统一命名 `mcp__<server>__<tool>`（如 `mcp__filesystem__read_text_file`），描述与参数 schema 来自 server 的 `list_tools()`，与内置工具走同一条分发链路，也走同一套参数校验。
- 开关：`MCP_ENABLED=0` 关闭；`MCP_ENABLED=1` 强制开启；未设置时「`mcp.json` 存在即启用」。`mcp.json` 不存在 = 不启用，默认行为完全不变。
- 超时：`MCP_CONNECT_TIMEOUT`（默认 20 秒）、`MCP_CALL_TIMEOUT`（默认 60 秒）。
- **离线降级**：单个 server 连不上/命令不存在/超时只记 WARNING 并标为离线，不影响其它 server，也不影响主会话；可读提示形如 `MCP server 离线：broken（FileNotFoundError: …）`。stdio 子进程在进程退出时统一关闭。
- 仓库不内置任何 MCP server 与密钥；上面的 `filesystem` 只是写法示例。实测（本机 npx 缓存的 filesystem server）：一个 server 拉出 16 个工具，注册后模型可用工具从 11 个变成 27 个。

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

CLI 注册了 **12 个工具**：其中 **11 个下发给模型**（`echo_params` 标为 `hidden`，只用于注册表插拔测试）。待办写入统一走 `add_todo`；工具通过 `tools/registry.py` 的 schema 供模型选择，统一返回 `{ok, data, message}`；MCP server 的工具会在运行期追加注册（命名 `mcp__<server>__<tool>`）。

| 工具 | 用途 | 参数 |
| --- | --- | --- |
| `summarize_items` | 汇总文本、提取 URL 和后续动作 | `items: list[str]` |
| `add_todo` | 唯一待办写入入口 | `text: str` |
| `list_todos` | 列出或按状态筛选待办 | `status?: pending/done` |
| `complete_todo` | 将指定待办标为完成 | `id: str` |
| `read_text_file` | 按固定项目根读取文本，拒绝越界 | `path: str` |
| `write_file` | 在项目根内新建/覆盖文本文件 | `path: str`、`content: str`、`overwrite: bool` |
| `edit_file` | 精确字符串替换（`old` 必须唯一命中） | `path: str`、`old: str`、`new: str` |
| `list_dir` | 目录树 + 类型/字节数/行数 | `path: str`、`depth?: int` |
| `run_shell` | 受控执行一条命令（受 `PERMISSION_MODE` 限制） | `command: str`、`timeout?: number` |
| `web_search` | 联网搜索，返回标题/链接/摘要/时间 | `query: str`、`time_range?: str` |
| `fetch_url` | 抓取 URL 正文（去导航与广告；PDF 需可选 `pypdf`） | `url: str`、`max_chars?: int` |
| `echo_params` | 注册表插拔示例（`hidden`，不下发给模型） | JSON object |

工具参数由 registry schema 在 handler 前校验，非法参数不会进入 handler。新增工具须新增 handler 并登记 `ToolSpec`，不需要改 graph 节点。`save_note` 与待办写入重叠，已移除，由 `add_todo` 统一处理。文件类工具一律限定在项目根内；`run_shell` 在 `ask` 模式下只放行白名单只读命令（`dir`/`ls`/`cat`/`git status` 等）。

`echo_params` 是插拔验证用的示例工具，已在注册表里标为 `hidden=True`：仍可登记与直接调用（测试用），但**不再随 `get_tool_schemas()` 下发给模型**。

## 界面（UI 第一批）

交互模式的一轮屏幕从上到下：

1. **标题行**：`私人助理 v0.1.0` + 分隔线 + 网关在线状态（`● online` / `○ offline`）+ 权限模式；窄屏（`< 70` 列）只显示名称。
2. **Hero 面板**：左侧方块 Logo、标语、模型行、目录行、会话状态；右侧 Welcome 卡片（Welcome / Ask / Commands，命令与 `COMMAND_HELP` 同源）。宽屏（`>= 100` 列）双列，中屏（`70–99`）上下堆叠，窄屏（`< 70`）纯文本行序列。
3. **分区**：`[Skills]` / `[Prompts]` / `[Extensions]` 加一行摘要，空列表整区隐藏；同名技能冲突会打印警告树。
4. 用户行、助手回复、工具摘要。
5. **性能条**：`(↻ TPS … | ⚡ TTFT …s | ✓ 耗时 …s | ⬆ 输入 | ⬇ 输出)`，缺数据的字段省略，全空时整行不打印。当前只接入了耗时与输入/输出 token，TPS/TTFT 等数据源待后续。
6. **三列底部状态栏**：左列面包屑/分支/待办/状态 → 中列上下文进度块 + 百分比 + `已用/上限` → 右列出/入 token + 费用；下一行 cwd，再下一行模型，最底环境行（窄屏隐藏后两行）。

开关与降级：

- `PERSONAL_AGENT_UI=rich` 强制绘制边框与 24 位色（管道/截图也能看线框），`PERSONAL_AGENT_UI=plain` 强制纯文本；未设置时按 TTY 自动判断。
- `NO_COLOR=1`（或 `COLOR=0`）关闭全部颜色，布局不变。
- 非 TTY（管道/重定向）默认纯文本，不输出 ANSI；`COLUMNS` 可指定宽度，实例见 `docs/acceptance-phaseIV.md`。
- 配色集中在 `cli/theme.py` 的 10 个令牌（`bg`/`surface`/`border`/`text`/`muted`/`accent`/`success`/`warning`/`error`/`link`），渲染层不再写硬编码色值。
- 输入：prompt_toolkit 可用时带斜杠命令补全与底部工具栏（`PERSONAL_AGENT_TOOLBAR=0` 关闭工具栏；`PERSONAL_AGENT_INPUT=plain` 强制裸 `input()`）。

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

仓库里的 `magpie-plugin/` 是一个 Magpie **agent 插件**（`kind: agent`）：装好后 Magpie 的 Agents 页会多一行「私人助理」，在那里选定模型，Magpie 把模型 id 写进本项目的 `data/config.json`（`{"default_model": "pdd/deepseek-v4.1-flash-1017"}`），CLI 下次启动照它跑。不改 Magpie 源码。

```powershell
magpie plugin add ./magpie-plugin   # 在仓库根目录；也可 magpie plugin add ./magpie-plugin/personal-agent.agent.js
magpie ls                           # Agents 列表应出现「私人助理」
magpie personal-agent <模型 id>      # 等价于在 Agents 页选模型
magpie personal-agent default       # 断开：Magpie 把写过的键还原
magpie plugin rm magpie-plugin      # 卸载插件
```

- 模型优先级：`.env` 的 `DEFAULT_MODEL`（人工设置）> `data/config.json` 的 `default_model`（Magpie 写入）> `AGENT_MODEL`；`/model` 的会话覆盖不回写文件。
- 启动日志会写 `使用持久化默认模型（来自 …data/config.json）`，`/config` 的「默认模型」也会显示该值。
- 插件只声明“模型存在哪”，不写网关地址与调用方标识（那些来自 `.env`），所以不需要 `connect`。
- `magpie ls` 里若该行显示 `CLI not found`，说明 `personal-agent` 不在 PATH：把虚拟环境 `Scripts` 目录加进 PATH，或改用打包好的 exe。
- 打包态（exe）数据目录是 `%APPDATA%\personal-agent\`，插件里的 `config` 要改成 `$APPDATA/personal-agent/config.json` 后再装（详见 `magpie-plugin/README.md`）。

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
- 需要覆盖的隐藏导入：`openai`、`httpx`、`httpcore`、`h11`、`anyio`、`certifi`、`idna`、`sniffio`、`dotenv`、`langgraph`、`langchain_core`、`rich`（脚本已显式声明）。
- Magpie 网关本体不打包；exe 仍连 `127.0.0.1:3425`，网关未启动时只给可读提示。
- 杀软误报：PyInstaller 产物可能被 Microsoft Defender 等误报（常见为 generic/heuristic 报毒）；建议自行构建并保留构建来源，必要时只对构建输出目录 `dist\` 做本地排除，不要为此关整机防护或下载来源不明的 exe。
- exe 只能在 Windows 构建；macOS / Linux 需在各自平台打包。

## 本地验证

```powershell
python -m unittest discover -s tests -v
python -m compileall -q agent tools cli scripts tests main.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run   # 只看 exe 打包参数，不实际构建
```

CLI/provider 的离线单测会使用 mock；真实 Magpie 联调需要网关本机运行。`scripts/selfcheck_provider.py` 可离线自检本机地址判定、鉴权头优先级与隐藏工具不下发。

当前全量单测 **261 项全部通过**（0 失败 0 错误，2026-12-01 实测）。MCP 相关用例需本机有 `npx`（stdio server）或本地 HTTP server，未就绪时相关用例按离线路径断言，不影响离线回归。

## 常见问题

- **本机网关连不上：** 确认 Magpie 正在监听 `127.0.0.1:3425`，`MAGPIE_BASE_URL` 包含 `/v1`，并检查 `NO_PROXY` 是否包含 `127.0.0.1,localhost`。
- **模型列表为空或请求失败：** 检查 `/models` 响应；兼容数据字段包括 `id`、`name`、`model`。请求失败会提示网关不可用，模型名可按 `DEFAULT_MODEL`/`AGENT_MODEL` 回退。
- **Windows 控制台中文乱码：** 设置 `PYTHONUTF8=1`，或在命令提示符运行 `chcp 65001` 后重启 CLI。
- **必须填 OpenAI Key 吗：** 不需要。Magpie 网关模式下只需要 `MAGPIE_BASE_URL` 和一个模型 id（`DEFAULT_MODEL`，或用 `/model` 现场切换）；`MAGPIE_API_KEY` 填占位值即可，网关不校验。`OPENAI_API_KEY` 只是旧 OpenAI 兼容配置的遗留项，留空也能正常启动。
- **不希望泄露密钥：** 真实密钥只放在本机 `.env` 或安全环境变量中，不提交 `.env`；Magpie 占位 Key 不需要换成个人密钥。
- **本机服务要求 HTTP：** 不要为 Magpie 强制设置 HTTPS；协议按配置地址原样使用。
- **查看原始工具结果：** `cli/render.py` 已合入，默认只显示工具调用与业务摘要；需要看原始 JSON 时设 `PERSONAL_AGENT_DEBUG=1`（兼容 `AGENT_DEBUG`、`DEBUG`）再启动。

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
- [v4 阶段 II MCP / Skills / Prompts 验收](docs/acceptance-phaseII.md)
- [v4 阶段 IV UI 第一批验收](docs/acceptance-phaseIV.md)
