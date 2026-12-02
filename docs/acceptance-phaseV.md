# v4 阶段 V 验收（后台任务 / 多会话 / 桌面通知 / 浏览器 MCP / 模型元数据）

依据 W4（阶段 V）与 W5（模型元数据）两批提交及后续 W5 UI 接线，用例 `tests/test_w4_stagev.py`（48 例）、`tests/test_w5_model_meta.py`（23 例）与 `tests/test_w5_ui_meta.py`（20 例）；权限口径见 [阶段 III 验收](acceptance-phaseIII.md)，权限闸门细节见 [W1–W2 附加验收](acceptance-extra.md)。逐条结果均为回填值。

文档状态：**已回填（2026-12-02）**。环境 Windows / Python 3.12.10；全量 `Ran 905 tests ... OK`。结果列：通过 / 部分 / 不通过。

## 一、后台任务（`run_in_background` + `/tasks`）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 工具 `run_in_background(command, confirm?)` 提交一条后台命令，返回 `task_id` / `status` / `max_tasks` | 通过 | `agent/tasks.py::run_in_background()`；`tests/test_w4_stagev.py::real_command_finishes_ok`、`empty_command_rejected` |
| 权限口径：`readonly` 拒绝；`ask` 需 `confirm=true`（否则可读拒绝）；`auto` 直接放行；注册表闸门叠加 | 通过 | `agent/tasks.py` 闸门段；`readonly_rejected`、`ask_requires_confirm`、`auto_allows_without_confirm`、`registry_permission_gate` |
| 并发上限 `BG_MAX_TASKS`（默认 3，范围 1–10），超出排队（`queued`） | 通过 | `bg_max_tasks_default_and_clamp`、`concurrency_capped_by_max_tasks` |
| 单任务超时 `BG_TIMEOUT`（默认 600 秒，范围 1–600），超时标失败并给可读错误 | 通过 | `bg_timeout_default_and_clamp`、`timeout_marks_error` |
| 状态机 `queued` / `running` / `ok` / `error`（中文标签 排队 / 运行中 / 完成 / 失败） | 通过 | `agent/tasks.py::STATUS_LABELS`；`/tasks` 用例 `tasks_command_lists_and_shows` |
| 输出只保留尾部（`BG_OUTPUT_TAIL_CHARS = 2000`），避免长命令撑爆内存 | 通过 | `output_keeps_only_tail` |
| 任务完成后触发监听（用于桌面通知、界面重绘） | 通过 | `listener_receives_completion`；`cli/app.py::_notify_task_done()` |
| `/tasks` 列出任务（状态 / 耗时 / 命令摘要），`/tasks show <id>` 看输出尾部；空列表给出“如何提交”的提示 | 通过 | `tasks_command_lists_and_shows`、`tasks_command_empty`、`unknown_task_lookup` |
| `/help` 收录 `/tasks`（与 `/session`、`/mcp`、`/plan` 一同） | 通过 | `help_lists_new_commands` |

## 二、多会话（`/session new|list|switch`）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `/session` 显示当前会话（id / 名称 / 历史条数）；`/session list` 标注当前会话；`/session new [名称]` 新建并切换；`/session switch <id 或 名称>` 切换；未知目标给可读提示 | 通过 | `cli/commands.py::cmd_session()`；`session_usage_and_current`、`session_list_marks_current`、`session_new_switches_and_notifies_hook`、`session_switch_back`、`session_switch_unknown` |
| 隔离：历史文件、界面消息模型（`Transcript`）、会话模型（`active_model`）各自独立 | 通过 | `cli/sessions.py`（`HISTORY_FILE` 覆盖 + 索引）；`history_isolated_per_session`、`transcripts_are_isolated`、`active_model_isolated`、`default_session_model_round_trip` |
| 共享：待办 / 事实记忆 / 偏好仍只有一份（`DATA_DIR/todos.json` 等） | 通过 | `todos_shared_across_sessions`；`cli/sessions.py` 模块说明 |
| 当前会话指针持久化（`DATA_DIR/current_session.json`），下次启动回到该会话 | 通过 | `current_session_pointer_persists`、`default_session_paths` |
| 会话 id 合法且唯一；名称可重复时按 id 区分 | 通过 | `ids_are_unique_and_safe`、`switch_by_name_and_unknown` |
| Footer 只在切换过会话后显示会话名（默认会话不改变旧 Footer 形态） | 通过 | `footer_shows_session_name_only_after_switch` |
| `/clear` 只清当前会话上下文，不删会话本身 | 通过 | `clear_keeps_session`；`session_new_switches_and_notifies_hook` |

