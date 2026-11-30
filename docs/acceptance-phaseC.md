# CLI v2 阶段 C 验收说明

依据 `SPEC-CLI-v2.md` 第 5.1–5.6 节核对陪伴人设与输出打磨。

| 条目 | 结果 | 证据 |
| --- | --- | --- |
| 偏好含 persona、tone、reply_length、structure | 通过 | `test_default_preferences_include_companion_profile_fields` 验证默认偏好字段；`agent/memory/preferences.py` 提供 companion 默认值。 |
| 系统提示注入随和人设和回复结构要求 | 通过 | `test_companion_preferences_are_injected_into_system_prompt` 验证 persona、tone、reply_length、structure 与 extra 进入提示。 |
| 偏好更新后后续提示/重启后保持 | 通过 | `test_companion_preferences_persist_and_survive_reload` 验证字段写入和重读，prompt 用例验证后续使用。 |
| 工具摘要隐藏原始 JSON，调试开关可查看 | 通过 | `cli.render.debug_enabled()` 和 `tool_debug_json()` 已合入；`CliDebugSettingTests` 验证默认关闭与环境开启。 |

阶段 C 相关用例随全量套件运行并通过；真实模型自然语言风格仍建议在网关联调时复核。
