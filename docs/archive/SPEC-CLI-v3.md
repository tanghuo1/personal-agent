# 私人助理 Agent 规格 v3：CLI 外观、Magpie 用量接入、Windows exe 打包

承接文档：`AGENT_SPEC.md`、`SPEC-CLI-v2.md`、`REVIEW-v1.md`～`REVIEW-v4.md`。
基线：GitHub 仓库 `tanghuo1/personal-agent`，HEAD `2b883b2`；离线 69 个单测通过，编译、离线 E2E、故障注入、干跑全部 OK。
本文把已讨论确定的三块工作整理为阶段 F（界面外观）、阶段 G（Magpie 接入与用量）、阶段 H（exe 打包），可直接交执行 Agent。

## 1. 目标与边界

### 1.1 目标
- CLI 外观对标 Pi：启动品牌页、分区欢迎面板、独立底部状态栏；控制台不再被 INFO 日志刷屏。
- Magpie 侧：调用方可识别统计；CLI 能读取网关用量并展示 token；预留在 Magpie 界面选择本 Agent 模型的对接路径。
- 交付形态：开发期保持 `pip install -e .`；分发用 Windows 独立 exe（onedir）。

### 1.2 非目标（本阶段不做）
- 不做网页界面、多 Agent 编排、定时任务、向量记忆。
- 不打包 Magpie 网关本体；exe 只连接本机 `127.0.0.1:3425`。
- 不在本阶段实现专用业务工具与完整个人画像；沿用 v2 已有工具注册表。

### 1.3 关键约束
- Magpie 本机网关：`http://127.0.0.1:3425/v1`，HTTP 明文，禁用 HTTPS；本机不校验 Key。
- 本机地址（127.0.0.1 / localhost / ::1）必须绕过系统代理；HTTP 客户端 `trust_env=False`。
- 模型解析优先级：会话 `active_model` → `DEFAULT_MODEL` → `AGENT_MODEL`。
- 会话内 `/model` 切换只作用于当前进程；持久化模型写入配置文件，启动时重读。

## 2. 现状基线与遗留映射

### 2.1 已落地（v2 / REVIEW-v4 已验证）
- CLI：REPL + 一次性模式、7 个斜杠命令、状态栏、工具结果摘要、调试 JSON 默认关闭。
- Provider：模型三级回退、字段归一化、本地代理绕过、可读网关异常。
- 内核：companion 人设提示注入、工具 schema 分发前校验、文件安全根、历史裁剪、批次工具上限截断、称呼正则分层。
- 打包元数据：`pyproject.toml` console script `personal-agent = "main:main"`；依赖与 `requirements.txt` 一致。

### 2.2 REVIEW-v4 遗留项（本阶段一并消化）

| 编号 | 问题 | 处理阶段 |
| --- | --- | --- |
| P2-1 | `list_models` 请求未带鉴权头；远程需鉴权网关会 401 | G1 |
| P2-2 | provider 本地地址判定、连接拒绝、命令分发测试覆盖不足 | G1 / 随各阶段补测试 |
| P2-3 | 阶段 A/B 验收文档仍是合并前旧口径 | 文档回填，不阻塞功能 |
| P2-4 | 只配 Magpie、未填 `DEFAULT_MODEL` 时入口误判未配置、进不了 REPL | G1 前先修入口判断 |
| P3-5 | `Settings.is_configured` 与 CLI `_is_configured` 双轨判断 | 统一判断规则或删旧属性 |
| P3-6 | 缓存 httpx.Client 未显式关闭 | 后续健壮性收尾 |
| P3-7 | openai SDK 锁版本与实测 3.60.0 存在漂移，待在线确认 | 在线联调时核对 |
| P3-8 | `active_model` 模块级全局持有；单进程无问题，多会话再上移 CLI 层 | 设计备注 |
| P3-9 | 测试快照名单写 `MAGPIE_DEFAULT_MODEL`，实现读 `DEFAULT_MODEL` | 命名对齐 |
| P3-10 | README 工具章节重复 | 文档合并 |
| P3-11 | `config.CONFIG_HELP` 仍是旧 OpenAI Key 口径 | 文案统一到 CLI 层 |
| P3-12 | 示例工具 `echo_params` 仍下发给模型 schema | 正式版前标记隐藏或排除 |

## 3. 总体模块改动