## 三、桌面通知（`NOTIFY_DESKTOP`）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 开关 `NOTIFY_DESKTOP`（默认开；`0/false/off/no` 关闭） | 通过 | `agent/config.py::get_notify_desktop()`；`notify_desktop_switch`、`disabled_short_circuits` |
| 触发点：后台任务完成（`_notify_task_done`）推送“私人助理 · 后台任务完成 + 任务 id/状态/命令摘要” | 通过 | `cli/app.py::_notify_task_done()`（L1 与全屏两条路径都挂监听） |
| Windows：PowerShell `Windows.UI.Notifications` toast，脚本先检查通知设置是否 `Enabled` | 通过 | `cli/notify.py::windows_toast_script()` / `notify_windows()`；`windows_script_shape`、`windows_failure_modes` |
| macOS：`osascript` `display notification`；Linux：`notify-send` | 通过 | `notify_macos()` / `notify_linux()`；`macos_command`、`linux_command`、`linux_missing_binary` |
| 任一通道失败（含未安装、超时、非零退出）回退终端 bell，且不影响主流程 | 通过 | `success_path_uses_platform`、`bell_fallback` |

## 四、浏览器 MCP 入口

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 提供可照抄的接入文档（Playwright MCP，stdio + `npx`，`--headless` / `--isolated`） | 通过 | [浏览器自动化 MCP 入口](mcp-browser-example.md)（含 Windows `npx.cmd` 变体、`PLAYWRIGHT_BROWSERS_PATH=0` 说明） |
| 本仓库**不**自动安装 Playwright、不打包浏览器内核、不内置浏览器二进制；无 Node/npx 时该 server 直接离线 | 通过 | 同文档「安全边界」与「自检」小节；MCP 离线降级见 `tests/test_mcp_bridge.py` |
| 浏览器工具与 prompt 走既有 MCP 通道：`mcp__<server>__<tool>`、`/mcp__<server>__<prompt>`、`/mcp` 面板 | 通过 | `agent/mcp_bridge.py`；`tests/test_w1_mcp_prompts.py`（24 例） |

## 五、模型元数据（W5：数据层 + 上下文上限 / 费用接线）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `provider.list_model_details()` 解析网关 `/models` 的元数据：`context_window`（兼容 `context_length`）、`max_output_tokens`、`pricing.prompt` / `pricing.completion`、`owned_by` | 通过 | `agent/provider.py::_normalize_model_detail()`；`test_w5_model_meta.py::test_normalizes_magpie_payload`、`test_context_length_is_used_as_context_window` |
| 缺失字段一律 `None`（不补 0）；部分价格保留缺失侧；数字字符串可解析 | 通过 | `test_missing_fields_are_none_not_zero`、`test_partial_pricing_keeps_missing_side_none`、`test_numeric_strings_are_parsed` |
| `get_model_info(model_id)` 按 id 精确匹配，其次 provider 前缀剥离后的唯一名；歧义 / 未知返回 `None` | 通过 | `test_finds_by_exact_id`、`test_finds_by_provider_stripped_unique_name`、`test_ambiguous_provider_prefix_returns_none`、`test_unknown_model_returns_none` |
| 缓存 60 秒 TTL；网关失败 / 坏 JSON / 不可达都返回 `None`，不抛栈；返回值是副本 | 通过 | `MODEL_META_CACHE_TTL = 60.0`；`test_cache_hit_avoids_second_request`、`test_cache_expires_and_refetches`、`test_gateway_failure_returns_none_without_raising`、`test_result_is_a_copy` |
| **上下文上限优先级**：模型元数据 `context_window` → `CONTEXT_WINDOW` → 未知（只显已用 token） | 通过 | `cli/app.py::_context_limit()`；`test_w5_ui_meta.py::metadata_wins_over_config`、`falls_back_to_config_when_metadata_has_no_window`、`falls_back_to_config_when_model_unknown`、`unknown_when_no_metadata_and_no_config` |
| Footer 显示上限与百分比：已知上限显示 `≡ █░░ 0.3% · 3.3k/1M`，未知只显示 `≡ 3.3k`（无 `%`、无 `/limit`） | 通过 | `footer_shows_metadata_limit`、`unknown_limit_shows_only_used`、`app_footer_bar_hides_percent_when_limit_unknown`；真机 `pdd/deepseek-v4.1-flash-1017` → 1M，Footer `≡ █░░ 0.3% · 3.3k/1M` |
| 费用按网关单价估算并做会话累计（`prompt_price` × 输入 + `completion_price` × 输出） | 通过 | `cli/app.py::_estimate_round_cost()` / `_add_cost()`；`estimate_uses_prices`、`session_cost_accumulates`、`footer_shows_cost_with_four_to_six_decimals`、`small_cost_keeps_precision`；真机 `$0.00051` |
| 单价或本轮 usage 缺失时省略费用（不显示 `$0.00`，也不累计） | 通过 | `estimate_is_none_without_prices`、`estimate_is_none_without_metadata`、`footer_omits_cost_when_price_missing`、`footer_omits_cost_when_usage_unknown`；金额为 0 时按 `$0.0000` 显示（`footer_zero_cost_shows_four_decimals`） |
| `/config` 增两行「模型上下文窗口」「模型单价」，取不到显示「未知」；网关失败只降级这两行 | 通过 | `cli/commands.py::_model_meta_lines()`；`config_output_contains_window_and_prices`、`config_output_unknown_without_metadata`、`config_output_survives_gateway_failure`；实测 `模型上下文窗口：1,000,000 tokens` / `模型单价：输入 $0.15 / 1M tokens（$0.00000015 / token） · 输出 $0.60 / 1M tokens（$0.0000006 / token）` |
| 全屏与 L1 打印路径的 Footer / 费用口径一致 | 通过 | `repl_path_shows_same_lines` |

