# 私人助理 Agent — CLI 形态与 Magpie 网关规格说明书（v2）

> 本文档承接 `AGENT_SPEC.md` 与 `REVIEW-v1.md`。第一版底座（LangGraph 内核、工具注册表、JSON 记忆、错误兜底）已完成；本规格定义下一版的 CLI 交互、模型/网关切换、随和陪伴人设、可安装命令打包，以及分阶段验收。执行 Agent 必须先通读现有源码，再按本规格实现；不得跳阶段做网页界面、多 Agent、定时任务或向量记忆。

## 1. 文档目的与范围

### 1.1 目标
- 把现有命令行脚本升级为**可安装、可交互、风格统一**的 CLI 助理，体验参考 Claude Code，同时吸收 OpenCode、Cursor CLI、Codex CLI 的可取特点。
- 通过 **Magpie 本机模型网关**接入模型；CLI 内拉取模型列表并自由切换当前会话模型。
- 落地**随和陪伴型**人设：语气自然、像熟人，工作时干脆，闲聊时放松。
- 保持工具层可插拔；专用工具扩展与个人画像后置，不在本版强行铺开。

### 1.2 非目标（本版明确不做）
- 不做图形界面、网页聊天面板、消息平台机器人。
- 不做多 Agent 编排、定时任务、技能自沉淀、向量数据库/RAG。
- 不接入本地大模型；模型全部走网关 OpenAI 兼容接口。
- 不把密钥或记忆数据提交到版本库。

### 1.3 技术基线
- Python 3.11+；LangGraph 状态图；OpenAI 兼容 `chat.completions`。
- 现有源码位于 `agent/`、`tools/`、`tests/`、`scripts/`；现有记忆为本地 JSON。
- 第一版评审遗留问题见第 9 章，必须在阶段 E 修复。

## 2. 总体架构

### 2.1 模块划分（建议目录）
```
personal-agent/
├── main.py                  # 薄入口：转发到 cli.app
├── cli/
│   ├── __init__.py
│   ├── app.py               # 交互循环、一次性命令模式、命令分发入口
│   ├── commands.py          # 斜杠命令具体处理（/help /models /model /todos /memory /clear /exit）
│   └── render.py            # 状态栏、工具结果、回复文本格式化、颜色开关
├── agent/
│   ├── config.py            # 集中配置与环境变量读取
│   ├── provider.py          # Magpie 网关配置、模型列表拉取、当前模型解析（新增）
│   ├── llm.py               # OpenAI 兼容客户端（保持异常兜底）
│   ├── graph.py             # LangGraph 内核节点与工具调度
│   ├── state.py             # 会话/图状态字段
│   ├── logging_setup.py     # 日志初始化
│   └── memory/              # preferences / todos / history / paths
├── tools/                   # 注册表 + 各工具函数
├── tests/
├── scripts/
├── pyproject.toml           # 可安装命令打包定义（新增）
├── requirements.txt
├── README.md
└── .env.example
```

### 2.2 依赖方向（单向，禁止反向引用）
```
cli.app → agent.graph → agent.llm
                     → agent.memory
                     → tools/
agent.provider 只服务 config 与 llm；不依赖 graph / memory / tools
tools/ 只依赖 agent.memory 与 tools 公共辅助；不直接调用模型或图
```
- `llm.py` 不得导入 `graph`、`memory`、`tools`。
- `tools/` 不得导入 `llm`、`graph`。
- CLI 层只负责收发、格式化和命令分发；业务逻辑留在内核与工具层。

### 2.3 运行时数据流（一轮对话）
1. CLI 读取输入；若是斜杠命令，交 `commands.py` 处理；否则进入内核。
2. 内核加载偏好、待办、最近历史，组装状态；状态含当前会话模型 `active_model`。
3. 模型节点调用网关；模型名优先用 `active_model`，缺省回退配置默认模型。
4. 若返回工具调用：注册表解析 handler → 校验参数 → 执行工具 → 结果回传模型 → 生成自然语言回复。
5. 回复写入历史；CLI 按 `render.py` 格式化后展示。

