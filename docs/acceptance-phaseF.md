# CLI v3 阶段 F 验收说明（实际结果）

依据 `SPEC-CLI-v3.md` 第 4.1–4.5 节核对 CLI 外观（日志分流、启动页、欢迎面板、状态栏、配置展示）。`cli/render.py`、`cli/app.py`、`cli/commands.py` 与 `agent/logging_setup.py` 已在合并提交 `64bfb44` 进入主线，以下结果为**实测输出**加**现有用例**，不再写规格预期。

复现命令（worktree 根目录，使用已装依赖的 `D:\私人agent\.venv`）：

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_f1_logging tests.test_f5_config_command -v
D:\私人agent\.venv\Scripts\python.exe main.py        # 交互模式看 splash / 面板 / 状态栏
D:\私人agent\.venv\Scripts\python.exe main.py "你好"  # 一次性模式：不应出现 splash
```

最近一次执行（2026-11-30 16:35–16:36，本机 Magpie 在 3425 在线）：

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| F1 INFO 及以下只落文件 | 通过 | 用例 `tests.test_f1_logging.LoggingSplitTests.test_info_goes_to_file_only`、`test_debug_absent_from_console_when_disabled`；实测管道运行交互模式，控制台无任何 `2026-11-30 … INFO …` 行，而 `DATA_DIR/agent.log` 内有 6 行 INFO 记录（`agent.memory.todos`、`agent.graph` 等）。 |
| F1 WARNING/ERROR 仍进控制台 | 通过 | 用例 `test_warning_goes_to_both`、`test_error_goes_to_console_and_file`。 |
| F1 调试开关 | 通过 | 用例 `test_debug_flag_enabled_still_writes_debug_to_file`；`PERSONAL_AGENT_DEBUG=1` 时工具原始 JSON 打到控制台（`test_debug_captured_by_file_not_console` 核对关闭态的对照）。 |
| F1 控制台无堆栈、无 ANSI 泄漏 | 通过 | 用例 `ConversationConsoleTests.test_conversation_console_output_has_no_log_lines`、`test_conversation_console_has_no_ansi_codes`；实测 `NO_COLOR=1` 管道输出无 `\x1b[` 转义。 |
| F1 密钥不落日志 | 通过 | 用例 `test_mask_secret_hides_full_key`。 |
| F2 交互模式打印启动页 | 通过（实测） | 运行 `main.py` 输出 ASCII logo、标语“随和陪伴型私人助理 · 工作干脆，闲聊放松”、关键信息行“模型: pdd/deepseek-v4.1-flash-1017 · 目录: <cwd> · 待办: 0”、命令速览 `/help /models /model /usage /todos /memory /config /clear /exit`。 |
| F2 一次性模式不打启动页 | 通过（实测） | `main.py "八个字内回一句"` 只输出回复 `助理：老大，我在，你说。`，无 logo/面板/状态栏。 |
| F2 窄终端精简为两行 | 通过（实测） | `COLUMNS=46` 调用 `render_splash` 得到两行：`🤖 私人助理 · 模型: … · 待办: 2` 与标语 + `/help` 提示。 |
| F2 启动页不含鉴权信息 | 通过（实测） | 启动页只出现模型名、目录、待办数与命令名，无网关地址、无 `MAGPIE_API_KEY`。 |
| F3 面板分区展示会话状态与命令 | 通过（实测） | 实测输出两块：`会话状态`（模型 / 目录 / 待办 / 轮次）与 `命令（输入 /help 查看全部）`（9 条命令及说明）。 |
| F3 命令文案与 `/help` 同源 | 通过（实测） | 面板与 `/help` 输出逐条一致，均取自 `cli.commands.COMMAND_HELP`；用例 `tests.test_f5_config_command.ConfigCommandTests.test_help_lists_config_command` 验证新命令进入同一清单。 |
| F3 未解析模型/未配置时给可读提示 | 通过（实测） | 清空 `DEFAULT_MODEL` 后启动，面板追加一行“提示：尚未设置 DEFAULT_MODEL，当前用兼容默认模型；可先 /models 查看，再用 /model <id> 切换。”，不抛栈、不退出。 |
| F4 状态栏字段顺序 | 通过（实测 + 用例） | 实测 `🤖 私人助理 \| 模型: pdd/deepseek-v4.1-flash-1017 \| 目录: <cwd> (tanghuo1/pi-docs) \| 待办: 0`；顺序用例 `tests.test_cli_v2.StatusBarTests.test_status_bar_contains_fields_in_spec_order`。 |
| F4 git 分支自动探测、不可用时省略 | 通过（实测） | worktree 内自动带出 `(tanghuo1/pi-docs)`；`detect_git_branch` 异常/非仓库时返回 `None` 并省略分支。 |
| F4 token 字段 | 通过（已接通） | `render_status_bar(..., tokens=…)` 输出末段 `\| tokens: <n>`；`cli/app.py` 已将网关用量接到状态栏，实测（exe，2026-11-30 17:02）单轮显示 `\| tokens: 1106`，第二轮为 `\| tokens: 1117（会话 2223）`；构建机同口径实测单轮 `tokens: 1186`、两轮会话累计 2374。网关未返回用量时该字段仍省略，不显示假数字。 |
| F5 `/config` 展示运行配置并掩码 Key | 通过（实测 + 用例） | 实测 `/config` 输出：网关地址 `http://127.0.0.1:3425/v1`、`API Key：magp****holder`、当前会话模型（默认）、默认模型、日志级别 `INFO`、数据目录、历史上限 `10`；用例 `test_config_shows_gateway_and_masks_key`、`test_config_shows_model_log_level_data_dir_and_history_limit`、`test_config_masks_short_key_entirely`、`test_config_masks_legacy_openai_key_only`、`test_config_without_any_key_is_readable`、`test_config_shows_current_and_default_model`。 |
| F5 首启提示不强制向导 | 通过（实测） | 缺 `DEFAULT_MODEL` 时只在面板/首启提示里给出引导语，仍进入 REPL；命令行参数与环境变量优先，未插入交互式向导。 |

## 说明

- `tests.test_f1_logging`（12 项）与 `tests.test_f5_config_command`（7 项）全绿；全量 `unittest discover -s tests` 当前 **261 项**全部通过（2026-12-01 复验；本条早先写下的 120 项是当时基线）。
- F2/F3/F4 没有独立用例文件，本轮以真实运行输出为证据（上面标“实测”的条目）；后续如需回归保护，建议补 `render_splash` / `render_welcome_panel` / `render_status_bar(tokens=…)` 的快照用例。
- 状态栏 token 已接通，`/usage` 命令也已接线（本轮验收时两者均可用，见 `docs/acceptance-phaseG.md` 的 G2 与 `docs/acceptance-phaseH.md`）。