# 私人助理 Agent：现状评审、市场调研与整合总纲（2026-12-01）

> 本文是今天所有结论的合并总册。分册：`REVIEW-v7.md`（离线评审）、`SPEC-CLI-v4.md`（功能/扩展路线）、`SPEC-UI-v1.md`（UI 设计原则）、`SPEC-UI-replica.md`（Pi 界面复刻规格）。代码基线：仓库 `https://github.com/tanghuo1/personal-agent`，HEAD `2bd57b80c05be7a8a58d294ee62a0900d8f56e2d`。

## 目录
1. 当前 Agent 现状盘点
2. 本轮离线评审结论（实测结果 + 遗留问题）
3. 主流 Agent 市场调研（外观、功能、扩展机制、命令体系）
4. Pi 插件兼容性结论（能不能直接装、哪些能复用）
5. 可整合能力清单（P0 / P1 / P2）
6. 斜杠命令自动补全方案
7. UI 复刻规格（布局、元素对照、配色、状态、降级、代码映射）
8. 风险与边界
9. 分阶段路线图与验收命令
10. 分册索引

---

## 1. 当前 Agent 现状盘点

### 1.1 运行形态
- Python 3.11+ / LangGraph CLI；交互 REPL + 一次性命令模式；接入本机 Magpie 网关（`http://127.0.0.1:3425/v1`）。
- 模型解析优先级：会话 `active_model` → `.env`/环境变量 `DEFAULT_MODEL` → `<DATA_DIR>/config.json` 的 `default_model` → `%APPDATA%/personal-agent/config.json` → `AGENT_MODEL`。
- `/model` 只改进程内存，不回写文件；`/usage` 读取网关用量汇总与逐条请求记录。

### 1.2 已注册工具（`tools/registry.py`）
| 工具 | 作用 |
| --- | --- |
| `summarize_items` | 汇总多条文本/链接要点：主题、结论、待跟进、后续动作、链接、条目数 |
| `add_todo` | 新增待办条目 |
| `list_todos` | 列出待办（id、内容、状态） |
| `complete_todo` | 完成指定待办 |
| `read_text_file` | 读取本地文本文件 |
| `echo_params` | 隐藏示例工具（不下发模型，保留注册与直接调用入口） |

### 1.3 记忆与持久化（`agent/memory/`）
- `preferences.json`：用户偏好；`todos.json`：待办；`history.json`：对话历史；JSON 原子写入，损坏降级为空结构，不阻止启动。
- 缺口：无自由格式事实记忆条目；无会话快照保存/恢复；无项目级记忆文件。

### 1.4 当前界面（`cli/render.py`、`cli/app.py`）
- 已有：Rich splash 启动页、欢迎/命令面板、底部状态栏、日志分流（对话区只留工具摘要，调试日志写文件）、纯文本降级。
- 缺口：REPL 使用裸 `input("你：")`（`cli/app.py` 输入位），无命令补全、无历史回溯下拉；Hero 与欢迎面板是两块分离的单列渲染；缺分区元信息列表、消息块对齐、性能条、独立输入框、上下文占用进度条。

### 1.5 总体缺口概览
| 类别 | 现状 | 缺口 |
| --- | --- | --- |
| 输入交互 | 裸 `input()` | 命令自动补全、历史回溯、下拉选择 |
| 联网能力 | 无 | 网页搜索、URL 抓取、PDF/页面正文提取 |
| 文件/执行 | 只能读文本文件 | 写文件、精确编辑、目录浏览、受控 shell |
| 事实记忆 | 偏好/待办/历史 | `/memory` 事实条目、跨会话长期记忆 |
| 会话管理 | 历史落盘不可恢复 | 快照保存、标签命名、`/resume` 恢复 |
| 扩展层 | 无 | MCP 客户端；第三方工具服务接入 |
| 知识包 | 无 | Skills（SKILL.md）、prompt markdown 模板目录加载 |
| 流程模式 | 直接对话 + 工具循环 | Plan 模式、权限分级确认 |
| 编排 | 单进程单会话 | 子代理、后台任务、多会话隔离 |

---

## 2. 本轮离线评审结论（REVIEW-v7）

### 2.1 实测结果（Linux / Python 3.12.11 / Node v22.23.4）
| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| 源码编译 | `python -m compileall -q agent tools cli scripts tests main.py` | 通过 |
| 单元测试 | `python -m unittest discover -s tests` | 182 项全部 OK（3.96s） |
| 插件自检 | `node --test magpie-plugin/personal-agent.test.mjs` | 3 项 pass，0 fail |
| 离线干跑 | `python scripts/dry_run.py` | 退出 0 |
| 离线 E2E | `python scripts/e2e_offline.py` | `E2E_OFFLINE_OK` |
| 故障注入 | `python scripts/fault_injection.py` | `FAULT_INJECTION_OK` |
| provider 自测 | `python scripts/selfcheck_provider.py` | `ok: true`，退出 0 |
| 打包 dry-run | `python scripts/build_exe.py --dry-run` | 退出 0；onedir + `--console`；隐藏导入 2593 项 |

