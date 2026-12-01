# v4 阶段 IV-L1 验收说明（UI v3 行式渲染）

依据 `SPEC-UI-replica-v3.md` 第 15 节「L1 验收」清单（14 条），条款展开见该规格第 3–10 节；分层口径见第 1.2 节。第一批（标题行 + Hero + 三列状态栏 + 性能条骨架 + 主题令牌层）的实测记录见 [阶段 IV 验收](acceptance-phaseIV.md)，本文只覆盖 v3 L1。

文档状态：**已回填（2026-12-01，L1 合入 main 后；输入框改为真实 prompt_toolkit 控件后再校一次）**。逐条结果来自 `tests/test_ui_v3_l1.py`（43 例）、`tests/test_ui_v4.py`（23 例）、`tests/test_splash_v3.py`（20 例）、`tests/test_i_a_completion.py`（12 例，其中 4 条为输入控件回归）与全量 386 项离线回归（Windows / Python 3.12.10，`Ran 386 tests ... OK`）。结果列取值：通过 / 部分 / 不通过 / 不适用；「证据」列给用例名或命令输出摘要，「附注」写该条的边界与已知限制。

## 一、逐条结果

| # | 验收项（v3 第 15 节 L1） | 结果 | 证据（用例名 / 命令输出摘要） |
| --- | --- | --- | --- |
| 1 | Header 总高 12 行；标题位为品牌名 + 版本号；列宽满足第 4.3 节算法 | 通过 | `test_ui_v3_l1.HeaderTests.test_header_is_twelve_lines_at_120`（12 行、顶/底圆角、每行显示宽 120）、`test_title_slot_has_brand_and_version`（标题位含 `私人助理` + `v<read_version()>`，且无其它字符）、`test_column_widths_at_100`（left 68 / right 27）、`test_column_widths_at_120`（left 87 / right 28，上限 28 生效）、`test_header_renders_verticals_with_rounded_corners`；另有 `test_ui_v4.HeaderTitleTests.test_wide_header_is_twelve_lines` 复核 |
| 2 | Logo 为 7 行、12 列、4 行图形，颜色只走 `accent` 令牌 | 通过 | `HeaderTests.test_logo_is_seven_rows_of_twelve_with_four_glyph_rows`（7 行、每行 12 列、非空行恰为第 3–6 行、命中行含 `accent` 的 `38;2;` 片段）；`test_ui_v4.HeaderLayoutTests.test_logo_uses_accent_token` |
| 3 | Welcome 卡片命令只显示名称；描述不出现在卡片列 | 通过 | `HeaderTests.test_welcome_card_lists_command_names_only`（命令名 ≤ 4 条，并逐条断言 `COMMAND_HELP` 的描述文本不出现在 Header）、`test_header_omits_session_state`（待办/轮次不进 Header） |
| 4 | Skills / Prompts / Extensions 有真实数据时显示；空注册表才隐藏 | 通过 | 渲染：`SectionTests.test_names_are_comma_separated_on_one_line`、`test_empty_sections_are_hidden`（空注册表无标题行）、`test_overflow_shows_plus_count`、`test_label_is_dim_and_names_are_accent`；接线：`cli/app.py::_meta_sections()` 取 `scan_skills()` / `scan_prompts()` / `list_mcp_servers()`（经 `_mcp_extensions()`） |
| 5 | Skill warnings 汇总行与明细行颜色、缩进符合第 5.3 节 | 通过 | `WarningTreeTests.test_summary_line_and_detail_indentation`、`test_summary_uses_warning_color`、`test_skipped_entry_is_marked_dim`、`test_empty_warnings_are_hidden`；数据源 `cli/app.py::_skill_warnings()`（解析 `scan_skills()` / `scan_prompts()` 的同名冲突 warning） |
| 6 | 用户消息 `#213b49` 底色、padding、右下 `[Copy]` | 通过 | `MessageTests.test_user_message_full_width_background_with_padding`（每行 `48;2;33;59;73`、左右各 1 空格、铺满 40 列、底色复位）、`test_user_message_copy_is_bottom_right`（`[Copy]` 恰 1 处且在最后一行右端）、`ThemeTokenTests.test_user_message_uses_user_message_bg` |
| 7 | 助手消息无标题头、常规字重；Markdown 颜色来自令牌 | 通过 | `MessageTests.test_assistant_message_has_no_bold_or_header`（无 `\x1b[1m`、无 `私人助理` 标题头、无底色）、`test_assistant_message_dims_nothing_padded`（正文不套 muted/dim）；Markdown：`cli/render.py::render_assistant_message` 走 `md_heading` / `md_code` / `md_code_block` / `md_link` 等令牌，取值由 `ThemeTokenTests.test_v3_tokens_exist_with_exact_values` 逐项核对（附注：未见逐元素色值断言） |
| 8 | 工具摘要为次要色单行，不插成对话气泡 | 通过 | `ThemeTokenTests.test_tool_lines_only_use_tool_backgrounds`（只用 `tool_pending_bg` / `tool_success_bg` / `tool_error_bg`，且不出现 `bg` 全屏底色）；单行由 `tool_call_line()` / `tool_result_line()` 返回无换行字符串保证（附注：单行本身无独立断言） |
| 9 | Editor 静态圆角边框、提示符、左缩进、placeholder；非 TTY 裸输入 | 通过 | TTY 真实控件：`test_i_a_completion.InputControlTests.test_frame_is_rounded_and_menu_is_a_float`（`Frame` 内含 `╭╮╰╯─│` 全套框字符、菜单挂在 `FloatContainer`）、`test_completion_menu_stays_next_to_input`（浮层只有 1 个且 `top > 0`，贴在框下而不是屏幕底部）、`test_ctrl_d_exits_with_eof`（空输入 Ctrl+D 抛 `EOFError`）、`test_ctrl_c_interrupts`（Ctrl+C 抛 `KeyboardInterrupt`）；静态渲染保留：`EditorTests.test_editor_has_rounded_frame_prompt_and_inset`（圆角、`│ > `、左缩进 2 列、`EDITOR_FRAME_LEFT_INSET == 2`）、`test_editor_working_state_shows_spinner_text`；非 TTY 见「特别记录」第 3 条 |
| 10 | TTFT / TPS 有数据时显示；缺字段省略；上下文上限未知时不显示假百分比 | 通过 | `MetricsTests.test_perf_strip_shows_ttft_and_tps`、`test_perf_strip_omits_missing_fields`（无 TTFT/TPS 不显示、缺 output 不出 TPS、`0` 不显示、空输入返回空串）、`test_unknown_context_limit_hides_percentage`（只显示 `≡ 已用`，无 `%` 与 `/limit`）、`test_context_over_70_percent_uses_warning_color`、`test_context_over_90_percent_uses_error_color`、`test_context_normal_range_has_no_warning` |
| 11 | Footer L1 不重复堆叠历史整块；字段使用本仓库真实数据 | 通过 | `FooterDedupTests.test_identical_state_prints_footer_once`（相同状态整块仅 1 次、每轮 1 条状态行、其余为单行）、`test_state_change_refreshes_footer`（状态变化只刷新首行，整块仍 1 次；该用例曾被签名含 `state` 的实现打破，`cbf87e7` 修复后通过）；字段来源 `cli/app.py::_footer_kwargs` / `_footer_bar`（`read_version()`、`_context_limit()`、`_usage_snapshot()`、`_git_branch()`、`_pending_todo_count()`、`_model_line()`、`_env_line()`） |
| 12 | 不输出全屏背景填充；所有颜色来自主题令牌 | 通过 | `ThemeTokenTests.test_no_fullscreen_background_in_surfaces`（Header / 分区 / 警告树 / 助手 / 性能条 / Footer / Editor 均无背景 ANSI，且 `bg` 令牌不出现）、`test_tool_lines_only_use_tool_backgrounds`、`test_no_color_renders_zero_ansi_everywhere`；`test_ui_v4.NoColorAndThemeTests.test_render_source_has_no_hardcoded_ansi`、`test_style_methods_use_theme_tokens`、`test_theme_tokens_are_consistent`、`test_token_table_covers_every_token` |
| 13 | 宽屏双列、中屏堆叠、窄屏纯文本；`NO_COLOR` / 管道模式可读 | 通过 | `HeaderTests.test_header_is_twelve_lines_at_120`（宽屏双列）、`test_medium_header_stacks_card_under_logo`、`test_narrow_header_is_plain_text`；`test_ui_v4.HeaderTitleTests.test_non_tty_header_has_no_box`、`test_ui_v4.FooterBarTests.test_narrow_footer_is_compact`、`test_ui_v4.FooterBarTests.test_medium_footer_keeps_tokens_without_truncation`、`test_ui_v4.NoColorAndThemeTests.test_no_color_means_zero_ansi_everywhere`（含「开着色时确有 ANSI」的反向断言）、`test_ui_v4.NoColorAndThemeTests.test_ansi_present_when_color_enabled`；`test_splash_v3.OneShotModeTests.test_one_shot_mode_has_no_splash_and_no_footer`；宽度工具 `WidthTests` 5 例（CJK 计 2 列、忽略 ANSI、截断不劈开中文、折行保持整字、pad 按显示宽） |
| 14 | 离线回归全绿：`compileall`、`unittest discover`、node 插件自检、dry-run、离线 E2E、故障注入、provider 自测、打包 dry-run | 通过 | 见「六、回归记录」：`Ran 386 tests ... OK`、`node --test` 5 pass / 0 fail、其余 6 条命令退出码 0（E2E 打 `E2E_OFFLINE_OK`、故障注入打 `FAULT_INJECTION_OK`） |

