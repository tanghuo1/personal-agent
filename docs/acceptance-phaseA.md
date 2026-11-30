# CLI v2 阶段 A 验收说明（实际结果）

依据 `SPEC-CLI-v2.md` 第 3.1–3.6、8.2–8.3 节核对 CLI 层与打包。`cli/` 包与 `pyproject.toml` 已在合并提交 `2b883b2` 进入 main，因此本文记录的是**合并后实际执行的结果**，不再是规格预期。

## 复现命令

在 worktree 根目录执行（使用已装依赖的 `D:\私人agent\.venv`）：

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v
D:\私人agent\.venv\Scripts\python.exe -m compileall -q agent tools cli scripts tests main.py
D:\私人agent\.venv\Scripts\python.exe scripts/e2e_offline.py
D:\私人agent\.venv\Scripts\python.exe scripts/fault_injection.py
```

最近一次执行（2026-11-30）：`unittest discover -s tests` **69 项全部通过（0 失败 0 错误）**；`compileall` 无输出（通过）；`e2e_offline.py` 输出 `E2E_OFFLINE_OK`；`fault_injection.py` 输出 `FAULT_INJECTION_OK`。

## 阶段 A 验收项

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 命令名大小写与参数 trim | 通过 | `tests.test_cli_v2.CommandParsingTests.test_command_names_are_case_insensitive_and_arguments_trimmed`：`/MoDeL   id ` 解析为 `model` + `id`。 |
| 未知命令提示 | 通过 | `test_unknown_command_shows_help_hint`：提示含“未识别的命令”与 `/help`。 |
| 一次性模式：成功退出码 0 | 通过（单测 + 真实网关） | 单测 `tests.test_cli_v2.CliRunTests.test_one_shot_mode_returns_reply_and_zero`；真实运行 `python main.py "用一句话说明你能做什么"` 退出码 0，打印回复，日志 `agent.llm ... model=pdd/deepseek-v4.1-flash-1017 ... finish_reason=stop`。 |
| 一次性模式：失败退出码 1 且可读 | 通过（仅单测） | `test_one_shot_failure_returns_one_with_readable_error`：内核抛错时输出可读错误、退出码 1，不进入交互循环。此路径未在真实网关上制造故障演练。 |
| 状态栏字段顺序 | 通过 | `tests.test_cli_v2.StatusBarTests.test_status_bar_contains_fields_in_spec_order`；真实运行输出形如 `🤖 私人助理 \| 模型: pdd/deepseek-v4.1-flash-1017 \| 目录: <cwd> \| 待办: 0`。 |
| `NO_COLOR` 关闭 ANSI | 通过 | `test_no_color_disables_ansi_escape_sequences`；真实运行加 `NO_COLOR=1` 后输出无 ANSI 转义。 |
| `/models` 拉取网关模型列表 | 通过（真实网关） | 交互模式输入 `/models`：`agent.provider ... 网关模型列表拉取成功 url=http://127.0.0.1:3425/v1/models count=429`，随后打印“可用模型（429 个）”。 |
| `/model` 切换在当前会话生效 | 通过（真实网关） | 输入 `/model dsh/deepseek-v4.1-flash` 后状态栏与 `/model` 查询均显示 `dsh/deepseek-v4.1-flash（来源：会话切换）`，下一轮请求日志 `agent.llm ... model=dsh/deepseek-v4.1-flash`，回复正常。 |
| 可安装命令与入口 | 通过（入口已验证，未重装） | `tests.test_packaging_v2.PackagingTests.test_console_script_points_to_main_main` 验证 `personal-agent = main:main`；现成 venv 中 `personal-agent --version` 输出 `personal-agent 0.1.0`。 |
| 依赖声明一致 | 通过 | `test_project_dependencies_match_requirements`：`[project].dependencies` 与 `requirements.txt` 一致。 |

## 未覆盖与说明

- 本 worktree 没有重新执行 `pip install -e .`：共享的 `.venv` 里 editable 安装指向主仓库 `D:\私人agent`，重装会改写该指向。真实网关运行使用 worktree 内 `python main.py`（`cwd` 优先导入 worktree 代码），入口可用性用既有 venv 的 `personal-agent.exe` 验证。
- 一次性失败路径、`TOOL_CALL_LIMIT` 上限、记忆文件损坏等异常场景目前只有离线单测与 `fault_injection.py` 证据，没有真实网关故障演练，不记为在线通过。
- 真实网关模型总数会随网关侧变动：本次实测 429 个，与更早一次记录的 431 个不同属正常现象，引用时应写明观测时间。