结论：离线复核通过，无 P1 阻塞项；远端无 v6 之后的新提交。

### 2.2 复验确认达标项
- **配置持久化链路**：环境 `DEFAULT_MODEL` → `data/config.json` → APPDATA `config.json` → `AGENT_MODEL`；非法 JSON、非对象、读失败降级空 dict；`Path.home()` 抛错时退到工作目录。
- **网关请求**：caller 非空时 `Authorization: Bearer magpie-<caller_id>`，同时带 `User-Agent` 回退归类；本机地址（127.0.0.1 / localhost / ::1）`trust_env=False` 绕过系统代理；伪造主机名不误判。
- **用量归一化**：汇总优先取 `agents[]` 本 Agent 分项（scope=`agent`），无分项退回顶层并标 `gateway`；缺失字段为 `None`，不编造 0；请求记录分页 1–200 校验，非 dict 条目丢弃。
- **客户端资源**：OpenAI 客户端按连接配置缓存，配置变更先关旧客户端；`atexit` 注册关闭。
- **工具隐藏**：`echo_params` `hidden=True`，不下发模型 schema，注册表与直接调用入口保留。
- **插件自检**：`package.json` 声明 `magpie.agent`；agent 对象 id 字符集、config 路径形式、model 键 `default_model` 校验通过；插件不写 `.env`、不导出 `connect`/`own`。

### 2.3 遗留问题（按优先级）

#### P2-1 插件 `dir` 写死本机路径（未修）
- 位置：`magpie-plugin/personal-agent.agent.js` 第 32 行 `dir: "D:/私人agent"`。
- 风险：开发机特定目录且含中文；换机器、挪目录或打包分发后，Magpie “CLI 在位”探测可能误判 `CLI not found`。
- 建议：优先依赖 `bin`（PATH 中的 `personal-agent`）探测，`dir` 留空或改为环境变量可覆盖；若契约必填，README 标明按机修改并避开中文路径。

#### P3-1 `.env.example` 注释与模型口径过时（未修）
- `MAGPIE_CALLER_ID` 条目仍写“尚未随请求发送”，实际 G1 已接线，标识随 `/models`、对话、用量请求发送。
- 示例 `AGENT_MODEL=gpt-4o-mini` 与打包态默认模板 `DEFAULT_GATEWAY_MODEL=group/never-stuck` 不一致，开发态与打包态兜底模型口径分叉。

#### P3-2 验收文档 stale（未修）
- `docs/acceptance-phaseE.md:15` 写全量 69 项；`phaseF.md:37`、`phaseG.md:52` 写 120 项；当前实际 **182 项**。
- `phaseG.md:42-46` G3 段落仍标“本版未实现（待能力探测）”，与已落地的 `magpie-plugin/` 不符；需补插件 node 自检与 `test_config.py` 持久化用例说明。

#### P3-3 openai 依赖锁版本漂移（未修）
- 锁 `openai>=1.40,<3.0`，本机实测安装 3.60.0（落在锁范围之外）离线全绿；新环境按锁安装得到未在线验证版本。建议在线复测确认 3.x 兼容后放宽上限，或锁 2.x 复测。

#### P3-4 测试快照旧变量名（未修）
- `tests/test_phase_de.py:91、182` 快照仍写 `MAGPIE_DEFAULT_MODEL`；实现与 `.env.example` 读 `DEFAULT_MODEL`。目前不失败，属命名漂移，建议统一。

#### P3-6 命令级测试偏薄（未修）
- `/todos`、`/memory`、`/clear` 无独立命令级契约用例；一次性模式 CLI→内核衔接在测试中仍被 mock。建议补命令级用例与一条不 mock 内核的衔接用例。

#### P3-7 插件 config 路径为 Windows 形态（记录性）
- `config: "~/AppData/Roaming/personal-agent/config.json"`；目标 Windows exe 可接受；跨 macOS/Linux 分发时需按宿主系统拼接 APPDATA/XDG 路径。

#### P3-8 本轮新记小项
- `agent/llm.py` 本机网关注入自建 `httpx.Client(trust_env=False)`；需确认 SDK `client.close()` 连带关闭注入客户端（不同版本行为可能不同），否则连接池只在进程退出时释放。
- `_active_model` 为模块级全局：单进程单会话无问题；多会话/多连接时模型状态应上移到 CLI 会话层。

### 2.4 待在线联调（离线 mock 不能代替）
1. 插件宿主是否真实加载 `*.agent.js`；`magpie plugin add ./magpie-plugin` 后 `magpie ls` 出现「私人助理」。
2. Agents 页选模型后 `config.json` 写入 `default_model`；重启生效；切回/断开后 Magpie 还原该键。
3. 真实网关 `/models` 列表、`/model <id>` 切换、闲聊回复、工具回调；`/usage` 按 `personal-agent` 归类。
4. 兜底模型 `group/never-stuck` 在网关可用；不可用时首启对话报模型不存在。
5. 干净 Windows 环境 exe 产物回归；插件在 exe 数据目录下写读闭环。
6. 真实模型下的人设语气、回复长度与结构（离线只验证提示词注入）。