| 模块 | 改动 |
| --- | --- |
| `cli/app.py` | 启动流程接入 splash；日志分流后的控制台循环；配置判断修正（P2-4） |
| `cli/render.py` | 现有 ANSI 逐步替换为 Rich 组件；保留 `NO_COLOR`/`COLOR` 开关与纯文本降级 |
| `cli/commands.py` | 新增 `/usage`、`/config`；保留现有命令与降级提示 |
| `agent/provider.py` | 列表请求带鉴权头；调用方标识；模型配置读写契约 |
| `agent/llm.py` | 客户端复用与生命周期；用量字段透传到上层 |
| `agent/config.py` | 新增/对齐配置字段；统一配置判断；去除旧帮助文案残留 |
| `requirements.txt` / `pyproject.toml` | 新增 `rich`；依赖保持两处一致 |
| 打包脚本（新增 `scripts/build_exe.py` 或 PyInstaller spec） | onedir 打包、隐藏导入、外置数据目录、打包后回归 |
| Magpie 插件/适配器（独立 JS，见第 6 节） | 模型选择对接；非 Python 内核代码 |

## 4. 阶段 F：CLI 外观对标 Pi

### 4.1 F1 日志分流（最先做，清爽度提升最大）
现状：根日志器控制台 + 文件双输出，INFO 直接打印到控制台，对话界面被时间戳、模块名日志占据。

要求：
- INFO 及以下只写 `data/agent.log`；控制台只输出 WARNING 以上、工具摘要、回复文本和可读错误。
- 日志格式、脱敏规则（不记录完整 Key、完整消息正文）沿用现有 `logging_setup.py`。
- `PERSONAL_AGENT_DEBUG=1` 时可在控制台显示调试细节，默认关闭。
- 控制台异常不得打印未捕获堆栈；错误以单行可读提示展示。

验收：
- 正常一轮对话，控制台只出现：状态栏（或 splash）、工具摘要、回复。
- `data/agent.log` 内完整保留 INFO 记录。
- 关闭颜色后输出不含 ANSI 转义。

### 4.2 F2 启动品牌页（splash）
进入 REPL 前输出一次启动页：
- ASCII logo（命令名未定前先用占位图形；定名后替换）。
- 标语：随和陪伴型私人助理，工作干脆、闲聊放松。
- 关键信息行：当前模型、工作目录、待办数。
- 命令速览：`/help`、`/models`、`/model`、`/usage`、`/todos`、`/memory`、`/clear`、`/exit`。

约束：
- 一次性模式（`personal-agent "..."`）不打印 splash，只处理输入。
- splash 内容可被 `NO_COLOR` 关闭颜色；终端宽度过窄时自动精简为两行。
- logo 与文案不写入任何 Key、网关鉴权信息。

### 4.3 F3 欢迎与命令面板
在 splash 之下用面板分区展示（Rich Panel/Table）：
- 左区/主区：当前会话状态（模型、目录、待办数、本轮轮次）。
- 命令区：命令名 + 用途，与 `/help` 同源，避免两处文案分叉。
- 未连接网关或模型未解析时，面板显示可读提示，不抛堆栈。

### 4.4 F4 底部状态栏
每轮输入前显示一行 footer，字段顺序固定：
1. 助理标识（占位名称）
2. 当前模型
3. 工作目录（可选附加 git 分支名；git 不可用时省略分支，不报错）
4. 待办 pending 条数
5. 本轮/会话 token（网关 usage 返回后显示；无返回则省略）

要求：
- 状态栏走现有 `render_status_bar` 扩展；颜色开关沿用 `NO_COLOR`/`COLOR`。
- token 只展示用量数字；成本仅在网关返回费用字段时显示。
- 一次性模式 footer 可省略，回复正文正常输出。

### 4.5 F5 配置展示与首启向导
- 新增 `/config`：展示网关地址（Key 掩码）、当前模型、默认模型、日志级别、数据目录、历史条数上限；敏感值不全文展示。
- 首启检测：`.env` 不存在或缺少 `MAGPIE_BASE_URL`/`DEFAULT_MODEL` 时，引导生成默认配置；不强制交互向导，命令行参数与环境变量优先。
- 配置变更只写持久化文件；进程内会话模型仍由 `/model` 临时覆盖。

## 5. 阶段 G：Magpie 接入与用量监控

### 5.1 G1 调用方标识与鉴权头
现状：`provider.list_models()` 的 `client.get(url)` 未带 Authorization；调用方未按 Agent 标识归类。

