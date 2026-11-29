# 阶段 3 验收说明

依据 `AGENT_SPEC.md` 第 3.3.1–3.3.4 节记录阶段 3 工具验收。测试使用 Python 标准库 `unittest`，通过临时 `DATA_DIR` 隔离记忆，不引入网络或真实 API Key。

## 3.3.3 验收标准

| 条目 | 结果 | 证据 |
| --- | --- | --- |
| 1. 待办可新增、列出、标记完成并持久化 | 通过 | `tests.test_phase3_tools.Phase3ToolTests.test_todo_lifecycle_filters_completes_and_persists` 覆盖新增、`pending`/`done` 过滤、完成、重新读取 JSON 和不存在 ID 返回 `ok: false`。 |
| 2. 文件读取限定在项目目录内，拒绝路径穿越 | 通过 | `test_file_reader_accepts_project_file_and_rejects_boundaries` 验证项目内相对路径和项目内绝对路径可读，`../` 越界与项目外绝对路径均拒绝；规格要求的是目标不能越出项目根目录，并未要求拒绝根内绝对路径。`test_file_reader_truncates_long_content_with_marker` 验证超长文本截断并含 `[内容已截断` 标记。 |
| 3. 新工具登记后可被模型调用，内核节点无需改动 | 通过 | `test_registry_exposes_registered_and_example_handlers` 验证 `echo_params` 已登记且 `get_handler` 返回 handler；阶段 2 注册表测试 `test_new_registered_handler_is_dispatchable_without_graph_changes` 通过通用图入口验证可分派。 |
| 4. 工具结果可序列化，工具异常不影响主循环 | 通过 | `test_all_registered_tools_return_json_serializable_values` 对 7 个登记工具执行 `json.dumps`；`test_handler_exception_does_not_escape_run_agent` 令 handler 抛异常，验证 `run_agent` 仍返回字符串且不抛出。 |

## 工具范围

阶段 3 的 7 个登记工具为 `summarize_items`、`save_note`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file` 和 `echo_params`。每个工具均通过 `tools/registry.py` 提供 OpenAI function schema 与 handler，新增工具遵循“实现函数 + 注册登记”两步流程，不修改图节点。

规格 3.3.1 第 4 项网页信息接入是可选评估项，本阶段未实现：当前版本保持无网络干跑、最小依赖和本地数据边界，未引入网页抓取依赖或网络工具；后续若实现，应以独立工具封装网络失败结构，不改变现有工具契约。

## 建议命令

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v
D:\私人agent\.venv\Scripts\python.exe -m py_compile tests/test_phase3_tools.py
```

验收测试不写入项目 `data/`；文件读取测试创建的长文件位于临时项目内并在用例结束时清理。真实模型联网调用不属于本阶段本地工具验收范围。

阶段 3 实现合入后，最初验收套件 29 项中有 28 项通过、1 项失败。复核规格原文后确认路径约束只禁止越出项目根目录，pi 的实现允许根目录内绝对路径、拒绝 `../` 与根外绝对路径，符合规格；原测试对根内绝对路径的拒绝要求超出了规格。修正断言后，使用 `D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v` 复跑结果为 29 项通过、0 失败、0 跳过。