---

## 3. 主流 Agent 市场调研

### 3.1 对照总表
| Agent | 形态与外观 | 核心工具/能力 | 扩展机制 | 命令体系要点 |
| --- | --- | --- | --- | --- |
| **Claude Code** | 终端 TUI；工具过程折叠摘要；状态栏模型/上下文；`@` 文件引用 typeahead | 文件读写编辑、Bash、Git、搜索、MCP 工具；多步自主编码；钩子 hooks | MCP 服务器；插件市场 `/plugin`；自定义斜杠命令 markdown；Agent Skills | `/help /model /clear /compact /resume /init /memory /mcp /review`；MCP 提示词注册为 `/mcp__<server>__<prompt>` |
| **Pi** | 极简终端 harness；品牌 logo 页、Skills/Prompts/Extensions/Themes 分区面板、底部状态栏、独立输入框 | 多供应商模型切换；按需 Skill 加载；后台子代理；浏览器/视觉扩展；用量与预算 | npm/git 安装 Pi 包四类：extension（TS/JS）、skill（SKILL.md）、prompt（markdown）、theme（样式）；MCP adapter 桥接标准 MCP | `/skill:name`；prompt 模板即斜杠命令；`/reload` 热更新 |
| **OpenCode** | 终端 TUI / 桌面 / IDE / Web / SDK 多端同内核；diff 视图、任务配方 | 文件操作、命令执行、自检闭环；Playwright 浏览器自动化；自定义 Agent | MCP 服务器；事件钩子插件；SKILL.md 技能；自定义斜杠命令；自定义 Agent（独立提示词/模型/工具） | 自定义命令复用斜杠体系；插件覆盖记忆、编排、通知、监控、计划工具集 |
| **Goose** | Rust 内核；CLI + 桌面 + ACP 服务；MCP Apps 可在桌面渲染交互 UI | Developer 扩展 shell/write/edit/tree/read_image；数据库、浏览器、GitHub、Slack、Jira 等 70+ MCP 扩展；子代理；YAML 配方；定时任务 | MCP 原生扩展层；ACP 标准接 IDE；配方版本化进 CI；四种权限模式（自主/手动/智能/仅对话）；提示词注入检测与对抗审查 | 配方可由斜杠命令、桌面、deeplink、CI 触发；子代理管理命令 |
| **Gemini CLI** | 开源 TUI；Plan Mode 默认；gVisor 沙箱；子代理预览 | 大上下文分析；MCP 工具；技能热重载；会话快照恢复；用量统计 | MCP 服务器；扩展生态 `gemini extensions install`；Agent Skills；`GEMINI.md` 项目记忆 | `/about /agents /memory /chat save /chat resume /mcp /skills reload /stats` |
| **Codex CLI** | Rust 重写、零依赖；终端编码代理；沙箱执行 | GPT 系列模型；沙箱命令执行；PR/代码评审 | MCP（TOML 配置）；可被 Goose 等作为 provider 委派 | `/help /model /new /compact /resume /init /mcp /review` |
| **Aider** | 轻量终端；结对编程；每次改动自动 git 提交 | 任意 100+ 模型；仓库级编辑；git 自动提交 | 模型供应商接入；无独立插件市场 | `/help /model /clear /load`；无 MCP 命令体系 |

### 3.2 跨 Agent 界面共性
1. 启动品牌页：logo + 名称 + 标语 + 当前模型/目录/状态。
2. 分区面板：命令、技能、扩展、记忆分区展示，而非一屏纯文本。
3. 底部状态栏：分支/目录、模型、上下文或 token、待办/状态；不打断对话流。
4. 独立输入框：输入区与输出区分离，支持历史回溯与补全。
5. 日志降级：INFO/调试日志写文件，对话区只留工具摘要与回复。

### 3.3 跨 Agent 能力共性
- **文件**：读、写、精确替换编辑、目录树/搜索。
- **执行**：受控 shell；输出截断摘要；高危操作确认。
- **联网**：网页搜索、URL 抓取、PDF/页面正文提取。
- **记忆**：项目级记忆文件 + 用户事实条目；跨会话持久化。
- **会话**：保存快照、标签命名、`/resume` 恢复。
- **模型**：会话内切换；模型列表拉取；兜底默认模型。
- **扩展**：MCP 服务器工具接入；Skills 知识包；提示词模板。
- **流程**：Plan 模式（先只读规划，确认后执行）；权限分级（自动/询问/只读）。
- **编排**：子代理拆分任务；后台任务；定时触发。

### 3.4 命令体系共性
内置命令高度重合：`/help /model /clear /new /resume /memory /init /mcp /review /usage /agents /skills`。自定义命令走 markdown 文件；外部服务（MCP prompts、技能）动态注册进同一张命令表，输入 `/` 即可看到全部候选项。

---

## 4. Pi 插件兼容性结论（重点）