14 条结论：**通过 14 / 部分 0 / 不通过 0 / 不适用 0**。第 7、8、9 条的附注是「证据粒度」说明（用例未逐元素断言），不是功能缺口。

## 二、特别记录

1. **非流式请求没有 TTFT，按规格省略。** `agent/llm.py` 的指标快照保留了 `ttft_s` 计算路径（`_record_metrics(first_content_at=...)`），但当前客户端只发非流式请求，调用点固定传 `first_content_at=None`，注释与实现都按 v3 9.1「没有首块事件就省略、不伪造」处理。因此真实运行只显示 TPS 与耗时；TTFT 的渲染能力由 `test_perf_strip_shows_ttft_and_tps`（显式传 `ttft_s`）与 `test_perf_strip_omits_missing_fields`（缺字段省略）覆盖。
2. **上下文上限只有 `CONTEXT_WINDOW` 一档。** `agent/config.py::get_context_window()` 只读环境变量 `CONTEXT_WINDOW`（默认 `None`），模型元数据来源尚未接入，v3 9.3 的「模型元数据 → 显式配置 → 默认值」目前只剩中间一档；`cli/app.py::_context_limit()` 兼容 `context_window` / `context_limit` / `max_context_tokens` 三个字段名。未设置上限时 Footer 只显示已用 token，不显示百分比与 `/limit`（`test_unknown_context_limit_hides_percentage`），不反推假上限。
3. **Editor 在 TTY 下是真实输入控件，非 TTY 裸输入。** TTY 下 `cli/app.py::_LineReader` 直接用 `cli/completion.py::build_prompt_application`（`Frame` + `BufferControl`，补全菜单是 `FloatContainer` 浮层，底部工具栏同一个 `Application`），不再预打印静态框；非 TTY、管道、一次性模式以及 `unittest` / `pytest` 进程内一律裸 `input()`，不画框（`cli/app.py::_interactive_input_enabled()`）。prompt_toolkit 初始化失败时打 WARNING 并永久降级。
4. **L2 全屏 TUI 与 L3 细节未做。** 见「四、本批不验收」；Header / Footer 仍是字符串渲染层（`print` + scrollback），Editor 是 prompt_toolkit 行内控件（不接管全屏布局），没有固定窗格、滚动区或鼠标区域。

