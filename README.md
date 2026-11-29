# 私人助理 Agent

一个在本机运行的命令行私人助理项目。项目规格目标是通过可配置的 OpenAI 兼容接口进行对话，由 LangGraph 编排模型与工具，并将偏好、待办和对话历史保存在本地 JSON 文件中。

> **当前状态：** 此验收工作区未包含 `main.py`、`agent/` 或 `tools/` 源码。为避免将规划功能误报为已实现，以下架构、运行入口和工具均按规格列示，并非已在此工作区验证的交付能力。源码合并后需复核 README、重新运行测试及干跑。

## 目标功能范围

规格中的第一版包含命令行对话、汇总文本、保存笔记为待办、偏好与对话历史记忆，以及模型或工具失败时的错误兜底。工具调用计划使用 OpenAI function calling；本地记忆使用 JSON 文件，不要求本地模型或向量数据库。

第一版不包含图形界面、多 Agent 编排、任意 shell 执行、付费账号体系或重型 RAG。联网搜索等网页能力仅列为后续评估项，不作为当前工具承诺。

## 目录结构

```text
.
├── agent/
│   ├── config.py
│   ├── graph.py
│   ├── llm.py
│   ├── logging_setup.py
│   ├── state.py
│   └── memory/
│       ├── __init__.py
│       ├── history.py
│       ├── paths.py
│       ├── preferences.py
│       └── todos.py
├── data/                 # 运行时本地 JSON 与日志；不提交
├── scripts/
│   └── dry_run.py        # 无网络、无 Key 的工具和记忆干跑
├── tests/                # 标准库 unittest
├── tools/
│   ├── file_reader.py
│   ├── notes.py
│   ├── registry.py
│   ├── summarize.py
│   └── todo_tools.py
├── main.py
├── requirements.txt
└── .env.example
```

这是 `AGENT_SPEC.md` 描述的目标结构；模块和文件尚未出现在当前工作区。

## 安装

需要 Python 3.11 或更高版本。在项目根目录运行：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

macOS 或 Linux 可用 `python3 -m venv .venv`、`source .venv/bin/activate` 和 `cp .env.example .env`。编辑 `.env`，填写 `OPENAI_API_KEY`。不要把真实密钥写入示例文件或提交到版本库。

## 配置

配置项及默认值遵循 `AGENT_SPEC.md` 第 4.1 节。必填密钥没有示例值；可选项在缺省时使用默认值。

| 环境变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `OPENAI_API_KEY` | 是 | 无 | OpenAI 兼容模型接口密钥 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | OpenAI 兼容网关地址 |
| `AGENT_MODEL` | 否 | `gpt-4o-mini` | 调用的模型名 |
| `AGENT_TEMPERATURE` | 否 | `0.7` | 模型温度 |
| `AGENT_MAX_TOKENS` | 否 | `1024` | 单次回复最大 token 数 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的最近历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `3` | 单轮最大工具调用次数 |
| `REQUEST_TIMEOUT` | 否 | `30` | 模型请求超时时间（秒） |

数据目录默认为项目根目录的 `data/`，可以用 `DATA_DIR` 环境变量覆盖。`DATA_DIR` 是附加路径配置，不属于上面 4.1 表格中的八个模型配置变量。

## 目标运行方式

```powershell
python main.py
```

按规格，在入口完成实现后，可在提示符中输入内容开始对话；输入 `exit`、`quit` 或 `退出` 结束。没有配置 `OPENAI_API_KEY` 时，联网对话入口应提示补充密钥并停止。验收代码提供不调用模型的本地干跑入口：

```powershell
python scripts/dry_run.py
```

干跑会把记忆数据放在临时目录中，不读取真实密钥、不发起网络请求，也不写入项目的 `data/`。

## 工具清单

| 工具 | 用途 |
| --- | --- |
| `summarize_items` | 汇总多条文本，返回主题、关键要点和跟进项 |
| `save_note` | 保存笔记为本地待办 |
| `add_todo` | 新增待办 |
| `list_todos` | 列出待办，可按状态筛选 |
| `complete_todo` | 将指定待办标记完成 |
| `read_text_file` | 读取项目目录内的文本文件，并限制路径范围 |

以下清单是规格中的目标工具，并非此源码未合并工作区内已经验证的实现。工具使用统一的 `{ok, data, message}` 返回结构；实际注册工具和参数 schema 需以合并后的 `tools/registry.py` 为准。可选网页工具未列入本清单。

## 测试

验收测试使用 Python 标准库 `unittest`，不引入 pytest；测试记忆使用临时目录，不写入项目 `data/`。

```powershell
python -m unittest discover -s tests -v
```

不含真实 Key 的本地语法检查：

```powershell
python -m compileall -q agent tools scripts tests main.py
```

尚未合并应用实现时，导入应用模块的测试会因为模块缺失而失败；这不代表验收通过。实现合并后需要再运行完整测试。

## 常见问题

- **提示 API Key 缺失：** 在本机 `.env` 中设置 `OPENAI_API_KEY`，并确认启动目录是项目根目录。
- **模型请求失败或超时：** 检查密钥、`OPENAI_BASE_URL`、模型名和网络连接；可以通过 `REQUEST_TIMEOUT` 调整等待时间。
- **提示找不到依赖：** 激活虚拟环境后重新运行 `python -m pip install -r requirements.txt`。
- **本地记忆文件损坏：** 按规格，读取损坏文件时记录日志并降级到空结构或默认偏好；需要保留的数据应从备份恢复。
- **文件工具拒绝路径：** 文件读取范围限定在项目根目录，越界路径不会读取。

## 已知限制

- 正常对话依赖可用的 OpenAI 兼容服务和有效 API Key。
- 偏好、待办和历史以本地 JSON 文件保存，不提供加密或跨设备同步。
- 网页访问、图形界面、定时任务、多 Agent 和向量检索不属于当前承诺范围。
- 该验收分支起始时没有应用源码；本 README 的实现描述须在其他实现分支合并后复核。
