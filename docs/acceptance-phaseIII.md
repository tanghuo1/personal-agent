# v4 阶段 III 验收（Plan 模式 / 权限分级 / 子代理）

依据 W3 批次（`/plan` 计划模式、全局权限分级、轻量子代理）与用例 `tests/test_w3_plan_subagent.py`；权限闸门的逐条细节（confirm 协议、只读白名单等）见 [W1–W2 附加验收](acceptance-extra.md)。逐条结果均为回填值。

文档状态：**已回填（2026-12-02）**。环境 Windows / Python 3.12.10；全量 `Ran 885 tests ... OK`。结果列：通过 / 部分 / 不通过。

## 一、Plan 模式（`/plan` / `/apply`）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `/plan` 进入计划模式并给出可读提示；`/apply` 退出回普通模式；两条都进 `/help` | 通过 | `cli/commands.py::cmd_plan()` / `cmd_apply()`、`PLAN_ENTERED_MESSAGE`；用例 `plan_command_enters_plan_mode`、`apply_command_restores_normal_mode`、`plan_and_apply_are_listed_in_help` |
| 计划模式过滤**下发 schema**：写文件 / 执行命令 / 待办写入工具模型看不到 | 通过 | `tools/registry.py::get_tool_schemas(mode="plan")`；`plan_mode_does_not_send_mutating_schemas`、`plan_mode_hides_mutating_tools`、`normal_mode_keeps_mutating_tools` |
| 计划模式在分发闸门**双重拦截**：即使模型直接点名 mutating 工具也被拒（`permission_blocked=plan`） | 通过 | `check_tool_permission(plan_mode=True)`；`plan_mode_rejects_mutating_tool_call`、`plan_mode_blocks_mutating_but_not_readonly` |
| 计划模式追加系统提示约束（先给计划与步骤，等用户 `/apply`） | 通过 | `agent/graph.py` 的 plan 段落；`system_prompt_mentions_plan_only_in_plan_mode` |
| 模式随会话传递到内核（`_run_round` 把 `mode` 传给 `run_agent`） | 通过 | `run_round_passes_plan_mode_to_kernel` |
| Footer 环境行显示「计划模式」（与权限模式并列） | 通过 | `cli/app.py::_env_line(mode)`；`footer_env_line_shows_plan_mode`；全屏 Footer 第 3 行同源 |
| 计划模式是**会话级**：不写配置文件、不改变 `PERMISSION_MODE`；与三档权限可叠加（如 `auto + plan` 仍是只读） | 通过 | `Session.mode` + 进程级回退值（`_write_session_mode()`）；`plan_mode_blocks_mutating_but_not_readonly` |

## 二、全局权限分级（与 Plan 叠加）

| 模式 | 写文件 / 编辑 | `run_shell` | 待办写入 | 后台任务 |
| --- | --- | --- | --- | --- |
| `readonly` | 一律拒绝 | 一律拒绝 | 拒绝 | 拒绝 |
| `ask`（默认） | 需 `confirm=true`（先向用户说明再重试） | 只读白名单免确认，其余需 `confirm=true` | 放行（非高风险写） | 需 `confirm=true` |
| `auto` | 放行 | 放行 | 放行 | 放行 |

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 工具风险标记（`mutating` / `confirm_required`）与上表一致，只对高风险写要求确认 | 通过 | `test_w3_plan_subagent.py::mutating_flags_match_design`、`confirm_required_only_for_high_risk_writes`；`tests/test_registry.py` |
| 三档语义在**图级**（不是只有工具自查）生效 | 通过 | `readonly_mode_rejects_write_through_graph`、`ask_mode_write_through_graph_needs_confirmation`、`auto_requires_nothing`（`tests/test_w3_plan_subagent.py`） |
| `needs_confirmation` 结果带动作、目标与「用户同意后带 `confirm=true` 重试」的提示，模型据此二次调用 | 通过 | `tools/registry.py::check_tool_permission()`、`agent/graph.py` 系统提示段；`tests/test_w1_permission.py`（22 例） |