要求：
- 模型列表请求携带 `Authorization: Bearer <magpie_api_key>`；本机占位 Key 不影响免 Key 网关。
- 调用方标识使用 `magpie-personal-agent` 作为 Bearer Key（可由配置 `MAGPIE_CALLER_ID` 覆盖），使 Magpie 用量页按本 Agent 归类，而不是归到 SDK User-Agent 名下。
- 入口配置判断修正（P2-4）：网关 `base_url` + `api_key` 齐备即允许进入 REPL，模型解析推迟到首轮对话；或在 README/退出提示明确必须填 `DEFAULT_MODEL`。两种方案二选一，与规格 4.3 模型回退保持一致。
- 补测试：本地地址四种形态判定、连接拒绝转 `GatewayUnavailableError`、请求头携带 Bearer、命令分发输出与状态变更。

### 5.2 G2 `/usage` 用量命令与数据契约
新增命令 `/usage`，读取本机网关：
- `GET /v1/magpie/usage`：汇总统计（请求次数、prompt/completion/cached tokens、缓存命中、费用；费用字段缺失则不显示成本）。
- `GET /v1/magpie/usage/requests`：逐条请求记录，含 session、模型、token 明细；CLI 可按当前会话或时间范围过滤。

CLI 展示要求：
- 汇总优先：模型、请求次数、输入 token、输出 token、缓存 token；费用可选。
- 网关不可达、接口报错时返回可读中文提示，不中断 REPL。
- 不展示其他应用的私有请求；只读本 Agent 标识对应的记录（网关侧限额由 Magpie Key 策略控制）。
- 用量字段映射以网关实际返回为准；`prompt_tokens`/`completion_tokens`/`cached_tokens` 等缺失字段降级为省略，不编造数字。

### 5.3 G3 Magpie 界面模型选择对接
目标：在 Magpie 的 Agent 列表里出现本私人助理，选中模型后切换；对应配置写入 CLI 持久化文件。

两条实现路径，按 Magpie 版本能力选择：

**路径 A：Magpie 源码适配器（官方稳妥路径）**
- 在 Magpie 源码 `internal/agent` 增加适配器文件，检测本 CLI 配置文件；模型字段提供 Get/Set。
- Magpie 选中模型后写入模型 id；断开（Unwire）时还原 CLI 原始配置。
- 需要适配：CLI 配置文件路径、模型字段、进程重启后生效策略、Agent UA 标识、图标资源。

**路径 B：插件 Agent 声明文件（轻量路径）**
- 插件包内 `*.agent.js`（或 `package.json` 的 `magpie.agent` 字段）声明 CLI 配置文件路径与模型字段读写。
- Magpie 切换模型时改写该配置文件；CLI 启动时重读。
- 若当前 Magpie 插件宿主不开放 Agent 行注册，退回路径 A；不得假设插件一定能在 Agents 页面新增一行。

CLI 侧配置契约：
- 持久化模型优先 `.env` 的 `DEFAULT_MODEL`；无 `.env` 时可退化到 `data/config.json` 的 `default_model`。
- 启动时读取持久化模型；`/model` 会话覆盖不回写配置文件。
- Magpie 侧不直接写 CLI 进程内存；切换生效节点为 CLI 重启或下一轮启动。
- UA/调用方标识与 G1 保持一致，保证用量和模型选择归属同一个 Agent。

### 5.4 G4 可选：模型别名中间件
仅当需要逻辑模型名（如 `fast`、`balanced`）映射到上游真实模型时，再写 Magpie 中间件：
- `onRequest(body, ctx)`：读取 `body.model`，按选项映射到上游模型 id 后返回 body。
- 约束：中间件沙盒无定时器、无 fetch；不承载用量统计、不做 Agent 注册。
- 无别名需求时本项不实现。

## 6. 阶段 H：Windows exe 独立打包

### 6.1 打包方式
- 工具：PyInstaller 优先；Nuitka 备选。
- 形态：onedir（目录分发，启动快）为主；onefile 仅作备选（每次启动解压临时目录，偏慢）。
- 入口保留控制台窗口；CLI 是终端应用，不使用无控制台打包。
- 开发期继续 `python -m pip install -e .`；exe 只用于分发给非开发环境。

### 6.2 依赖与隐藏导入
打包需覆盖并在回归中验证：
- `openai`、`httpx`、`python-dotenv`、`langgraph` 及各自子模块；PyInstaller hook 不足时手动列 hidden-imports。
- Rich（阶段 F 新增）。
- 数据文件外置：`.env`、记忆 JSON、日志不打进只读 exe；放 exe 同目录或 `%APPDATA%/personal-agent/`，首启自动生成默认 `.env`。
- Magpie 网关本体不打包；exe 只连接 `127.0.0.1:3425`，网关未启动时给出可读提示。