### 4.1 Pi 包四类结构
| 类型 | 载体 | 运行方式 | 与本 Python Agent 兼容性 |
| --- | --- | --- | --- |
| **extension** | `*.ts/*.js`，依赖 Pi 宿主 API（事件、UI widget、子进程挂钩） | Pi 进程加载执行，`pi install npm:<pkg>` | **不能直接安装复用**：运行时不同（Node vs Python），宿主 API 不存在；内嵌 Node sidecar + Pi API 适配成本高、收益低 |
| **skill** | 目录 + `SKILL.md`（YAML frontmatter `name`/`description` + markdown 指令；可选 `scripts/ references/ assets/`） | 宿主解析 markdown，按需注入上下文 | **可直接复用**：Agent Skills 宿主无关开放标准（Claude Code、Cursor、Gemini、OpenCode 等同格式）；Python 侧做目录扫描、frontmatter 解析、按需注入 |
| **prompt** | markdown 提示词模板（斜杠命令后备选项） | 宿主读取模板文本，替换参数后注入 | **可直接复用**：解析标题/正文/`$ARGUMENTS`，映射为本地斜杠命令 |
| **theme** | 终端样式描述（颜色、边框、排版约定） | 宿主渲染层消费 | **可借鉴映射**：Pi 主题配色转 Rich 主题常量；不可原样执行 |

### 4.2 结论
- **不能在本 Agent 直接执行 `pi install` 安装 Pi extension**。Pi 扩展是 Pi 宿主私有运行时扩展，不是跨平台插件。
- 可移植部分：**Skills（SKILL.md）、prompt 模板、theme 配色**。
- 想接入 Pi 市场某扩展对应的能力（联网搜索、浏览器、子代理、预算监控），正确路径：① 优先找对应能力的**标准 MCP server**，由 Agent 的 MCP 客户端接入；② 标准能力无现成 MCP 时在 Python 内核原生实现；③ 仅当确有必要且无替代，再评估 Node sidecar 隔离运行，不进主线。

### 4.3 MCP：跨厂商标准扩展层
MCP Python SDK 提供 `Client` / `ClientSession`，支持本地子进程 stdio、SSE、Streamable HTTP URL 三种传输；能力含 `list_tools()`（名称/标题/描述/输入 schema）、`list_prompts()`、`get_prompt()`、`list_resources()`。这是 Claude Code / OpenCode / Goose / Gemini 共用的工具接入方式；接一次即可对接公开 MCP server（文件系统、浏览器、数据库、搜索、Git、日历等）。

---

## 5. 可整合能力清单（分级）

### P0 — 基础能力补全（先让 Agent “能办事”）
| # | 能力 | 设计要点 | 数据/依赖 |
| --- | --- | --- | --- |
| 1 | 斜杠命令自动补全 | 见第 6 节 | prompt_toolkit |
| 2 | 联网搜索工具 | 封装搜索提供商（Tavily / Brave / SerpAPI 等，提供商可配置）；入参查询词、可选时间范围；返回标题、链接、摘要、时间；结果经摘要工具压缩进上下文 | HTTP 客户端；提供商 key 配置 |
| 3 | URL 抓取工具 | 页面正文去导航/广告；PDF 文本提取；YouTube 字幕/视频信息；失败返回可读错误，不抛栈 | HTTP + PDF 解析 |
| 4 | 文件写/编辑 + 目录浏览 | `write_file`（新建/覆盖，先确认路径）、`edit_file`（精确字符串替换，多处命中报错）、`list_dir`（目录树 + 行数/大小）；与现有 `read_text_file` 凑齐文件工具集 | 本地文件系统 |
| 5 | 受控 shell | `run_shell`：超时、输出截断、命令白名单/高危确认；开发环境可放宽，打包默认询问 | 子进程；权限分级 |
| 6 | 事实记忆 `/memory` | 内存事实条目（键值 + 正文 + 时间）存 `memory.json`；命令 `/memory add <内容>`、`/memory list`、`/memory forget <id>`；启动时把关键事实注入系统提示 | memory 模块扩展 |
| 7 | 会话保存与恢复 | `/chat save <标签>` 写快照（历史 + 待办 + 模型）；`/resume <标签>` 恢复；快照目录外置数据目录 | history/todos 序列化 |
| 8 | MCP 客户端最小闭环 | 配置声明 MCP server（command/args/env 或 URL）；启动连接、`list_tools()` 后工具命名空间化为 `mcp__<server>__<tool>` 注册进现有注册表；调用走 SDK；连接失败 server 标离线，不阻塞主会话 | MCP Python SDK |

### P1 — 知识包、流程与权限
| # | 能力 | 设计要点 |
| --- | --- | --- |
| 9 | Skills 加载 | 扫描 `skills/<name>/SKILL.md`（项目目录优先，其次用户数据目录）；解析 frontmatter；`/skills` 列出，`/skill:<name>` 注入指令；模型按描述自主判断何时加载；兼容 Agent Skills 标准目录结构 |
| 10 | 提示词模板目录 | `prompts/*.md` 映射斜杠命令；支持 `$ARGUMENTS`；模板正文作为命令执行时提示词前缀 |
| 11 | Plan 模式 | `/plan` 进入只读规划态（禁用写文件/shell 工具），产出计划文本；用户确认后 `/apply` 解锁执行；退出回到普通模式 |
| 12 | 权限分级 | 工具分只读 / 写文件 / 执行命令三档；配置自动、询问、只读三种模式；高危命令（删除、安装、网络写操作）执行前二次确认 |
| 13 | 子代理（轻量版） | 拆分研究/整理类子任务，独立上下文与工具子集，结果汇总回主会话；先进程内函数调用，不先上多进程 |