## 3. CLI 交互规格

### 3.1 启动模式
#### 3.1.1 交互模式
- 命令：`personal-agent`（命令名最终可改；见 8.1）。
- 进入 REPL：读取输入 → 空输入跳过 → 斜杠命令分发 → 普通文本进入内核 → 打印回复 → 继续等待。
- 退出命令：`/exit`、`exit`、`quit`、`退出`；`Ctrl+D`、`Ctrl+C` 也能退出，退出提示友好。

#### 3.1.2 一次性命令模式（非交互）
- 命令：`personal-agent "需要处理的内容"`。
- 行为：调用内核处理单条输入，打印最终回复后退出；不进入循环。
- 退出码：成功 `0`；处理失败 `1`，并输出可读错误提示。
- 无 API/网关配置时：打印配置说明后正常退出，不发起请求。

### 3.2 状态栏
每轮对话前显示一行状态栏，字段：
- 助理显示名（占位“私人助理”，后续可改）
- 当前模型名
- 当前工作目录
- 待办条目数（pending 数量）

示例格式（文字布局，颜色见 3.5）：
```
🤖 私人助理 | 模型: gpt-4o-mini | 目录: /home/user/personal-agent | 待办: 3
```
状态栏数据来自：当前模型解析结果、`Path.cwd()`、记忆层待办计数；不读取密钥。

### 3.3 斜杠命令清单
| 命令 | 行为 |
| --- | --- |
| `/help` | 列出全部斜杠命令及说明 |
| `/models` | 从网关拉取并列出可用模型 id；刷新列表 |
| `/model [模型名]` | 不带参数显示当前模型；带参数切换当前会话模型 |
| `/todos` | 读取并列出待办条目（id、内容、状态） |
| `/memory` | 展示当前偏好（称呼、人设、语气）与记忆文件条目计数 |
| `/clear` | 清空**当前会话**上下文；不删除已持久化的历史 JSON |
| `/exit` | 退出 CLI |

命令解析规则：
- 命令名小写匹配；参数为命令后的剩余文本，去除首尾空白。
- 未知命令返回可读提示：“未识别的命令，输入 /help 查看列表。”
- `/model` 切换只影响当前进程会话；不写配置文件（持久化默认模型走配置）。

### 3.4 输入与输出
- 普通文本：原样传入内核，不做关键词路由判断（工具选择由模型 function calling 决定）。
- 工具调用展示：调用前显示工具名；完成后展示结构化摘要，默认不暴露完整原始 JSON。
- 工具结果只渲染关键业务字段；原始 JSON 仅在调试开关开启时输出。
- 错误提示友好可读；单轮异常不得中断 CLI 循环。

### 3.5 颜色与可读性
- 基础颜色可选开启；环境变量 `NO_COLOR=1` 或配置 `color=false` 时关闭全部颜色。
- 不依赖重型终端 UI 框架；优先标准输出 + 可选 ANSI 颜色。
- 输出文本使用简体中文；保留结论先行、必要分点的排版。

### 3.6 CLI 层模块职责
- `cli/app.py`：程序入口、循环、一次性模式、异常捕获、调用内核 `run_agent`。
- `cli/commands.py`：每个斜杠命令一个处理函数；读写记忆或模型状态均通过内核/记忆模块，不直接操作 JSON 文件。
- `cli/render.py`：状态栏、工具结果摘要、回复格式化、颜色开关判断。

## 4. 模型与 Magpie 网关规格

