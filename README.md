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

依赖里包含 `rich>=13,<14`（CLI v3 新增），用于启动页、命令面板与状态栏的富文本展示；未安装 Rich、非 TTY（管道/重定向）或 `NO_COLOR=1` 时自动降级为纯文本，不影响功能。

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

以上共 18 个变量，与 `agent/config.py`、`agent/memory/history.py`、`cli/render.py` 实际读取的环境变量一致；Magpie 四项用于网关配置。

`MAGPIE_CALLER_ID` 已接线：`/models`、对话请求与用量查询都带 `Authorization: Bearer magpie-<caller_id>`，同时把 `User-Agent` 设为同一标识供网关回退归类；改成别的值时用量会记到新的 Agent 名下。

## 使用

```powershell
personal-agent
personal-agent "把这段内容总结成要点"
```

无参数时进入交互模式；提供一段文本时以一次性模式处理、打印回复并退出。一次性处理成功退出码为 `0`，处理失败为 `1`。输入普通文本交给 Agent；输入斜杠命令执行 CLI 功能。

### 启动页、命令面板与状态栏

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
  命令速览: /help  /models  /model  /usage  /todos  /memory  /config  /clear  /exit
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
| `/memory` | 查看偏好和记忆条目数 |
| `/clear` | 清空当前会话上下文，不删除持久化历史 |
| `/exit`、`exit`、`quit`、`退出` | 退出交互模式 |

命令名忽略大小写；命令参数会 trim 首尾空白。未知命令显示提示并引导输入 `/help`。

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

CLI 注册了六个工具：`summarize_items`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file` 和示例工具 `echo_params`；其中 `echo_params` 标为 `hidden`，实际下发给模型的只有前五个。待办写入统一走 `add_todo`；工具通过 `tools/registry.py` schema 供模型选择，并统一返回 `{ok, data, message}`。

| 工具 | 用途 | 参数 | 结果重点 |
| --- | --- | --- | --- |
| `summarize_items` | 汇总文本、提取 URL 和后续动作 | `items: list[str]` | `topic`、`key_points`、`follow_ups`、`count`、`links`、`actions` |
| `add_todo` | 唯一待办写入入口 | `text: str` | 新 todo 条目 |
| `list_todos` | 列出或按状态筛选待办 | `status?: pending/done` | todos 与 count |
| `complete_todo` | 将指定待办标为完成 | `id: str` | 更新后 todo |
| `read_text_file` | 按固定项目根读取文本，拒绝越界 | `path: str` | 文本与截断信息 |
| `echo_params` | 注册表插拔示例，仅用于测试/演示（`hidden`，不下发给模型） | JSON object | 回显的 data |

工具参数由 registry schema 在 handler 前校验，非法参数不会进入 handler。新增工具须新增 handler 并登记 `ToolSpec`，不需要改 graph 节点。`save_note` 与待办写入重叠，已移除，由 `add_todo` 统一处理。

`echo_params` 是插拔验证用的示例工具，已在注册表里标为 `hidden=True`：仍可登记与直接调用（测试用），但**不再随 `get_tool_schemas()` 下发给模型**，模型实际可用的是上面五个工具。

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