### 6.3 打包后回归清单
在 Windows 打包产物上依次验证：
1. `personal-agent.exe --help` / `--version` 正常。
2. 一次性模式：`personal-agent.exe "你好"` 能完成请求并退出。
3. `/models` 拉取网关模型列表；`/model <id>` 切换会话模型。
4. `/usage` 读取用量汇总；网关离线时提示可读、不崩溃。
5. 记忆读写、待办增删在产物数据目录内正常。
6. 颜色关闭、日志只落文件、错误提示可读。

### 6.4 平台与体积约束
- exe 只能在 Windows 构建；macOS / Linux 需在对应系统各自打包，不跨平台生成二进制。
- 产物体积可能几十到上百 MB；可能被杀软误报，文档需说明。
- 打包脚本读取项目 `pyproject.toml` 依赖；不得在脚本里硬编码与 requirements 不一致的版本。

## 7. 配置与环境变量契约

| 变量 / 字段 | 位置 | 说明 |
| --- | --- | --- |
| `MAGPIE_BASE_URL` | `.env` / 环境变量 | 本机网关地址，默认 `http://127.0.0.1:3425/v1`，HTTP 明文 |
| `MAGPIE_API_KEY` | `.env` / 环境变量 | 占位 Key；本机不校验；同时作为调用方 Bearer |
| `MAGPIE_CALLER_ID` | 配置 | 用量页 Agent 标识，默认 `personal-agent` |
| `DEFAULT_MODEL` | `.env` | 持久化默认模型；Magpie 模型选择写入此值 |
| `AGENT_MODEL` | `.env` | 兼容回退模型名 |
| `DATA_DIR` | 环境变量 | 记忆、日志、配置 JSON 目录；exe 产物下默认外置 |
| `LOG_LEVEL` | 环境变量 | 日志级别；控制台仅 WARNING 以上展示 |
| `PERSONAL_AGENT_DEBUG` | 环境变量 | 调试输出开关，默认 0 |

## 8. 验收标准

### 8.1 离线回归（不连真实 Magpie）
```bash
python -m compileall -q agent tools cli scripts tests main.py
python -m unittest discover -s tests -v
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
```
- 编译通过；单测全绿；干跑、E2E、故障注入退出 0。
- 新增覆盖：鉴权头、调用方标识、用量命令容错、配置判断网关场景、splash/状态栏纯文本降级。

### 8.2 在线联调（本机 Magpie 已启动）
```bash
python -m pip install -e .
personal-agent /models
personal-agent /model <模型名>
personal-agent /usage
personal-agent "你好"
```
- `/models` 返回真实模型目录；`/model` 切换后下一轮使用新模型名。
- 用量页按 `personal-agent`（或配置的 caller id）归类；`/usage` 展示 token 汇总与逐条记录。
- Magpie 关闭时 CLI 提示网关不可用，不抛堆栈、不退出 REPL（一次性模式返回退出码 1）。
- 模型选择对接（路径 A/B）：Magpie 选中模型后，CLI 重启读取到新的持久化模型 id。

## 9. 待确认事项
1. CLI 最终命令名与 Agent 展示名（当前占位 `personal-agent`；定名后替换 ASCII logo、pyproject script、README）。
2. 当前 Magpie 版本插件宿主是否开放 Agent 行注册；决定走路径 A 还是 B。
3. `GET /v1/models` 真实返回字段是否含嵌套 `model.id` 等结构；provider 归一化按需补充。
4. openai SDK 在线兼容版本：按锁安装 2.x 复测，或确认 3.x 兼容后放宽约束。
5. 持久化配置是否采用 `data/config.json` 作为 `.env` 退化方案；需确定字段读写与原子写入规则。
6. git 分支状态栏是否需要；git 不可用时的降级文案。

## 10. 建议执行顺序
1. P2-4 入口配置判断修正；G1 鉴权头与调用方标识；补齐 provider/命令测试。
2. F1 日志分流 → F2 splash → F3 命令面板 → F4 状态栏 → F5 `/config`。
3. G2 `/usage` 用量命令与数据容错。
4. G3 Magpie Agent 适配器/声明文件对接模型选择；G4 别名中间件按需再做。
5. H1–H3 PyInstaller onedir 打包脚本、外置数据目录、打包产物回归。
6. 离线全绿后接真实 Magpie 完成第 8.2 节在线联调。

> （注：部分内容由豆包 AI 生成）