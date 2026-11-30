# CLI v2 阶段 D 验收说明

依据 `SPEC-CLI-v2.md` 第 6.1–6.3 节核对阶段 D 工具层衔接。工具注册表当前只保留 6 个工具，写待办统一走 `add_todo`，`save_note` 已移除。

| 条目 | 结果 | 证据 |
| --- | --- | --- |
| 新工具通过注册表插拔，不改图节点 | 通过 | `tests.test_registry.RegistryTests.test_new_registered_handler_is_dispatchable_without_graph_changes` 用临时 `ToolSpec` 注册新 handler，并通过通用图调用路径执行。 |
| schema/handler 注册查询维持约定 | 通过 | `tests.test_registry.RegistryTests.test_registered_functions_resolve_to_handlers`、`test_unknown_handler_returns_none` 覆盖；`test_removed_save_note_handler_is_not_registered` 验证去重后工具集合。 |
| 增强摘要给出 links/actions | 通过 | `tests.test_phase3_tools.Phase3ToolTests.test_summarize_enhanced_links_actions_and_legacy_fields` 验证链接去重、动作和既有字段。 |
| 参数 schema 在 handler 分发前验证 | 通过 | `tests.test_phase_de.ToolParameterValidationTests` 的直接 schema 验证与 `test_dispatch_rejects_schema_errors_before_calling_handler` 均通过，非法参数不会进入 handler。 |
| 可选网页抓取工具 | 未实现（不阻塞） | 规格将链接摘要列为依赖评估后的候选；当前摘要器只从输入文本中识别 URL，不请求网页，也没有新增网页抓取依赖。 |

## 去重后工具清单

`summarize_items`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file`、`echo_params`。`save_note` 不再登记，避免与 `add_todo` 重复写入同一待办。
