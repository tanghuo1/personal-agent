# CLI v2 阶段 E 验收说明

依据 `SPEC-CLI-v2.md` 第 9、10.5 节对评审遗留项逐条回归。测试文件：`tests/test_phase_de.py`。

| 遗留项 | 结果 | 证据 |
| --- | --- | --- |
| P1-1 固定文件读取安全根 | 通过 | `PhaseERemediationTests.test_file_reader_uses_fixed_project_root_when_working_directory_changes` 改变 cwd 后仍按 `config.PROJECT_ROOT` 定位文件。 |
| P1-2 handler 分发前 JSON Schema 检查 | 通过 | `ToolParameterValidationTests` 直接测试必填、类型、enum、未知工具及合法参数；`test_dispatch_rejects_schema_errors_before_calling_handler` 证实 graph 在 handler 前调用 `registry.validate_params`。 |
| P1-3 去除 save_note/add_todo 重叠 | 通过 | `tests.test_registry.RegistryTests.test_removed_save_note_handler_is_not_registered` 与 `tests.test_function_calling.FunctionCallingTests.test_save_note_tool_is_removed_and_add_todo_is_the_write_path` 验证只保留 add_todo。 |
| P2-4 限制历史 JSON 条数 | 通过 | `PhaseERemediationTests.test_history_append_keeps_only_limit` 设置 `HISTORY_MAX_ENTRIES=3`，追加 5 条后断言 JSON 仅保留最后 3 条；当前实现按上限裁剪并记录日志。 |
| P2-5 移除模块级配置快照 | 通过 | `ConfigSnapshotTests.test_config_does_not_export_environment_snapshots` 验证无环境变量快照；`test_settings_uses_current_environment_without_module_snapshots` 验证同一进程的后续调用读到新环境值；`test_settings_snapshot_contains_all_runtime_fields` 核对 Settings 字段。 |
| P2-6 批次入口截断工具调用 | 通过 | `PhaseERemediationTests.test_tool_node_truncates_a_batch_to_tool_call_limit` 以已有 1 个结果、上限 2 和 5 个 pending call 验证只执行剩余 1 个。 |
| P2-7 弱称呼匹配保护 | 通过 | `PhaseERemediationTests.test_nickname_quoted_as_example_does_not_overwrite_preference` 验证引述中的“叫我小王”不会覆盖已有称呼。 |

CLI renderer 提供 `debug_enabled()`，历史上限使用 `HISTORY_MAX_ENTRIES`；当前全量 `unittest discover -s tests -v` 为 **261 项**通过、0 失败、0 错误（2026-12-01 复验口径；本条早期写下的 69 项是当时基线），renderer/debug 用例也通过。