### P2 — 生态与体验增强
| # | 能力 | 设计要点 |
| --- | --- | --- |
| 14 | 后台任务 / 定时触发 | 长任务后台运行，完成通知；后续对接定时任务面板 |
| 15 | 浏览器自动化 | 接 Playwright/浏览器类 MCP server；页面快照、截图、表单操作 |
| 16 | 多会话管理 | 会话列表、切换、隔离模型与记忆；`/agents` 类命令管理 |
| 17 | 主题系统 | Pi theme 配色映射为 Rich 常量；暗色/亮色/高对比切换；状态栏与面板配色统一 |
| 18 | 语音输入 / 桌面通知 | 按需接入，非主线 |

---

## 6. 斜杠命令自动补全方案

### 6.1 现状问题
REPL 使用标准库 `input()`，终端不提供补全；主流 Agent 输入 `/` 都弹出命令下拉，支持子串过滤、上下键选择、回车确认。

### 6.2 技术选型
- **prompt_toolkit（首选）**：Python 事实标准终端交互库；`Completer`、下拉展示、历史记录、键绑定；与 Rich 输出渲染不冲突。
- **备选 Textual**：内置输入组件自带补全，但要整体切到 TUI 框架；当前阶段不提前引入。
- **降级**：非 TTY（管道、一次性模式、Windows 兼容性受限）退回裸 `input()`，无头模式可用。

### 6.3 补全来源（命令表动态合并）
1. 内置命令：`cli/commands.py` 的 `COMMAND_HELP`（name + 描述）。
2. Prompt 模板：`prompts/*.md` 解析出的命令名。
3. Skills：`/skill:<name>` 形式。
4. MCP prompts：`/mcp__<server>__<prompt>`；MCP tools 不走斜杠命令（模型自主调用），在 `/mcp` 命令下列出。

### 6.4 交互行为
- 输入 `/` 立即弹出下拉；继续输入按命令名 + 描述做大小写不敏感子串过滤。
- `↑/↓` 移动高亮；`Tab` 或 `Enter` 选中补全；`Esc` 关闭下拉；已输入完整命令参数后 `Enter` 正常执行。
- 下拉第二列显示命令帮助（描述）；与现有 `/help` 同源。
- 普通输入历史由 prompt_toolkit `History` 提供，`↑/↓` 回溯上一轮输入。

### 6.5 落地步骤
1. `requirements.txt` / `pyproject.toml` 增加 `prompt-toolkit>=3.0`；评估 Windows 控制台兼容与打包隐藏导入。
2. 新增 `cli/completion.py`：`CommandCompleter`（合并命令表、过滤逻辑、展示元数据）。
3. `cli/app.py` REPL 把 `input()` 替换为 prompt_toolkit `prompt()`；非 TTY 分支保留裸输入。
4. 命令表注册接口留扩展位：技能、模板、MCP prompts 后续调用同一注册函数追加候选项。
5. 补测试：命令名匹配、子串过滤、参数态不误弹、TTY 降级路径；离线 E2E 脚本保持可跑。

---

## 7. UI 复刻规格（对齐 Pi v1.6.1 截图）

### 7.1 复刻边界
**照抄**：整体布局、面板结构、分区标签、消息对齐方式、状态栏字段顺序、输入框形态、性能条样式、配色令牌、宽/窄屏降级规则。
**不照搬**：Pi Logo 图形、Pi 包名/扩展名、Pi 专有文案商标；私人助理用自己的名称、Logo 标记、命令和模型信息。