### 4.1 网关实况（已确认）
- Base URL：`http://127.0.0.1:3425/v1`（根地址 `http://127.0.0.1:3425` 也可，客户端可补 `/v1`）。
- 协议：HTTP 明文；**不能强制 HTTPS**，否则可能报 `InvalidContentType` 类错误。
- 绑定：仅 `127.0.0.1`，本机客户端可连。
- 鉴权：本机不校验 Key；请求可不带 `Authorization`，或带占位 Bearer 字符串均可返回 200。
- 模型列表接口：`GET {base_url}/models`，按 OpenAI 兼容格式解析；字段不一致时在 provider 层归一化。

### 4.2 配置项（`.env.example` 需列出）
| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `MAGPIE_BASE_URL` | 否 | `http://127.0.0.1:3425/v1` | Magpie 网关地址 |
| `MAGPIE_API_KEY` | 否 | `magpie-local-placeholder` | 占位密钥；本机网关不校验 |
| `DEFAULT_MODEL` | 否 | 空 | 会话缺省模型；为空时回退 `AGENT_MODEL` |
| `AGENT_MODEL` | 否 | `gpt-4o-mini` | 兼容保留的默认模型名 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | 兼容旧配置；网关模式优先 Magpie 配置 |
| `OPENAI_API_KEY` | 否 | 空 | 兼容旧配置；网关占位可替代 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `3` | 单轮最大工具调用次数 |
| `REQUEST_TIMEOUT` | 否 | `30` | 模型请求超时（秒） |
| `DATA_DIR` | 否 | 项目根 `data/` | 记忆与日志目录 |
| `LOG_LEVEL` | 否 | `INFO` | 日志级别 |

### 4.3 Provider 模块职责（`agent/provider.py`）
建议函数签名：
```python
def get_gateway_settings() -> GatewaySettings: ...
def list_models() -> list[str]: ...
def get_active_model() -> str | None: ...
def set_active_model(model: str) -> None: ...
def resolve_model() -> str: ...
```
- `GatewaySettings`：不可变快照，含 `base_url`、`api_key`、`default_model`。
- `list_models()`：请求 `GET {base_url}/models`；解析 OpenAI 格式 `data: [{"id": "..."}]`；返回模型 id 列表。返回字段不符时做归一化（兼容 `name`、`model` 等常见字段）。
- `get_active_model()`：返回当前会话模型；未设置返回 `None`。
- `set_active_model(model)`：记录当前会话模型；去除首尾空白；空字符串拒绝。
- `resolve_model()`：解析最终模型名 → `active_model` → `DEFAULT_MODEL` → `AGENT_MODEL`；全部为空时给出可读配置错误。
- 网关未启动、连接失败、列表接口报错：抛出可识别的 Provider 异常，由 CLI/内核转成可读提示；不得崩溃循环。

### 4.4 模型切换流程
1. 用户输入 `/model <模型名>`，CLI 调用 `set_active_model`。
2. 下一轮模型请求使用新模型名；切换不重启进程、不重新加载记忆。
3. `/models` 拉取列表；列表失败时显示提示，并保留当前/默认模型可继续对话。
4. 模型名只发送给网关；本地不校验模型是否真实存在于上游（网关负责路由）；未知 id 可允许切换，但提示“该模型名未出现在当前列表中”。

### 4.5 本地代理与网络约束
- `127.0.0.1`、`localhost` 必须绕过系统代理；README 需写明代理绕过方式（如 `NO_PROXY=127.0.0.1,localhost`）。
- HTTP 客户端不得对本机网关强制 HTTPS；地址协议以配置为准。
- 网关离线时：CLI 提示“模型网关暂不可用”，不抛出未捕获堆栈。

### 4.6 与现有 llm 层衔接
- `llm.chat(...)` 已支持 `model` 参数；内核调用时传入 `provider.resolve_model()` 的结果。
- 客户端复用现有异常分类：鉴权失败、超时/网络、通用错误分别转可读消息。
- Provider 不直接构造 HTTP 业务逻辑以外的流程；列表解析失败隔离在 provider 内部。

## 5. 人设与语气规格（随和陪伴型）

