# v4 阶段 IV-L2 验收说明（全屏 TUI）

依据 `SPEC-L2-v1.3.md` 第 8 节（8.1 L2 六条、8.2 补充验收、8.3 视觉）与 `SPEC-UI-replica-v3.md` 第 15 节「L2 验收」；L1 的逐条结果见 [阶段 IV-L1 验收](acceptance-phaseIV-L1.md)，第一批（L1 之前）见 [阶段 IV 验收](acceptance-phaseIV.md)。

文档状态：**已回填（2026-12-02）**。环境 Windows / Python 3.12.10。证据分三类：真机（Windows 终端手工跑通一轮，协调者实测：顶栏钉住、`✓ done 6s`、`⬆3.7k`、`⬇57`、`≡ 3.8k`）、用例（L2 相关 162 个用例全通过：`test_l2_ui_*`/`test_l2_stream` 132 + `test_l2_acceptance` 30）、可复现命令输出。结果列：通过 / 部分 / 不通过 / 不适用。

## 一、L2 六条（SPEC-L2 8.1 / v3 第 15 节 L2）

| # | 验收项 | 结果 | 证据 |
| --- | --- | --- | --- |
| 1 | Header 固定、对话区可滚动、Footer 固定 3 行、Editor 固定底部 | 通过 | 实现：`cli/completion.py::build_prompt_application(full_screen=True)` → `_build_full_screen_application()`，四段 `HSplit([header, chat, menu, footer, editor])`；Header / Footer 高度取 `D.exact(plan.header_height / footer_height)`（12 / 3），Chat 占剩余行并由 `_chat_scroll()` 贴底，Editor 在 HSplit 末尾。用例：`test_l2_ui_layout.test_application_is_full_screen_and_has_four_segments`、`test_editor_is_the_only_buffer_control`、`test_chat_scrolls_to_bottom`、`test_l2_ui_messages.test_chat_scrolls_to_bottom_after_append`；真机：顶栏 12 行钉住、输入框只有一份、回复超长时只有 Chat 上滚 |
| 2 | 流式回复自动追加并滚到底；working spinner 随开始 / 结束更新 | 通过 | 后端：`agent/llm.py` `stream=True` + `stream_options.include_usage`，`delta.content` 拼接、`delta.tool_calls` 按 index 合并，回调 `on_chunk` / `on_first_content` / `on_tool_state`，网关拒绝流式时降级重试并整段兜底。UI：`cli/app.py::_ScreenRepl._stream_callbacks()` 追加到同一条 `Message`（`streaming=True`），`busy` 驱动 Editor 顶边框 `⠋ working`。用例：`test_l2_stream`（21 例，含 `test_text_chunks_are_concatenated_in_order`、`test_gateway_rejecting_stream_falls_back_to_full_response`、`test_streaming_ttft_is_recorded`）、`test_l2_ui_stream`（16 例，含 `test_chunks_accumulate_then_final_reply_overwrites`、`test_working_label_shown_while_busy`、`test_working_label_cleared_when_idle`）；真机：逐块追加、结束后 spinner 清除 |
| 3 | 性能字段进入 Footer；独立性能条在确认稳定后移除 | 通过 | `cli/app.py` L2.6：`render_perf_strip()` 已无生产调用（仅保留函数与注释，供 L1 快照 / 单测）；Footer 第 1 行含版本 / 分支 / 状态耗时 / 上下文占用 / `⬆入 ⬇出`。用例：`test_l2_ui_footer.test_three_lines_with_version_model_and_env`、`test_context_percent_only_when_limit_known`、`test_tokens_show_only_when_present`、`test_idle_omits_elapsed_and_tokens`；真机：`✓ done 6s … ≡ 3.8k … ⬆3.7k ⬇57`。附注：TTFT / TPS 不进 Footer（见「四、已知限制」1） |
| 4 | 补全、历史、Ctrl+C / Ctrl+D 在全屏模式保留 | 通过 | 用例 `test_l2_ui_keys`（9 例）：`test_slash_input_produces_completions`、`test_submitted_text_enters_history`、`test_editor_keeps_completer_and_history`、`test_ctrl_d_exits_with_eof`、`test_ctrl_c_raises_keyboard_interrupt`、`test_exit_command_requests_exit`、`test_completion_menu_is_part_of_the_layout`；`_accept_screen()` 提交后不退出 Application（`test_l2_ui_layout.test_submit_without_callback_exits_with_text` 覆盖无回调时的行内语义） |
| 5 | 非 TTY / 一次性模式仍走纯文本降级 | 通过 | `cli/app.py::_interactive_input_enabled()` 是进全屏的唯一闸门，为假时走 L1 打印路径。实测（管道，`DATA_DIR` / `APPDATA` 指向临时目录）：`printf '/exit\n' \| python main.py` → 22 行纯文本、ESC 计数 **0**、无全屏框、退出码 0；用例 `test_l2_ui_keys.test_no_color_chat_has_zero_ansi`、`test_splash_v3.OneShotModeTests.test_one_shot_mode_has_no_splash_and_no_footer` |
| 6 | Windows 打包后尺寸、光标、颜色、滚动回归 | 部分 | 真机 Windows 终端跑通一轮：顶栏 12 行固定、输入框一份、Footer 3 行、用户消息蓝底 + 助手回复、缩放后四段不裂（`before_render` + `terminal_size_polling_interval=0.5`）。**未回归**：PyInstaller 打包产物、Windows 老 conhost 的 truecolor 降色 —— 见「四、已知限制」4 |