## 三、已知限制与未接线项

1. 费用 `cost_usd`：`render_footer_bar(cost_usd=...)` 支持展示（`$0.000`），但 `cli/app.py::_footer_kwargs()` 目前固定传 `None`，真实运行不显示费用，符合「没有费用就省略」的规则，但没有网关费用来源。
2. 上下文上限：只有 `CONTEXT_WINDOW` 一档（见特别记录 2）；模型元数据未接。
3. TTFT：只对将来的流式调用有意义；当前非流式请求恒为空（见特别记录 1）。
4. `↑ n more` / `↓ n more` 边框预留位只在静态渲染（`render_editor()`）里留着；TTY 真实控件是单行输入（`multiline=False`），多行编辑与滚动属 L2。
5. `render_editor()` 静态渲染函数保留，但 TTY 下不再由 app 调用：REPL 的输入框是 prompt_toolkit 控件，`render_editor()` 只用于非 TTY 快照 / `tests/test_ui_v3_l1.py::EditorTests` / 截图自检。两者需分别维护（框字符与左缩进常量各一份）。
6. `↑↓` 方向键（历史回溯与补全候选移动）在自动化终端里只能用 VT100 管道验证（`create_pipe_input()` 送转义序列 / 控制字符），真机行为由真实按键驱动，用例不覆盖真实键盘与终端模拟器的差异。
7. 浅色 / 高对比主题：仍只有深色基准一套令牌包。
8. Windows 老 conhost 的 truecolor 降色未做真机回归（离线用例覆盖不到），需在 Windows Terminal / ConPTY 复核。
9. 分区超宽的最终形态是「先换行续排，两行仍放不下时以 `+N` 省略」（`test_overflow_shows_plus_count`），不是无限换行。

