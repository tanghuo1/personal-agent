# v4 附加验收：W1–W2（权限闸门 / MCP prompts / Skills 自动加载 / L3 细节）

依据：W1、W2 两批提交（权限闸门、MCP prompts 与 `/mcp` 面板、`load_skill` 工具、L3 UI 细节、reasoning 数据源）及其用例 `tests/test_w1_*`、`tests/test_w2_*`；界面口径见 [阶段 IV-L1 验收](acceptance-phaseIV-L1.md) / [阶段 IV-L2 验收](acceptance-phaseIV-L2.md)。逐条结果均为回填值。

文档状态：**已回填（2026-12-02）**。环境 Windows / Python 3.12.10；全量 `Ran 905 tests ... OK`（0 失败 0 错误；W5 UI 接线后复跑）。结果列：通过 / 部分 / 不通过。

## 一、权限闸门（W1）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `PERMISSION_MODE` 全局三档 `readonly` / `ask` / `auto`，默认 `ask`，非法值回退并记 WARNING | 通过 | `agent/config.py::get_permission_mode()`（`PERMISSION_MODES` 白名单）；`tests/test_w1_permission.py`（22 例） |
| 写文件 / 编辑在 `ask` 下未确认时返回 `needs_confirmation`（可读提示 + 动作 + 目标），不执行 | 通过 | `tools/file_tools.py::_permission_gate()`；用例 `write_file_without_confirm_requests_confirmation`、`write_file_confirm_false_requests_confirmation`、`edit_file_without_confirm_requests_confirmation` |
| 带 `confirm=true` 重试才执行；`confirm` 非布尔一律拒绝 | 通过 | 同上 + `write_file_confirmed_executes`、`edit_file_confirmed_executes`、`non_boolean_confirm_rejected` |
| `readonly` 一律拒绝写文件 / 编辑 / shell / 待办写操作；只读工具不受影响 | 通过 | `readonly_rejects_write_file_shell_and_todo`、`read_tools_unaffected`、`write_file_rejected_without_confirm`、`edit_file_rejected_in_all_confirm_states` |
| `auto` 放行；`readonly` 下 shell 仍拒绝 | 通过 | `auto_requires_nothing`、`run_shell_still_rejects` |
| 全局限流在注册表闸门统一实施（不靠各工具自查） | 通过 | `tools/registry.py::check_tool_permission()`；`tests/test_w3_plan_subagent.py::test_mutating_flags_match_design`、`confirm_required_only_for_high_risk_writes` |

## 二、MCP prompts 与 `/mcp` 面板（W1）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `list_prompts()` 聚合各在线 server 的 prompt 清单，离线 server 跳过（不因此被标离线） | 通过 | `agent/mcp_bridge.py::list_prompts()`；`test_w1_mcp_prompts.py::list_prompts_aggregates_online_and_skips_offline`、`server_without_prompt_support_is_not_marked_offline` |
| `get_prompt()` 取回 prompt 并把 messages 拼成纯文本；未知 server / 离线 / 失败 / 空正文都返回可读错误 | 通过 | `get_prompt_concatenates_messages`、`get_prompt_unknown_server_returns_readable_error`、`get_prompt_offline_server_returns_readable_error`、`get_prompt_failure_returns_readable_error`、`get_prompt_empty_content_returns_readable_error` |
| 每个 prompt 映射为斜杠命令 `/mcp__<server>__<prompt>`（参数 `key=value` 形式，取回内容作为本轮用户输入） | 通过 | `prompt_command_name_and_entries`、`prompt_entries_are_normalized`；`tests/test_w1_acceptance_mcp.py`（14 例） |
| `/mcp` 总览：server 状态 + 工具数 + prompt 数；`/mcp tools`、`/mcp prompts` 细分；无配置文件时给出配置指引；非法子命令给用法 | 通过 | `panel_lists_servers_tools_and_prompts`、`tools_and_prompts_subcommands`、`panel_without_config_explains_how_to_configure`、`invalid_subcommand_shows_usage`；`status_includes_prompt_counts` |
| MCP 工具仍按 `mcp__<server>__<tool>` 登记，补全候选包含 tools 与 prompts | 通过 | `tests/test_mcp_bridge.py`（22 例）`+ tests/test_w1_mcp_prompts.py`（24 例） |

## 三、Skills：`load_skill` 自动加载 + `/skill:<名称>` 手动（W1）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 新增工具 `load_skill(name)`：返回 `name` / `description` / `source` / `body`，正文即 SKILL.md 内容 | 通过 | `tools/skill_tool.py::load_skill()`；`test_w1_skill_tool.py::success_payload` |
| 技能名大小写不敏感，精确命中优先；`/skill:` 前缀容错；同名冲突仍按项目优先 | 通过 | `name_is_case_insensitive_and_accepts_slash_prefix`、`exact_name_wins_over_case_insensitive_match`、`casefold_matches_upper_case_stored_name`、`duplicate_case_names_keep_project_priority` |
| 技能不存在 / 空正文 / 坏 frontmatter / 非法名都返回可读失败并列出可用技能名，不抛栈 | 通过 | `missing_skill_returns_none`、`empty_body_skill_is_skipped`、`broken_frontmatter_returns_none`、`invalid_name_returns_none` |
| 系统提示的 `[可用技能]` 段改为提示模型**优先调用 `load_skill` 自动加载**（不再要求用户手动 `/skill:`） | 通过 | `agent/graph.py` 技能段文案；`tests/test_w1_skills_tool.py`（10 例）、`tests/test_skills_prompts.py`（33 例） |
| 手动入口 `/skill:<名称>` 保留：正文一次性追加到本轮系统提示，下一轮清空 | 通过 | `tests/test_skills_prompts.py` 相关用例；`tests/test_w1_acceptance.py`（16 例） |