六条结论：**通过 5 / 部分 1（第 6 条打包与老终端回归）/ 不通过 0**。

## 二、补充验收（SPEC-L2 8.2）

| 项 | 结果 | 证据 |
| --- | --- | --- |
| 60→200 列连续缩放，四段边框始终 = W | 部分 | 实测 `render_header`：W = 70 / 80 / 90 / 100 / 110 / 120 / 130 / 140 / 150 / 160 / 170 / 180 / 190 / 200 全部 **12 行且每行显示宽恰为 W**；Footer 首行宽度在 80–200 时等于 W。**W = 60 例外**：Header 走 L1 的 `<70` 纯文本档（7 行、不画框），布局仍按 12 行占位 → 该宽度下「四段边框 = W」不成立。用例 `test_l2_ui_layout.test_width_is_measured_once_and_shared`、`test_resize_recomputes_height_plan`、`test_l2_ui_footer.test_line_width_never_exceeds_terminal` |
| 终端高度 12 行：Header 隐藏、Footer 1 行、Chat 仍可读 | 通过 | `plan_layout(120, 12)` → `header=0 / chat=10 / footer=1 / editor=1（无框）/ total=12`，`degraded=('header=hidden','footer=1','editor=bare')`；用例 `test_height_12_hides_header_and_keeps_chat`、`test_height_14_to_16_falls_back_to_single_line_header`、`test_height_20_compresses_footer_before_chat`、`test_height_21_is_the_normal_threshold`、`test_chat_height_is_never_negative`（任何尺寸 Chat ≥ 1 行） |
| 后台线程并发 3 轮，无竞态、无光标错乱 | 通过 | `test_l2_ui_threads`（12 例）：`test_three_concurrent_turns`、`test_application_survives_background_turn`、`test_background_round_updates_state_without_direct_redraw`、`test_worker_thread_refresh_goes_through_loop`（工作线程只经 `loop.call_soon_threadsafe` 请求重绘）、`test_concurrent_appends_are_all_kept`、`test_snapshot_during_writes_never_raises`、`test_footer_is_safe_under_concurrent_state_updates` |
| 非 TTY：`echo "你好" \| python main.py` 输出纯文本，无 ANSI、无全屏 | 通过 | 同第 5 条实测（用 `/exit` 避免真实模型调用）：22 行纯文本、ESC 0、无框、退出码 0 |
| `NO_COLOR=1`：零 ANSI 转义 | 通过 | `cli/completion.py::_app_style()` 在 `color_enabled()` 为假时返回空规则（不注入任何颜色）；用例 `test_l2_ui_keys.test_no_color_chat_has_zero_ansi`、`test_l2_ui_layout.test_no_color_style_yields_plain_fragments`；管道实测 ESC 0 |
| 全量测试全绿（L2 不能弄红 L1 用例） | 通过 | 回填时 `python -m unittest discover -s tests` → `Ran 547 tests ... OK (skipped=63)`（L2 合同用例当时因入口名探测不符全 skip，见「五」）；**收口后复跑为 `Ran 885 tests ... OK`（0 skip）**，L1/L2 用例全部保留并通过 |