## 六、已知限制

1. **toast 可见性受系统策略影响**：Windows 专注助手 / 通知开关会抑制 toast（脚本检测到 `Setting != Enabled` 时抛错并回退 bell）；macOS 需要“允许通知”授权，Linux 需要 `notify-send` 与桌面通知服务。通知失败一律静默降级，不影响对话。
2. **多会话共享 todos / facts / preferences**：隔离的只有历史、界面消息模型与会话模型；待办与记忆仍然只有一份，切会话不会切换它们。
3. **浏览器 MCP 需用户自备 Node/npx**：仓库不代下载、不代安装；`npx -y ...@latest` 首次运行会联网下载包，机器上没有 Node/npx 时该 server 直接离线（属预期降级）。
4. **费用是估算，不是账单**：按网关价目（`prompt_price` / `completion_price`）× 本轮 token 估算后累加，不含缓存折扣、阶梯价、汇率等账单口径，与 Magpie 用量页可能对不上；核对金额请看 `/usage` 或 Magpie 账单。单价缺失或本轮 usage 缺失时不显示 `$`、也不累加。
5. **上限依赖网关 `/models`**：元数据有 60 秒缓存；网关不可用或模型未知时回退 `CONTEXT_WINDOW`，两者都没有则为「未知」（Footer 只显已用 token，不显示百分比与 `/limit`，不反推假上限）。
6. 后台任务的输出只留尾部 2000 字符，完整输出需自行重跑或用 `/tasks show <id>` 看截断后的尾部。

## 七、用例计数

| 模块 | 用例数 | 覆盖 |
| --- | --- | --- |
| `tests/test_w4_stagev.py` | 48 | 后台任务（权限/并发/超时/尾部/监听/命令）、多会话（隔离/共享/指针/Footer）、桌面通知（三平台/回退）、`/help` |
| `tests/test_w5_model_meta.py` | 23 | 元数据归一化、缓存 TTL、按 id/前缀查找、错误降级 |
| `tests/test_w5_ui_meta.py` | 20 | 上限优先级、Footer 百分比 / 费用显示、会话累计、缺失省略、`/config` 两行、REPL 路径一致 |
## 八、回归记录（2026-12-02，Windows / Python 3.12.10）

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 全量单测 | `python -m unittest discover -s tests` | **Ran 905 tests ... OK**（0 失败 0 错误 0 skip，约 110s） |
| 字节码编译 | `python -m compileall -q agent tools cli scripts tests main.py` | 退出码 0 |
| 离线 dry-run | `python scripts/dry_run.py` | 退出码 0 |
| 离线 E2E | `python scripts/e2e_offline.py` | 退出码 0，末行 `E2E_OFFLINE_OK` |
| 故障注入 | `python scripts/fault_injection.py` | 退出码 0，末行 `FAULT_INJECTION_OK` |
| provider 自测 | `python scripts/selfcheck_provider.py` | 退出码 0 |
| 打包 dry-run | `python scripts/build_exe.py --dry-run` | 退出码 0（只打印参数，不构建） |
| 插件自检 | `node --test magpie-plugin/personal-agent.test.mjs` | tests 5 / pass 5 / fail 0 |