### 7.2 目标线框（按截图顺序）
```
┌─ 私人助理 v0.1.0 ─────────────────────────────────────────── ● online │ 普通 ─┐
│                              ▦▦                                               │
│                        Let's build something great                            │
│          magpie/workbuddy-ai/hy4flash-free · high effort   ┌ Welcome ───────┤
│          D:\私人 agent                                      │ Ask 私人助理…   │
│                                                             ├ Commands ──────┤
│                                                             │ /help /model … │
└─────────────────────────────────────────────────────────────┴────────────────┘

[Skills]    alma-send-file, browser-skill, …（逗号分隔，换行排列）
[Prompts]  /council, /parallel-research, …
[Extensions] alma-live.ts, magpie.ts, …
[Skill warnings]
  "alma-send-file" collision:
    ✓ auto (user)  ~\.pi\agent\skills\alma-send-file\SKILL.md
    ✗ ~\.agents\skills\alma-send-file\SKILL.md (skipped)
  "swarm" collision:
    ✓ auto (user)  ~\.pi\agent\skills\alma-swarm\SKILL.md
    ✗ ~\.agents\skills\alma-swarm\SKILL.md (skipped)

──────────────── Update Available ────────────────
New version 1.7.0 is available. Run pi update
Changelog: https://pi.dev/changelog

你好                                                                 [Copy]
<置灰：模型内部草稿/思考行，默认不展示原文>
你好！我是你的编程助手，可以帮你查看文件、运行命令、修改代码、调试问题……
有什么我可以帮你的吗？ 😊

(↻ TPS 12.5 tok/s | ⚡ TTFT 5.4s | ✓ 5.8s | ⬆ 9.6k | ⬇ 72)

┌──────────────────────────────────────────────────────────────┐
│ ▌                                                             │
└──────────────────────────────────────────────────────────────┘

pi-lens   main  ✓ done 5s                    ≡ [████░░░░░░] 1.0% · 9.7k/960k      ⬆9.6k  ⬇72  $0.000
D:\私人 agent
⌁ Magpie · Hy4 flash (FREE) · high
LSP Active: python | RTK disabled: rtk binary not found in PATH
```

### 7.3 元素对照表（Pi 截图 → 私人助理）
| # | Pi 截图元素 | 私人助理对应 | 数据来源 |
| --- | --- | --- | --- |
| 1 | 左上 `Pi v1.6.1` | 左上 `私人助理 <版本>`（版本读 pyproject） | config / pyproject |
| 2 | 右上窗口控件 | 不绘制；终端模拟器自带 | — |
| 3 | 紫色方块 Logo | 自有方块标记，强调紫居中；不复制 Pi 标志图形 | 渲染常量 |
| 4 | 标语 `Let's build something great` | 同款居中次级标语行；文案可用中文随和定位，位置/层级一致 | 渲染常量 |
| 5 | 模型行 `magpie/…/hy4flash-free · high effort` | `<provider>/<model> · <effort>`；effort 无配置省略后缀 | provider / settings |
| 6 | 目录行 `D:\私人 agent` | `Path.cwd()`；超长缩写末两级 | `Path.cwd()` |
| 7 | 右上 Welcome 卡片：Welcome / Ask Pi anything / 分隔线 / Commands / 命令列表 | 同款右卡片：Welcome / Ask 私人助理 anything / Commands；命令列表来自 `COMMAND_HELP`，与 `/help` 同源 | `cli/commands.py` |
| 8 | `[Skills]` 技能列表 | 技能注册表；无技能整区隐藏 | skills registry |
| 9 | `[Prompts]` 模板命令列表 | prompt 模板注册表；无模板隐藏 | prompts registry |
| 10 | `[Extensions]` 扩展列表 | MCP server / 已加载扩展列表；无扩展隐藏 | MCP registry |
| 11 | `[Skill warnings]` 冲突树 ✓/✗ | 同名技能/模板在用户目录与项目目录重复时的冲突树；✓ 绿采用，✗ 红跳过，路径置灰 | 注册表去重逻辑 |
| 12 | Update Available 横幅（细线 + 版本说明 + 链接） | 版本更新/网关离线/配置警告横幅；普通提示暗边框，警告黄、错误红 | provider 探测 / 版本检查 |
| 13 | 用户消息靠右行 + 行尾 `[Copy]` | 用户消息靠右整块；行尾 `[Copy]`；纯终端复制由 `/copy-last` 承担，不做可点击控件 | REPL 消息渲染 |
| 14 | 置灰内部草稿行 | 模型草稿/工具原始 JSON 仅 debug 开关可见；对话区只显示置灰短句摘要 | llm / debug 开关 |
| 15 | 助手回复靠左多行 | 助手消息靠左；标签 + 折行；工具调用行夹在消息之间 | 现有 tool_call/result 行 |
| 16 | 回复下性能条 TPS/TTFT/耗时/入/出 token | 字段顺序：`↻ TPS … | ⚡ TTFT … | ✓ 耗时 …s | ⬆ 入 | ⬇ 出`；缺数据字段省略，不显示 0 | llm usage 快照 |
| 17 | 边框输入框 + 块状光标 | 独立边框输入框，跨整行宽度；光标在左；placeholder 提示命令数/模式 | prompt_toolkit |
| 18 | 状态栏左：面包屑 + 分支 `main` + 状态 `✓ done 5s` | 左列：当前技能/扩展面包屑 + git 分支 + 状态与本轮耗时 | git 探测 / 会话状态 |
| 19 | 状态栏中：`≡` + 进度条 + 百分比 + `已用/上限` | 中列：菜单标记 + 文本进度块 + 百分比 + `used/limit`；上限未知只显示已用 token | settings 上下文窗口 + usage |
| 20 | 状态栏右：`⬆ 出 ⬇ 入 $费用` | 右列：输出 token、输入 token、本次费用；无费用数据省略 `$` | usage |
| 21 | 目录行（状态行下方） | cwd 单独一行，位于模型行之上 | `Path.cwd()` |
| 22 | 模型行 `⌁ Magpie · Hy4 flash (FREE) · high` | `⌁ <provider> · <model> · <effort>`；provider/effort 缺省省略 | provider / settings |
| 23 | 最底环境行 `LSP Active: python | RTK disabled: …` | 最底小字环境行：运行模式、打包态、被禁用实验项；无内容整行隐藏 | settings / 会话状态 |