## 三、视觉（SPEC-L2 8.3）

真机 Windows 终端一轮对话的人工核对：顶栏 12 行钉住不随消息滚动、输入框只有一份、Footer 固定 3 行、用户消息整行蓝底（`#213B49`）+ 右下 `[Copy]`、助手回复无标题头。与 Pi 的并排截图未归档（视觉项按真机人工确认，不做像素比对）。

Footer 三行实测形态（`W=120`，离线渲染，数值取自真机同一轮的 `✓ done 6s / ⬆3.7k / ⬇57 / ≡3.8k`）：

```text
🤖 私人助理  main  ✓ done 6s  ≡ 3.8k                     ⬆3.7k  ⬇57
⌁ <provider> · <model>
运行模式 交互 · 权限 确认 · 源码
```

## 四、已知限制（W5 接线后已更新）

1. **TTFT / TPS 不落屏（仍如此）**：流式后端已记录（`agent/llm.py` 指标快照 → `Message.usage["ttft_s"]` / `["tps"]`），但 Footer / Chat 都不展示，独立性能条也已删除；要显示需在 Footer 加字段（`_footer_tail()` / `render_footer_bar()` 增参）。另外 TTFT 只对流式请求有值（非流式恒为空、不伪造），TPS 也只在有输出 token 与生成耗时时才算得出来。
2. **费用已接（按网关单价估算，不是账单）**：W5 起 `_estimate_round_cost()` 用 `prompt_price` × 输入 token + `completion_price` × 输出 token 估每轮，`_add_cost()` 做会话累计，Footer 右侧显示如 `$0.00051`（4–6 位小数）。**这是估算值，不等于 Magpie 用量页账单**；单价缺失或本轮 usage 缺失时整段省略（不写 `$0.00`）。
3. **上限已接（模型元数据优先）**：`_context_limit()` 优先级 = `agent.provider.get_model_info().context_window`（60s 缓存）→ `CONTEXT_WINDOW` → 未知。实测 `pdd/deepseek-v4.1-flash-1017` 为 1M，Footer 显示 `≡ █░░ 0.3% · 3.3k/1M`；两者都没有时只显示 `≡ <已用>`，不显示百分比与 `/limit`。
4. **真机回归缺口**：PyInstaller 打包产物与 Windows 老 conhost（truecolor 降色、光标形状）未回归，需在 Windows Terminal / ConPTY 与打包后 exe 上各跑一轮。
5. **L3 未做**：鼠标区域 `[Copy]`、工具折叠卡片 / 预览面板、thinking 分级色、代码块标题栏内嵌 Copy、spinner 字符组与滚动条细节。
6. **窄屏 Header**：宽度 < 70 时 Header 退化纯文本（L1 三档规则未改），布局仍按 12 行占位，因此该宽度下窄屏会留空白；多行输入（`Shift+Enter` / `↑ n more`）也未做，Editor 仍 `multiline=False`。
7. **兼容函数**：`render_editor()`（静态快照）与 `render_perf_strip()`（L1 单测）都保留但不在生产路径；改渲染时两套要分别维护。
8. **资源分区不进全屏首屏**：`_meta_sections()` / `_skill_warnings()` 只在非 TTY 的 L1 打印路径渲染，L2 四段布局没有分区与警告树段；全屏下用 `/skills`、`/prompts` 查列表。若要把分区放进 Chat 首屏，需在 `cli/messages.py` 加一条 system 消息源。