### 5.1 人设定位
**基调**：随和、自然，像熟悉的人聊天；不端着，不堆砌客套。处理正事时干脆、给结论和步骤；日常对话放松，会接话、回应情绪，但不过度热情、不卖萌、不夸张感叹。

### 5.2 表达规则
- 句子偏短，结论先行；需要分点时分点。
- 称呼使用偏好中的名字；语气平和，不命令、不奉承。
- 不确定就如实说明，不编造，不强行附和。
- 提醒和建议点到为止，不反复说教。
- 工作协助与聊天陪伴分开：任务场景干脆，闲聊场景自然。

### 5.3 禁止项
- 不出现“作为 AI / 作为人工智能”类自我表述。
- 不用生硬模板腔、客服套话。
- 不夸张卖萌、不堆感叹号、不盲目夸赞。
- 不在无依据情况下附和用户观点。

### 5.4 偏好数据结构（`data/preferences.json`）
```json
{
  "name": "老大",
  "persona": "companion",
  "tone": "随和自然，像熟人聊天；工作时干脆，闲聊时放松",
  "reply_length": "concise",
  "structure": "conclusion-first",
  "extra": {}
}
```
- `persona` 固定标识 `companion`；后续可扩展其他人设。
- `tone`、`reply_length`、`structure` 注入系统提示；`extra` 保留自定义扩展字段。
- 偏好变更经记忆层持久化；重启后仍生效。

### 5.5 系统提示组装
现有 `_build_system_prompt` 扩展为包含：
1. 助理定位：私人助理，兼顾工作协助与聊天陪伴。
2. 称呼来源与称呼要求。
3. 人设段落（5.1）与表达规则（5.2）。
4. 回复结构偏好：结论先行、简洁分点。
5. 当前待办摘要（沿用现有逻辑）。
6. 额外偏好（`extra` 键值）。
提示词中不得写入 API Key、网关密钥或鉴权信息。

### 5.6 人设验收
- 普通闲聊与任务对话均符合 5.2 表达规则，无 5.3 禁止项。
- 修改偏好（称呼、语气、长度）后，后续回复体现变化；重启后保留。
- 工具结果展示克制，不把内部 JSON 直接抛给用户。

## 6. 工具层衔接（阶段 D 扩展，本版先保稳定）

### 6.1 现有工具保留
- `summarize_items`：汇总文本 → 主题、要点、跟进项、条目数。
- `list_todos` / `complete_todo`：待办列出与完成。
- `read_text_file`：项目目录内文本读取，拒绝路径穿越。
- 示例 `echo_params` 仅用于注册表插拔验证。

### 6.2 注册表规则不变
- 新工具在 `tools/registry.py` 登记 `ToolSpec`（name、description、parameters、handler）；内核节点不改。
- 工具返回统一结构：`{"ok": bool, "data": dict, "message": str}`。
- 工具函数只接收 `params: dict`；参数校验在分发前与工具内部双重保障。

### 6.3 阶段 D 候选扩展（不阻塞 A–C）
- 汇总增强：多文本/链接条目 → 结论、待跟进、责任人/后续动作（按需）。
- 本地笔记条目：可检索备忘（后置到个人画像阶段再细化）。
- 网页/链接摘要：待网络抓取依赖评估后再加入注册表。

## 7. 会话状态扩展（`agent/state.py`）
在现有 `messages`、`preferences`、`todos`、`history`、`user_input`、`pending_tool_calls`、`tool_results`、`error`、`reply` 基础上增加：
```python
active_model: str  # 当前会话模型；空则由 provider.resolve_model() 回退默认
```
- 状态字段保持可选（`total=False`）；节点返回局部更新即可。
- `active_model` 不写入持久化历史；默认模型来自配置。

## 8. 打包与安装规格

### 8.1 命令名
- 占位命令名：`personal-agent`；用户后续确定名字后，只改 `pyproject.toml` 的 console script 与 README 说明。
- 入口模块建议：`main.py` 提供 `main()`，转发到 `cli.app.run()`。

