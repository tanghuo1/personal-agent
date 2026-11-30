# CLI v2 阶段 A 验收说明

依据 `SPEC-CLI-v2.md` 第 3.1–3.6、8.2–8.3 节记录阶段 A 的验收契约。本说明在 CLI 并行实现合入前按规格列出用例和预期证据；实现合并后重跑并将预期结果替换为真实结果。

## 当前状态

当前分支还没有 `cli/` 包，`main.py` 仍是阶段 1 REPL。`pyproject.toml` 已添加，打包元数据测试和 editable build dry-run 可以验证，但交互/一次性命令行为与安装后完整运行仍须等待 CLI 实现合并后复验。以下用例是阶段 A 验收合同，不表示 CLI 行为已经通过。

| 验收项 | 用例/证据 | 预期结果 |
| --- | --- | --- |
| 命令解析大小写与参数 trim | `tests.test_cli_v2.CommandParsingTests.test_command_names_are_case_insensitive_and_arguments_trimmed` | `/MoDeL   id ` 解析为命令 `model`、参数 `id`；`/MODELS` 解析为 `models`。 |
| 未知命令提示 | `test_unknown_command_shows_help_hint` | 提示包含“未识别的命令”和 `/help`。 |
| 一次性模式成功与失败 | `tests.test_cli_v2.CliRunTests.test_one_shot_mode_returns_reply_and_zero`、`test_one_shot_failure_returns_one_with_readable_error` | 成功调用 `run_agent`、输出文本、退出码 0；内核失败时输出可读错误、退出码 1，不进入交互循环。 |
| 状态栏字段顺序 | `tests.test_cli_v2.StatusBarTests.test_status_bar_contains_fields_in_spec_order` | 显示名、模型、当前目录、pending 待办数依序出现。 |
| `NO_COLOR` 关闭 ANSI | `test_no_color_disables_ansi_escape_sequences` | `NO_COLOR=1` 时状态栏不含 ANSI escape sequence。 |
| 可安装命令 | `tests.test_packaging_v2.PackagingTests.test_console_script_points_to_main_main` | `pyproject.toml` 项目名为 `personal-agent-cli`，console script 为 `personal-agent = main:main`。 |
| 依赖声明 | `test_project_dependencies_match_requirements` | `[project].dependencies` 与 `requirements.txt` 的包版本约束完全一致。 |

实现合并后运行：

```powershell
python -m unittest tests.test_cli_v2 tests.test_packaging_v2 -v
python -m pip install -e .
personal-agent "一次性模式测试"
```

验收通过条件：CLI 模块合入后原 skip 消失；测试通过；`pip install -e .` 安装后 `personal-agent "一次性模式测试"` 可调用。失败或 skip 都必须按真实结果登记，不以规格预期代替验收证据。