## 五、遗留问题（已收口）：test_l2_acceptance 入口名探测

回填当时 `tests/test_l2_acceptance.py` 的合同用例（29 个方法 / 63 个 subTest）**全部 skip**，原因都是入口名探测未命中（不是功能缺失）。**该问题已在后续批次收口**：探测模块表补上 `cli.l2layout`、入口名改为 `plan_layout`，用例收敛为 30 个并全部通过（`Ran 30 tests ... OK`），全量为 `Ran 885 tests ... OK`（0 skip）。当时的不一致清单留作记录：

| 探测名（测试侧） | 实现实际入口 |
| --- | --- |
| `compute_layout(...)`（候选模块 cli.app / cli.completion / cli.render / cli.layout / cli.ui / cli.fullscreen / cli.constants / cli.sizes） | `cli.l2layout.plan_layout(width, height)` —— 模块 `cli.l2layout` 不在候选列表 |
| `render_chat*`（候选含 `cli.messages`） | `cli.messages.chat_lines()` / `MessageScreen` |
| `build_fullscreen_application` 等构建入口 | `build_prompt_application(full_screen=True)` |
| 状态对象 `ChatState` / `MessageState` / … | `cli.messages.Transcript` |

这批 subTest 覆盖的同一批行为已由 132 个 `test_l2_*` 用例覆盖并通过；收口采用的是第二种方式（测试契约改成真实入口名并补上 `cli.l2layout` 候选模块），现在 30 个合同用例也直接通过。

## 六、复现命令

```powershell
# 全量离线回归（收口后 885 项，0 skip）
python -m unittest discover -s tests -q

# L2 各层用例
python -m unittest tests.test_l2_ui_layout tests.test_l2_ui_messages tests.test_l2_ui_footer -v   # 布局 / 消息 / Footer（74 项）
python -m unittest tests.test_l2_ui_stream tests.test_l2_stream tests.test_l2_ui_keys tests.test_l2_ui_threads -v   # 流式 / 键位 / 线程（58 项）

# 四段高度计划（短终端降级）
python -c "from cli.l2layout import plan_layout; [print(h, plan_layout(120, h)) for h in (12, 14, 20, 24, 40)]"

# 非 TTY 纯文本降级（临时数据目录，不碰仓库 data/）
$env:DATA_DIR="$env:TEMP\pa-smoke\data"; $env:APPDATA="$env:TEMP\pa-smoke\appdata"; $env:NO_COLOR="1"
printf '/exit\n' | python main.py | more
```

## 七、回归记录

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 全量单测 | `python -m unittest discover -s tests` | **Ran 885 tests ... OK**（0 失败 0 错误 0 skip，约 66s；回填当时是 547 项含 63 个 subTest skip） |
| L2 布局 / 消息 / Footer | `tests.test_l2_ui_layout` 32 + `tests.test_l2_ui_messages` 27 + `tests.test_l2_ui_footer` 15 | 74 项通过 |
| L2 流式 / 键位 / 线程 | `tests.test_l2_stream` 21 + `tests.test_l2_ui_stream` 16 + `tests.test_l2_ui_keys` 9 + `tests.test_l2_ui_threads` 12 | 58 项通过 |
| L2 合同用例 | `tests.test_l2_acceptance` | **30 项通过**（入口名已对齐，见「五」） |
| 非 TTY 冒烟 | `printf '/exit\n' \| python main.py` | 22 行纯文本、ESC 0、退出码 0 |
| 真机 | Windows 终端，一轮真实对话 | 顶栏钉住、`✓ done 6s`、`⬆3.7k`、`⬇57`、`≡ 3.8k` |

L1 的 386 项在本次改动后仍全绿（`test_ui_v3_l1` 43、`test_ui_v4` 23、`test_splash_v3` 20 等均通过），符合「L2 不能弄红 L1」的要求。