## 三、子代理 `spawn_subagent`

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 工具已注册且**非 mutating**（不触发权限确认），参数只有 `task` | 通过 | `tools/registry.py` `spawn_subagent` spec；`spawn_subagent_is_registered_and_not_mutating`、`invalid_params_fail_readably` |
| 只读工具子集：`readonly_tool_names(exclude={"spawn_subagent"})`，子代理不能写文件、不能执行命令、不能派生 | 通过 | `agent/subagents.py::subagent_allowed_tools()`；`subagent_returns_reply_with_readonly_tools` |
| 最大深度 1：子代理内再调 `spawn_subagent` 被拒并给可读原因 | 通过 | `SUBAGENT_MAX_DEPTH = 1`；`depth_limit_blocks_nested_spawn` |
| 超时 60 秒（`SUBAGENT_TIMEOUT` 可调，上限仍 60）：超时放弃并返回可读错误，主对话继续 | 通过 | `DEFAULT_SUBAGENT_TIMEOUT / MAX_SUBAGENT_TIMEOUT = 60`；`timeout_degrades_to_readable_error` |
| 异常 / 空回复 / 超时都不抛栈，转成 `ok:False` 可读结果 | 通过 | `exception_degrades_to_readable_error`、`empty_reply_degrades_to_readable_error` |
| 子代理不落主历史（`persist_history=False`），只把最终回复作为工具结果返回主会话 | 通过 | `subagent_does_not_persist_history`；`spawn_through_graph_returns_subagent_reply` |

## 四、用例计数

| 模块 | 用例数 | 覆盖 |
| --- | --- | --- |
| `tests/test_w3_plan_subagent.py` | 32 | 风险标记、三档闸门、plan 过滤 / 拦截 / 提示 / Footer、子代理深度 / 超时 / 历史 |
| `tests/test_w1_permission.py` | 22 | confirm 协议细节（与 Plan 叠加时共用同一闸门） |
| `tests/test_registry.py` | 22 | 工具注册、schema 过滤、权限钩子 |

## 五、本批已知限制

1. 计划模式与会话模式都是**进程内会话态**：重启 CLI 或新建会话回到 `normal`，`/chat save` / `/resume` 不保存 `mode`；要长期只读请用 `PERMISSION_MODE=readonly`。
2. `ask` 模式的确认是**模型驱动**的两步调用（`needs_confirmation` → `confirm=true`），终端里没有独立的 y/n 弹窗；模型若不复述就重试，闸门会一直拒绝。
3. 子代理只有只读子集、深度 1、60 秒上限：它更像“只读调研助手”，不能替主会话写文件或跑命令；任务过大时只能拆小重试。
4. 子代理结果只以工具结果回主会话（不落历史、不参与后续轮次上下文），需要保留时让主会话自己摘录。

## 六、与 W4 / W5 的共存口径

- **上限与费用（W5）**：上下文上限优先级 = 模型元数据 `context_window` → `CONTEXT_WINDOW` → 未知（未知只显示已用 token）；费用按网关单价估算并做会话累计，单价或 usage 缺失时省略。Plan 模式只拦 mutating 工具，**不改上限与费用的计算**；子代理走同一模型、同一上限与同一费用口径。
- **权限与 Plan 无需为 W4/W5 改代码**：`run_in_background` 在注册表里标 `mutating=True` + `confirm_required=True`，因此与其它写类工具一样受 `readonly` / `ask`（需 `confirm=true`）/ `plan`（一律拒绝）三道闸门约束；多会话共享同一份全局 `PERMISSION_MODE`（会话只隔离历史、界面消息与会话模型），切换会话不改变权限态；子代理的 `allowed_tools` 只读白名单与权限 / Plan 叠加判定，不另开旁路。换句话说，阶段 III 的权限、Plan、子代理与阶段 V 的后台任务、多会话共存时**不需要改实现**，只需要用户按需组合开关（例如 `PERMISSION_MODE=readonly` + 多会话，或 `auto` + `/plan`）。
- 验证：`tests/test_w4_stagev.py::registry_permission_gate` / `readonly_rejected` / `ask_requires_confirm` / `auto_allows_without_confirm` 覆盖后台任务的权限口径；`tests/test_w3_plan_subagent.py` 的 `plan_mode_blocks_mutating_but_not_readonly`、`allowed_tools_restriction_blocks_other_tools` 覆盖 Plan 与子代理子集。