### 8.2 `pyproject.toml` 要点
```toml
[project]
name = "personal-agent-cli"
version = "0.1.0"
description = "Personal CLI assistant with Magpie gateway model switching"
requires-python = ">=3.11"
dependencies = [
  "openai>=1.40,<3.0",
  "langgraph>=0.2,<2.0",
  "python-dotenv>=1.0,<2.0",
]

[project.scripts]
personal-agent = "main:main"
```
- 依赖与 `requirements.txt` 保持一致；新增第三方库必须同时登记两处并说明用途。
- 开发模式安装：`pip install -e .`；安装后终端直接执行 `personal-agent`。
- 代码改动后重新 `pip install -e .` 即可生效；无需手动定位脚本路径。

### 8.3 目录与入口兼容
- 现有 `main.py` 保留为薄入口；CLI 循环放在 `cli/app.py`。
- 一次性模式与交互模式共用同一个 `run_agent` 内核入口；CLI 不复制模型调用或记忆逻辑。

## 9. 第一版评审遗留修复（纳入阶段 E，对应 `REVIEW-v1.md`）

| 编号 | 问题 | 修复要求 |
| --- | --- | --- |
| P1-1 | 文件工具安全根使用 `Path.cwd()`，可能随启动目录漂移 | 根目录改为 `config.PROJECT_ROOT` 派生的固定项目根；`cwd()` 仅作兜底 |
| P1-2 | 分发前缺少 Schema 参数校验 | 注册表参数 schema 在工具分发前校验：必填存在、基础类型匹配、枚举合法；不合法返回 `ok: false` 结构化错误，不进入 handler |
| P1-3 | `save_note` 与 `add_todo` 功能重叠，重复写待办 | 合并为一条待办工具路径；若保留两个入口，必须在描述中明确分工，禁止重复写同一记录 |
| P2-4 | 历史 JSON 只增不减 | 历史文件设条数上限；追加时裁剪最旧记录；超限日志记录 |
| P2-5 | 配置模块存在两套快照，模块级变量基本为死代码 | 删除模块级快照；统一通过 `get_settings()` 读取，避免配置不一致 |
| P2-6 | 单批多工具调用可能超出 `TOOL_CALL_LIMIT` | 进入 `tool_node` 循环前先按上限截断待执行列表 |
| P2-7 | 称呼正则可能误触发非称呼语境 | 仅在明确称呼语境下更新称呼；弱匹配不覆盖已有称呼偏好 |

## 10. 分阶段任务与验收

### 阶段 A：CLI 基础形态 + 可安装命令
**任务**
1. 新增 `cli/` 包：`app.py` 循环、`commands.py` 命令、`render.py` 格式化。
2. 交互模式 + 一次性命令模式；状态栏展示模型、目录、待办数。
3. 斜杠命令：`/help`、`/todos`、`/memory`、`/clear`、`/exit`（`/models`、`/model` 属阶段 B 占位命令框架）。
4. `pyproject.toml` 定义 console script；开发模式可安装。
5. 无配置/网关时友好提示退出；单轮异常不中断循环。

**验收标准**
- `personal-agent` 进入交互循环；`personal-agent "你好"` 一次性输出回复并退出，退出码 0。
- `/help` 列出全部命令；`/todos` 读取待办；`/memory` 展示偏好与计数；`/clear` 仅清会话上下文；`/exit` 退出。
- 状态栏字段正确；颜色可通过 `NO_COLOR` 关闭。
- `pip install -e .` 后命令可直接运行；编译与现有单测通过。

