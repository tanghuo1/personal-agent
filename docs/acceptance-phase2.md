# 阶段 2 验收说明

依据 `AGENT_SPEC.md` 第 3.2.1–3.2.5 节记录阶段 2 测试覆盖。所有行为测试使用 mock 模型和临时 `DATA_DIR`，不要求网络或真实 Key。

| 条目 | 用例 | 通过条件 |
| --- | --- | --- |
| 3.2.1 注册表 schema | `tests.test_registry.RegistryTests.test_schemas_use_openai_function_format` | 每项包含 `type: "function"` 与函数名、描述、对象参数 schema，并包含 `summarize_items`、`save_note`。 |
| 3.2.1 handler 查询 | `test_unknown_handler_returns_none`、`test_registered_functions_resolve_to_handlers` | 未知名称返回 `None`，已导出的函数名返回可调用 handler。 |
| 3.2.1 可插拔分派 | `test_new_registered_handler_is_dispatchable_without_graph_changes` | 测试临时添加一个注册项后，schema 与通用内核分派入口可使用新增 handler。 |
| 3.2.2 模型工具选择和结果回传 | `tests.test_function_calling.FunctionCallingTests.test_model_tool_call_rather_than_keywords_triggers_tool_execution`、`test_tool_calls_send_registry_schemas_to_model` | 无关键词时使用模型返回的 `tool_calls` 执行工具；模型请求带注册表 schema，工具结果以关联 `tool_call_id` 的 `role: "tool"` 消息回传。 |
| 3.2.2 移除关键词路由 | `test_keyword_match_without_model_tool_call_does_not_execute_a_tool` | 输入含有旧路由关键词、模型却未返回工具调用时，不执行工具而直接回复。 |
| 3.2.2 参数和工具失败兜底 | `test_bad_json_arguments_return_tool_error_without_crashing`、`test_wrong_parameter_type_returns_error_without_crashing`、`test_unknown_tool_returns_error_without_crashing` | 坏 JSON、工具参数类型错误或未知工具均返回 `ok: false` 的结构化结果并完成本轮，不抛异常。 |
| 3.2.2、3.2.5 第 3 条调用上限 | `test_tool_call_limit_stops_repeated_model_requests` | `TOOL_CALL_LIMIT=2` 时最多执行两个工具，第三次模型工具请求结束本轮而不死循环。 |
| 3.2.3 记忆接口兼容 | `tests.test_memory.MemoryTests.test_memory_package_re_exports_legacy_functions` | `agent/memory/` 按 `__init__.py`、`preferences.py`、`todos.py`、`history.py`、`paths.py` 拆分，同时原有公共函数可从包导入。 |
| 3.2.3、3.2.5 第 4 条本地持久化 | `test_three_json_files_survive_process_restart` | 三个 JSON 文件位于隔离数据目录；子进程重新导入记忆接口仍读回偏好、待办和历史。 |
| 3.2.4 提示词偏好 | `tests.test_function_calling.FunctionCallingTests.test_system_prompt_includes_preference_name_and_tone` | 系统提示包含偏好中的 `name` 与 `tone`，并且不包含 API Key 字段名。 |
| 3.2.5 第 6 条编译和依赖 | `tests.test_structure.StructureTests.test_all_project_python_sources_compile`、`test_requirements_match_direct_third_party_imports` | 全部源码通过 `py_compile`，声明依赖和直接第三方 import 一致。 |

运行命令：

```powershell
python -m unittest discover -s tests -v
python -m compileall -q agent tools scripts tests main.py
```

## 阶段 2 验收结果

实现与测试已合入当前 master。修复子进程编码后，`D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v` 全量运行 23 项，23 项通过、0 项失败、0 项跳过；`test_three_json_files_survive_process_restart` 通过 `PYTHONIOENCODING=utf-8`、`encoding="utf-8"` 和 `errors="replace"` 确保 Windows 控制台编码不影响 JSON 验证。

阶段 2 的 registry、Function Calling、关键词路由移除、记忆拆包兼容、跨进程持久化和提示词偏好测试均已包含在套件中。离线 mock 覆盖内核处理 tool call 的路径，但不代替使用有效 Key 对真实兼容模型进行在线联调。
