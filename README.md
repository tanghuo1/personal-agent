# 私人助理 Agent

运行于本机命令行的私人助理，使用 LangGraph 编排对话与工具，并通过 OpenAI 兼容 `chat.completions` API 连接云端模型。偏好、待办与对话历史以 UTF-8 JSON 文件保存在本地 `data/` 目录。

## 功能

- 命令行 REPL，支持自然对话和 OpenAI function calling 工具流程。
- 汇总文本、保存笔记／待办、待办管理、读取项目内文本文件。
- 将偏好、待办和最近对话作为本地记忆持久化；JSON 文件损坏时降级。
- 没有 API Key 时入口显示配置提示并退出；本地工具与离线测试无需真实 Key。

## 目录结构

```text
.
├── agent/
│   ├── config.py           # 环境配置与默认值
│   ├── graph.py            # LangGraph 对话、function calling 与工具调度
│   ├── llm.py              # OpenAI 兼容 API
│   ├── logging_setup.py    # 文件与控制台日志
│   ├── state.py            # 图状态类型
│   └── memory/             # 偏好、待办、历史与路径
│       ├── __init__.py     # 兼容导出既有记忆 API
│       ├── paths.py        # JSON 文件路径
│       ├── preferences.py  # 偏好读写
│       ├── todos.py        # 待办读写
│       └── history.py      # 对话历史读写
├── data/                   # preferences.json、todos.json、history.json、agent.log
├── docs/
│   ├── acceptance-phase1.md
│   ├── acceptance-phase2.md
│   ├── acceptance-phase3.md
│   └── acceptance-phase4.md
├── scripts/
│   ├── dry_run.py          # 本地汇总与笔记干跑
│   ├── e2e_offline.py      # 模拟模型回复的图端到端测试
│   └── fault_injection.py  # 工具、记忆与模型故障注入
├── tests/                  # 标准库 unittest 验收套件
├── tools/
│   ├── __init__.py         # 统一工具返回结构和校验
│   ├── registry.py         # 工具 schema 与 handler 注册表
│   ├── example_tool.py     # echo_params 示例工具
│   ├── summarize.py
│   ├── notes.py
│   ├── todo_tools.py
│   └── file_reader.py
├── main.py
├── requirements.txt
└── .env.example
```

记忆模块位于 `agent/memory/` 包，按偏好、待办、历史和路径拆分。包的 `__init__.py` 重新导出公共 API，例如 `load_preferences()`、`save_preferences()`、`load_todos()`、`save_todos()`、`add_todo()`、`load_history(limit)` 与 `append_history(entry)`，调用方不需要依赖内部拆分文件。

## 安装

需要 Python 3.11 或更高版本。在项目根目录运行：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

