# 阶段 4 验收说明

依据 `AGENT_SPEC.md` 第 3.4.4 节逐条记录验收证据。当前实现将模型、超时、数据目录与日志级别集中在 `agent/config.py`；日志级别支持 `DEBUG`、`INFO`、`WARNING`、`ERROR`，默认 `INFO`。

## 3.4.4 验收标准

| 条目 | 结果 | 证据 |
| --- | --- | --- |
| 1. 修改模型名或 base_url 只需改环境变量/配置 | 通过 | `agent/config.py` 的 `get_settings()` 分别从 `AGENT_MODEL`、`OPENAI_BASE_URL` 读取；配置测试 `tests.test_config.ConfigTests.test_environment_variables_override_defaults` 验证覆盖生效；Claude 对 `agent/` 的 AST 审计确认没有散落的模型名或 base URL 硬编码。 |
| 2. 工具异常与记忆损坏不崩溃，日志可定位原因 | 通过 | `scripts/fault_injection.py` 退出码 0，打印 `FAULT_INJECTION_OK`；脚本注入工具异常、坏 JSON 和模型异常，断言流程可继续且日志含 ERROR/WARNING 与异常原因。 |
| 3. 无循环导入、源码编译通过、依赖声明一致 | 通过 | `python -c "import agent.graph"` 成功；`tests.test_structure.StructureTests.test_all_project_python_sources_compile` 通过；`tests.test_structure.StructureTests.test_requirements_match_direct_third_party_imports` 通过。 |
| 4. README 与代码结构、命令一致 | 通过 | README 目录、命令、工具清单及配置表逐项核对当前 `agent/`、`tools/`、`scripts/` 和 `.env.example`；见本文件下方配置核对结果。 |

## 配置核对

README 与 `.env.example` 列出相同的 10 项环境变量：

`OPENAI_API_KEY`（无默认值）、`OPENAI_BASE_URL`（`https://api.openai.com/v1`）、`AGENT_MODEL`（`gpt-4o-mini`）、`AGENT_TEMPERATURE`（`0.7`）、`AGENT_MAX_TOKENS`（`1024`）、`HISTORY_LIMIT`（`10`）、`TOOL_CALL_LIMIT`（`3`）、`REQUEST_TIMEOUT`（`30`）、`DATA_DIR`（项目根目录 `data/`）、`LOG_LEVEL`（`INFO`；可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`）。其中规格 4.1 明列的 8 项加 `DATA_DIR` 与 `LOG_LEVEL` 两项。

README 工具清单包含注册表 7 个工具（`summarize_items`、`save_note`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file`、`echo_params`），并说明命令行、dry run、离线 E2E、fault injection、unittest 与编译检查命令。文件工具允许项目根目录内的相对/绝对路径，并拒绝越界路径。网页工具仍为未实现的可选项，见阶段 3 验收说明。

## 复验命令

```powershell
D:\私人agent\.venv\Scripts\python.exe -c "import agent.graph"
D:\私人agent\.venv\Scripts\python.exe scripts/fault_injection.py
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v
D:\私人agent\.venv\Scripts\python.exe -m compileall -q agent tools scripts tests main.py
```

本次复验结果：`import agent.graph` 成功（输出 `IMPORT_AGENT_GRAPH_OK`）；故障注入退出码 0（输出 `FAULT_INJECTION_OK`）；全量 `unittest` 为 29 项通过、0 失败、0 跳过；测试结构用例确认源码编译与依赖一致性通过；变更 Python 测试文件 `py_compile` 通过。