### 7.4 布局规则
- **Hero 面板**：外层单边框面板；宽屏（≥100 列）Rich `Layout` 双列：左/中区 Logo + 标语 + 模型行 + 目录行；右列 Welcome 卡片（内嵌小边框或分隔线 + 命令表）。窄屏上下堆叠。现有 `render_splash` 与 `render_welcome_panel` 合并为一个 Hero 渲染函数。
- **元信息分区**：每区一行，方括号标签加粗 + 空格 + 逗号分隔条目；超宽换行续排；超出两行显示 `+N`。标签用警告黄令牌；条目次要灰；空注册表整区隐藏。警告树缩进 2 空格，✓ 绿、✗ 红，路径置灰，冲突名加引号。
- **横幅**：单行卡片，上下细线（警告黄）或暗边框；文案一行，链接纯文本跟在 `Changelog:` 后。网关离线、配置缺失复用同一组件，按级别换颜色。
- **对话区**：用户消息靠右对齐整块，行尾 `[Copy]`，长文本折行右对齐；助手消息靠左；性能条紧跟最后一条助手回复下方，字段顺序固定。
- **输入框**：上下边框横贯整行，左侧 1 空格内边距；块状光标；placeholder 输入为空时显示。prompt_toolkit 承载输入、历史与补全下拉；非 TTY 退回裸 `input()`。
- **底部状态栏**：三列顺序固定——左列面包屑/分支/状态耗时（下行 cwd，再下行模型行）；中列菜单标记 + 进度块 + 百分比 + used/limit；右列出/入 token + 费用；最底环境行独立小字。窄屏先砍费用，再砍待办，再砍耗时。

### 7.5 配色令牌（深色基准，集中主题字典）
| 用途 | 色值 | 说明 |
| --- | --- | --- |
| 背景 | `#1F2025` | 终端主底色 |
| 面板底 | `#27282F` | Hero、Welcome 卡片、输入框 |
| 边框 | `#3A3B43` | 面板、输入框描边 |
| 主文字 | `#E7E8EA` | 回复、标签、命令 |
| 次要文字 | `#9BA1A8` | 目录、路径、说明、元信息 |
| 强调紫 | `#A78BFA` | Logo、当前模型、选中高亮 |
| 成功绿 | `#7BC96F` | 工具成功、在线、✓ |
| 警告黄 | `#E8B33D` | 分区标签、冲突、更新提示、待确认 |
| 错误红 | `#E5646E` | ✗、工具失败、配置错误 |
| 链接蓝 | `#8AB4F8` | 文档/版本链接 |

终端等宽字体；不靠字号分层，强调用加粗/置灰/颜色。颜色只允许从主题字典取，渲染函数内不写零散 ANSI 色值。浅色主题后续另出令牌包。

### 7.6 组件状态
| 状态 | 场景 | 表现 |
| --- | --- | --- |
| 空闲 | 等待输入 | 输入框常亮；状态栏在线/模式；无旋转动画 |
| 工具执行中 | 工具未返回 | 工具名行 + 等待标记；结果行未出现；不重复打印参数 |
| 工具成功 | 返回 ok | 绿色 ✓ + 业务摘要 |
| 工具失败 | 返回错误/异常 | 红色 ✗ + 可读错误摘要；原始 JSON 仅 debug |
| 等待确认 | 高危写操作 / shell | 提示行 + 允许/拒绝选项；命令循环暂停 |
| 网关离线 | 连接拒绝/超时 | 横幅警告；状态栏离线标记；错误提示可读 |
| 会话恢复 | `/resume` 命中快照 | Hero/对话区恢复；状态栏显示恢复标签 |

### 7.7 代码落地映射
| 渲染元素 | 新增/修改函数（`cli/render.py`） | 调用位置（`cli/app.py`） |
| --- | --- | --- |
| 顶部标题行 | `render_title_row(version, online, mode)` | REPL 首屏最上方 |
| Hero 双列面板 | `render_hero(logo, tagline, model_line, cwd, welcome_card)` | 合并原 splash + welcome panel |
| 元信息分区 | `render_sections(sections: list[Section])` | Hero 下方 |
| 警告冲突树 | `render_warning_tree(warnings)` | 分区下方 |
| 横幅 | `render_banner(level, text, link?)` | 对话区上方 |
| 用户消息块 | `render_user_message(text, copy_label=True)` | 每轮用户输入后 |
| 助手消息块 | `render_assistant_message(text)` | 回复后 |
| 性能条 | `render_perf_strip(usage)` | 最后一条助手回复下方 |
| 输入框 | `render_input_box(placeholder)` + prompt_toolkit 绑定 | REPL 输入位 |
| 底部状态栏 | `render_footer_bar(breadcrumb, branch, state, context_bar, tokens, cost, cwd, model_line, env_line)` | 每轮对话前 |
| 命令来源 | 复用 `COMMAND_HELP`（Welcome 卡片 + 补全下拉同源） | `cli/commands.py` |