### 阶段 B：Magpie 网关 + 模型列表与切换
**任务**
1. 新增 `agent/provider.py`：网关配置、模型列表拉取、当前模型解析与切换。
2. `/models` 拉取并展示模型 id；`/model [name]` 切换会话模型。
3. 模型解析优先级：`active_model` → `DEFAULT_MODEL` → `AGENT_MODEL`。
4. 网关离线/列表失败容错：提示可读，回退默认模型，不崩溃。
5. README 写明本地代理绕过（`127.0.0.1`、`localhost`）与 HTTP 明文约束。

**验收标准**
- 网关可用时，`/models` 返回模型列表；`/model <id>` 后下一轮请求使用新模型名。
- 列表接口失败时不崩溃；界面给出网关不可用提示。
- 本地地址绕过代理；不对本机地址强制 HTTPS。
- Provider 异常被转成可读中文提示，无未捕获堆栈。

### 阶段 C：陪伴人设落地 + 输出打磨
**任务**
1. 偏好结构加入 `persona`、`reply_length`、`structure`；系统提示注入人设段落与表达规则。
2. 工具结果摘要渲染：默认隐藏原始 JSON；仅展示业务关键字段。
3. 偏好变更持久化；重启后语气与称呼保留。

**验收标准**
- 闲聊与任务回复符合随和陪伴规则；无禁止项表述。
- 工具输出可读，不直接暴露内部 JSON（调试开关除外）。
- 修改偏好后后续回复体现变化；重启不丢失。

### 阶段 D：工具扩展（按需，不阻塞 A–C）
**任务**
1. 新工具只在注册表登记；内核节点不改。
2. 候选：汇总增强、可检索备忘、链接摘要（依赖评估后加入）。
3. 工具参数校验与统一返回结构保持一致。

**验收标准**
- 新增工具可被模型调用；参数错误返回 `ok: false`；异常不中断循环。
- 注册表 schema 与 handler 查询行为不变。

### 阶段 E：稳定性与评审遗留修复
**任务**
1. 完成第 9 章 P1-1 至 P2-7 修复。
2. 补充对应单测：文件根目录、分发前校验、历史裁剪、模型切换、命令解析。
3. 日志覆盖模型请求、工具执行、记忆读写、Provider 异常。

**验收标准**
- 阶段 A–D 既有测试全部通过；新增测试覆盖修复点。
- 配置读取统一走 `get_settings()`；无模块级死快照。
- 历史文件受限裁剪；工具调用上限在批次入口截断；称呼更新不误覆盖。

## 11. 复验命令（每阶段结束执行）
```bash
python -m compileall -q agent tools cli scripts tests main.py
python -m unittest discover -s tests -v
python scripts/e2e_offline.py
python scripts/fault_injection.py
```
打包安装验证：
```bash
pip install -e .
personal-agent "一次性模式测试"
```

## 12. 风险与待确认项
1. **Magpie `/v1/models` 返回格式**：若与 OpenAI `data[].id` 不一致，provider 层加字段归一化；需一份真实返回样例确认。
2. **上游模型名清单**：以网关列表为准；CLI 允许手动输入未列出的模型名，但给出提示。
3. **网关离线场景**：当前规格为提示 + 不崩溃；是否支持离线纯本地记忆对话，后续再定。
4. **会话持久化**：本版 `active_model` 仅当前会话；跨会话保存默认模型走配置，不单独存会话状态。
5. **命令名**：占位 `personal-agent`；最终名称确定后修改 console script 与 README。

## 13. 交付清单
1. `cli/` 包与更新后的 `main.py`、`agent/provider.py`、`agent/config.py`、`agent/state.py`、`agent/graph.py`。
2. 更新后的 `tools/registry.py` 与工具函数（含阶段 E 修复）。
3. `pyproject.toml`、`requirements.txt`、`.env.example`、`README.md`。
4. 新增/扩展测试：命令解析、模型切换、Provider 容错、人设偏好持久化、评审修复项回归。
5. 阶段验收说明：对照第 10 章各阶段标准，写明通过情况、未实现项与原因；离线 mock 测试不等于真实网关联调。

> （注：部分内容由豆包 AI 生成）