## 四、本批不验收（不在 L1 范围）

### L2 全屏 TUI（未做）

- Header 固定、对话区可滚动、Footer 固定 3 行、Editor 固定底部；
- 流式回复自动追加并滚到底、working spinner 随开始 / 结束更新；
- 性能字段进入 Footer 并删除独立性能条；
- 补全、历史记录、Ctrl+C / Ctrl+D 在全屏模式保留；
- 非 TTY / 一次性模式仍走纯文本降级；
- Windows 打包后尺寸、光标、颜色、滚动回归。

### L3 细节（未做）

- `[Copy]` 鼠标区域可点击或等效复制入口；
- 工具调用折叠卡片与预览面板；
- thinking 分级颜色按状态切换；
- 代码块标题栏内嵌 Copy、spinner / 滚动条 / 窄屏截断细节。

## 五、复现命令

```powershell
# 离线回归（核心 8 条 + 两个测试子集）
python -m unittest discover -s tests -v          # 386 项
python -m unittest tests.test_ui_v3_l1 tests.test_ui_v4 tests.test_splash_v3 -v   # UI v3/L1 相关用例（86 项）
python -m unittest tests.test_i_a_completion -v   # 补全与输入控件（12 项，含圆角框 / 浮层位置 / Ctrl+D / Ctrl+C）
python -m compileall -q agent tools cli scripts tests main.py
node --test magpie-plugin/personal-agent.test.mjs   # 插件自检 5 项
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run

# 渲染快照（非 TTY 下用 PERSONAL_AGENT_UI + COLUMNS 模拟宽屏；路径用家目录占位符，不写本机绝对路径）
$env:PERSONAL_AGENT_UI="rich"; $env:NO_COLOR="1"
python -c "from cli import render; print(render.render_header(version='0.1.0', model_line='provider/model', cwd='~/proj', width=120))"
python -c "from cli import render; print(render.render_perf_strip({'ttft_s':0.42,'tps':37.5,'duration_s':1.2,'input':100,'output':50}))"
python -c "from cli import render; print(render.render_editor('输入消息', width=60))"

# 无色核对（ESC 计数应为 0）
$env:NO_COLOR="1"; $env:PERSONAL_AGENT_UI="plain"
python -c "from cli import render; s=render.render_user_message('测试', width=80); print(s.count(chr(27)))"
```

`render_header` / `render_editor` / `render_perf_strip` / `render_user_message` 的参数名已按合入实现核对（`cli/render.py`，签名见各函数 def 行）。`render_editor()` 渲染的是**静态框快照**（非 TTY 自检用）；TTY 下的真实输入控件由 `cli.completion.build_prompt_application()` 提供（`Frame` + `BufferControl` + `FloatContainer`），参数为 `registry / history / toolbar / placeholder / prompt / input / output`。

## 六、回归记录

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 全量单测 | `python -m unittest discover -s tests` | **Ran 386 tests ... OK**（0 失败 0 错误 0 跳过，约 45s） |
| UI 用例 | `python -m unittest tests.test_ui_v3_l1 tests.test_ui_v4 tests.test_splash_v3` | 43 + 23 + 20 = **86 项通过** |
| 输入控件用例 | `python -m unittest tests.test_i_a_completion` | **12 项通过**（含圆角框 / 浮层位置 / `Ctrl+D` / `Ctrl+C` 四条） |
| 字节码编译 | `python -m compileall -q agent tools cli scripts tests main.py` | 退出码 0 |
| 插件自检 | `node --test magpie-plugin/personal-agent.test.mjs` | tests 5 / pass 5 / fail 0 |
| 离线 dry-run | `python scripts/dry_run.py` | 退出码 0 |
| 离线 E2E | `python scripts/e2e_offline.py` | 退出码 0，末行 `E2E_OFFLINE_OK` |
| 故障注入 | `python scripts/fault_injection.py` | 退出码 0，末行 `FAULT_INJECTION_OK` |
| provider 自测 | `python scripts/selfcheck_provider.py` | 退出码 0 |
| 打包 dry-run | `python scripts/build_exe.py --dry-run` | 退出码 0，末行 `== dry-run：不构建 ==` |

环境：Windows / Python 3.12.10；`NO_COLOR=1`、`PYTHONUTF8=1` 下运行。lens 诊断：仅 1 条依赖名拼写误报（非问题），其余文件无发现。