### 7.8 降级规则
- **≥100 列**：Hero 双列；命令表两列；进度条完整宽度。
- **70–99 列**：Hero 堆叠；命令单列；路径缩写末两级。
- **<70 列**：纯文本行序列；边框省略；状态栏字段按优先级裁剪。
- **非 TTY**（管道 / 重定向 / 一次性模式）：不渲染边框、下拉、进度条；离线单测、E2E、干跑脚本不受影响。

### 7.9 UI 复刻验收清单
1. 顺序齐全：标题行 → Hero 面板 → Skills/Prompts/Extensions 分区 → 警告树 → 横幅 → 靠右用户行 → 助手回复 → 性能条 → 边框输入框 → 三列底部状态栏。
2. Hero 宽屏左右双列；窄屏正确堆叠，无折行错乱。
3. 命令列表在 Welcome 卡片与补全下拉中同源一致。
4. 状态栏字段顺序：面包屑/分支/状态 → 上下文进度条 → token/费用；模型行在 cwd 下方；环境行最底。
5. 工具执行中、成功、失败、待确认、离线五种状态视觉可区分。
6. 颜色全部取自主题字典；渲染函数内无零散硬编码色值。
7. 非 TTY 与窄终端降级为纯文本；回归脚本保持通过。

---

## 8. 风险与边界

1. **运行时边界**：不承诺运行 Pi JS 扩展；跨平台可复用的只有 skill / prompt / theme 三类文本资产。
2. **MCP 异步集成**：现有内核同步 LangGraph + 同步 REPL；MCP SDK 异步。桥接层需 `asyncio` 桥（事件循环 + 线程内运行协程），注意子进程生命周期管理（退出关闭 stdio server）。
3. **打包影响**：新增 prompt_toolkit、MCP SDK 等依赖；Windows PyInstaller onedir 需补 hidden-import 与子进程打包；`.env`/数据目录仍外置。
4. **安全**：shell、文件写、MCP 工具属高危面；权限分级与确认必须先于开放工具；MCP server 配置只放本地数据目录，不随 exe 内置。
5. **测试口径**：离线 mock 覆盖补全过滤、工具注册、记忆读写、MCP 错误降级；真实 MCP server、浏览器、网关在线对话属在线联调项。
6. **上下文进度条**：需要 settings 增加模型上下文窗口上限字段；上限未知时只显示已用 token，不画百分比。
7. **框架克制**：Rich 输出 + prompt_toolkit 输入覆盖当前规格；仅当要求固定分栏窗格、独立滚动面板、常驻交互控件时再评估 Textual。

---

## 9. 分阶段路线图与验收命令

### 9.1 阶段规划
- **阶段 I（基础补全）**：斜杠补全（prompt_toolkit）、联网搜索、URL 抓取、文件写/编辑/目录浏览、受控 shell、`/memory`、会话保存恢复。
- **阶段 II（扩展层）**：MCP 客户端桥接（stdio + HTTP）、工具命名空间注册、连接失败降级；Skills 目录加载；prompt 模板目录。
- **阶段 III（流程与权限）**：Plan 模式、权限三档分级、子代理轻量拆分。
- **阶段 IV（外观收敛）**：分区面板、状态栏字段补齐、输入框分离、主题常量层、Hero 双列复刻。
- **阶段 V（生态增强）**：后台任务、浏览器 MCP、多会话管理、通知与语音（按需取舍）。

### 9.2 离线回归命令（阶段交付后保持可跑）
```bash
python -m compileall -q agent tools cli scripts tests main.py
python -m unittest discover -s tests -v
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run
node --test magpie-plugin/personal-agent.test.mjs
```

### 9.3 待在线联调
真实 MCP server 连接与工具调用；搜索/抓取提供商返回结构；真实网关下命令补全与会话恢复；Windows exe 新增依赖打包体积与启动表现；插件宿主加载、模型写回还原、真实网关对话闭环。

---

## 10. 分册索引
| 文件 | 内容 |
| --- | --- |
| `REVIEW-v7.md` | 本轮离线评审：测试结果、达标项、P2/P3 遗留清单、在线联调项 |
| `SPEC-CLI-v4.md` | 主流 Agent 调研、Pi 兼容性、P0/P1/P2 能力清单、MCP 与 Skills 路线 |
| `SPEC-UI-v1.md` | UI 设计原则、组件状态、技术选型基础判断 |
| `SPEC-UI-replica.md` | Pi 界面一比一线框、元素对照表、配色令牌、布局降级、代码映射 |
| `SPEC-CLI-v2.md` / `SPEC-CLI-v3.md` | 早期 CLI / Magpie / exe 阶段规格（历史基线） |
| `REVIEW-v1.md` ~ `REVIEW-v6.md` | 历轮离线评审记录 |

> （注：部分内容由豆包 AI 生成）