## 四、L3 UI 细节（W2）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 鼠标 `[Copy]`：用户消息末行 `[Copy]` 可点击，复制纯文本（`copy_body`），状态行给反馈并 TTL 过期 | 通过 | `cli/messages.py`（行级 `ChatAction`）、`cli/completion.py::mouse_handler`；`test_w2_l3_ui.py::click_copy_row_copies`、`user_message_copy_row_copies_plain_text`、`status_line_expires_after_ttl`、`copy_failure_shows_failure_status` |
| 剪贴板后端：Windows `clip`、macOS `pbcopy`、Linux `xclip`/`wl-copy`，全部失败退回 OSC52 转义 | 通过 | `cli/clipboard.py`；`windows_uses_clip_without_shell`、`macos_uses_pbcopy_utf8`、`linux_falls_back_to_wl_copy`、`failure_falls_back_to_osc52`、`total_failure_returns_false_without_raising` |
| 工具折叠卡：默认单行（`✓ bash · ls -la · 0.4s ▸`），点击工具行或 `Ctrl+O` 展开/折叠，展开最多 6 行（超出末行 `…`） | 通过 | `TOOL_EXPANDED_MAX_ROWS = 6`；`collapsed_tool_row_is_single_line`、`click_toggles_expanded_state_on_message`、`expanded_card_is_capped_at_six_rows`、`toggle_last_tool_keyboard_path`、`ctrl_o_binding_toggles_last_tool` |
| 代码块 Copy：围栏行带 `[Copy]`，复制原始代码（不含围栏与语言标记）；窄屏先丢语言再丢 Copy | 通过 | `code_block_head_copies_raw_code_without_fences`、`head_keeps_copy_on_narrow_screen`、`narrow_head_drops_lang_before_copy`、`code_block_frame_uses_tokens` |
| thinking 分级色：`thinking_off/minimal/low/medium/high/xhigh/max` 按级别取令牌 + 斜体；`THINKING_LEVEL=off` 或 `SHOW_THINKING=0`（默认）时只留一行 `…thinking…` 摘要 | 通过 | `cli/render.py::render_thinking()`、`cli/messages.py::thinking_hidden()`；`level_token_mapping`、`level_color_and_italic_applied`、`off_level_hides_raw_text`、`debug_off_hides_raw_text`、`missing_thinking_renders_nothing` |
| reasoning 数据源：`agent/llm.py` 支持 `on_reasoning` 增量回调，写入 `Message.thinking`；不影响 `first_content` 与正文拼接 | 通过 | `tests/test_w2_reasoning.py`（29 例）：`reasoning_fragments_are_concatenated`、`reasoning_does_not_trigger_first_content`、`reasoning_only_stream_has_empty_content`；`tests/test_w2_l3_wiring.py`（21 例） |
| spinner：`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` 10 帧 / 120ms，后台线程推进并经 `call_soon_threadsafe` 请求重绘，空闲停表 | 通过 | `SPINNER_FRAMES` / `SPINNER_INTERVAL_S = 0.120`；`frame_sequence_matches_spec`、`animator_ticks_and_labels`、`background_thread_requests_redraw_while_busy`、`redraw_goes_through_call_soon_threadsafe` |
| 滚动条：Chat 宽度预留 1 列，内容不足时隐藏 | 通过 | `_SCROLLBAR_COLUMNS = 1`；`chat_width_reserves_scrollbar_column`、`scrollbar_hidden_when_content_fits`、`scrollbar_shown_when_content_overflows` |
| 鼠标注册：`mouse_support=True`（全屏 Application），空白行点击不报错 | 通过 | `mouse_support_enabled`、`click_blank_row_does_nothing`、`click_below_content_does_not_raise`；`tests/test_w2_l3_acceptance.py`（23 例） |

## 五、本批已知限制

1. 剪贴板依赖系统命令（`clip` / `pbcopy` / `xclip` / `wl-copy`）；全部不可用时退回 OSC52，需要终端支持（Windows Terminal、多数现代终端支持，老 conhost 不支持），否则复制静默失败并在状态行提示。
2. thinking 默认**不显示**原文（`SHOW_THINKING` 默认 `0`），只留 `…thinking…` 摘要；要看推理过程需 `SHOW_THINKING=1`（并受 `THINKING_LEVEL=off` 抑制）。
3. 折叠卡展开只有 6 行、超出以 `…` 截断，完整工具输出仍在日志/调试 JSON 里。
4. 鼠标 Copy / 折叠卡只在全屏 TUI 可用（非 TTY 的纯文本路径没有鼠标事件）。
5. L3 的 `[Copy]` 不做“选中任意区域复制”，只覆盖用户消息块与代码块标题行两个固定入口。

## 六、相关用例计数

| 模块 | 用例数 | 覆盖 |
| --- | --- | --- |
| `tests/test_w1_permission.py` | 22 | 三档权限 + confirm 协议 |
| `tests/test_w1_mcp_prompts.py` | 24 | list_prompts / get_prompt / `/mcp` 面板 |
| `tests/test_w1_acceptance.py` + `test_w1_acceptance_mcp.py` | 16 + 14 | W1 端到端验收 |
| `tests/test_w1_skill_tool.py` + `test_w1_skills_tool.py` | 23 + 10 | load_skill 与技能自动加载 |
| `tests/test_w2_l3_ui.py` | 48 | 剪贴板 / 折叠卡 / 代码块 Copy / thinking / spinner / 滚动条 |
| `tests/test_w2_l3_acceptance.py` + `test_w2_l3_wiring.py` | 23 + 21 | L3 验收与接线 |
| `tests/test_w2_reasoning.py` | 29 | reasoning 数据源与回调 |