macOS 或 Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env` 并设置有效的 `OPENAI_API_KEY`。不要将真实密钥写入 `.env.example` 或提交到版本库。

## 配置

| 环境变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `OPENAI_API_KEY` | 是 | 无 | 模型接口密钥 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | OpenAI 兼容网关地址 |
| `AGENT_MODEL` | 否 | `gpt-4o-mini` | 调用的模型名 |
| `AGENT_TEMPERATURE` | 否 | `0.7` | 模型温度 |
| `AGENT_MAX_TOKENS` | 否 | `1024` | 单次回复最大 token 数 |
| `DATA_DIR` | 否 | 项目根目录 `data/` | 本地 JSON 与日志数据目录 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的最近历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `3` | 单轮最大工具调用次数 |
| `REQUEST_TIMEOUT` | 否 | `30` 秒 | 模型请求超时时间 |
| `LOG_LEVEL` | 否 | `INFO` | 日志级别：`DEBUG`、`INFO`、`WARNING` 或 `ERROR` |

配置表共 10 项：规格 4.1 的 8 项，加上 `DATA_DIR` 与 `LOG_LEVEL`。

## 运行

```powershell
python main.py
```

输入内容开始对话；输入 `exit`、`quit` 或 `退出` 结束。没有配置 Key 时，程序提示如何配置并正常退出。可在无 Key、无网络条件下运行本地工具干跑与端到端测试：

```powershell
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python -m unittest discover -s tests -v
python -m compileall -q agent tools scripts tests main.py
```

测试使用标准库 `unittest`，记忆验收以 `tempfile` 隔离 `DATA_DIR`，不会写入项目的 `data/`。

## Function Calling 与工具注册

模型请求附带 `tools/registry.py` 提供的 OpenAI tools schema。内核根据模型返回的 `tool_calls` 选择并执行工具，将工具结果以 `role: "tool"` 消息回传模型，再生成自然语言回复；坏 JSON、未知工具或无效参数走结构化错误结果。工具选择不再依赖关键词路由；`TOOL_CALL_LIMIT` 限制每轮执行次数，防止循环。

新增一个工具分两步完成：

1. 在 `tools/` 中实现 `handler(params: dict) -> dict`，校验输入并返回 `{ok, data, message}`。
2. 在 `tools/registry.py` 登记工具名、描述、JSON Schema 和 handler；schema 通过 `get_tool_schemas()` 暴露。正常新增无需为该工具修改图节点调度代码。

当前工具：

| 工具名 | 用途 | 参数 | 返回 |
| --- | --- | --- | --- |
| `summarize_items` | 汇总多条文本，返回主题、关键点、跟进项与条目数 | `{"items": [str, ...]}` | `{ok, data: {topic, key_points, follow_ups, count}, message}` |
| `save_note` | 保存笔记为本地待办 | `{"text": str}` | `{ok, data: todo, message}` |
| `add_todo` | 新增待办 | `{"text": str}` | `{ok, data: todo, message}` |
| `list_todos` | 列出全部待办或按状态筛选 | `{"status": "pending"|"done"}`，可省略 | `{ok, data: {todos, count}, message}` |
| `complete_todo` | 按 ID 完成待办 | `{"id": str}` | `{ok, data: todo, message}` |
| `read_text_file` | 读取项目根目录内文本；允许根内相对或绝对路径，拒绝 `../` 与目标根外路径，并截断超长内容 | `{"path": str}` | `{ok, data: {path, content, truncated, total_chars, max_chars}, message}` |
| `echo_params` | 示例工具，原样回显参数以验证注册表插拔 | 任意 JSON 对象 | `{ok, data: params, message}` |

## 验收记录

- [阶段 1 验收说明](docs/acceptance-phase1.md)
- [阶段 2 验收说明](docs/acceptance-phase2.md)
- [阶段 3 验收说明](docs/acceptance-phase3.md)

阶段 2 的注册表、Function Calling 和拆分记忆已由 `tests/test_registry.py`、`tests/test_function_calling.py` 与 `tests/test_memory.py` 验收通过；详细覆盖条件和证据见阶段 2 验收说明。

- [阶段 3 验收说明](docs/acceptance-phase3.md)
- [阶段 4 验收说明](docs/acceptance-phase4.md)

## 常见问题

- **提示缺少 API Key：** 在项目根目录的 `.env` 中设置 `OPENAI_API_KEY`。
- **请求超时或鉴权失败：** 检查 Key、`OPENAI_BASE_URL` 和模型名，必要时调整 `REQUEST_TIMEOUT`。
- **JSON 记忆损坏：** 读取时会记录警告并降级为默认偏好或空列表；重要数据建议备份。
- **文件工具拒绝路径：** 工具只允许读取项目根目录内文本，不会读取 `../` 越界路径。
- **Windows 控制台中文乱码：** 设置环境变量 `PYTHONUTF8=1` 后重开终端，或在命令提示符中运行 `chcp 65001`，再启动程序。
- **调整日志详细程度：** 在 `.env` 中将 `LOG_LEVEL` 设为 `DEBUG`、`INFO`、`WARNING` 或 `ERROR`；缺省为 `INFO`。

## 已知限制

- 在线对话需要有效的 API Key、兼容服务和网络连接；阶段验收的离线模拟不代表已对真实服务完成联调。
- 记忆是本地 JSON，不提供加密、跨设备同步或并发写入协调。
- 不含网页抓取、图形界面、定时任务、多 Agent 或向量检索。
