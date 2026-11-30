# CLI v2 阶段 B 验收说明（实际结果）

依据 `SPEC-CLI-v2.md` 第 4.1–4.6 节核对 Magpie provider、会话模型切换与配置项。`agent/provider.py`、`agent/config.py` 的 Magpie 字段在合并提交 `2b883b2` 已进入 main，本文记录**合并后实际执行的结果**。

## 复现命令

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_provider_v2 tests.test_config -v
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v
D:\私人agent\.venv\Scripts\python.exe -c "from agent import provider; ms=provider.list_models(); print(len(ms), ms[:3])"
```

离线用例共 10 项（`test_provider_v2` 7 项 + `test_config` 中 Magpie 相关 3 项）全部通过；全量 `unittest discover -s tests` 为 69 项通过、0 失败、0 错误。

## 阶段 B 验收项

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| Magpie 配置缺省值与环境覆盖 | 通过 | `tests.test_config.MagpieConfigTests.test_magpie_config_defaults_and_environment_overrides`：缺省 `http://127.0.0.1:3425/v1`、占位 Key、空 `DEFAULT_MODEL`，环境变量可覆盖。 |
| 模型列表字段归一化（`id`/`name`/`model`） | 通过 | `tests.test_provider_v2.ProviderV2Tests.test_list_models_normalizes_id_name_and_model_fields`，HTTP 由 mock 拦截。 |
| 空模型列表 | 通过 | `test_list_models_empty_list`：`{"data": []}` → 空列表。 |
| 网关非 200 / 非法 JSON 可读报错 | 通过 | `test_list_models_non_200_and_bad_json_raise_readable_errors`。 |
| 模型优先级 会话 → `DEFAULT_MODEL` → `AGENT_MODEL` | 通过（单测 + 真实网关） | `test_resolve_model_priority_active_then_default_then_legacy`、`test_resolve_model_uses_active_before_default`、`test_resolve_model_fails_readably_when_all_sources_empty`；真实运行中未切换时使用 `DEFAULT_MODEL=pdd/deepseek-v4.1-flash-1017`，`/model` 之后请求改用 `dsh/deepseek-v4.1-flash`（见下一行日志）。 |
| 会话模型设置 trim 与拒绝空白 | 通过 | `test_set_active_model_trims_and_rejects_empty`。 |
| `/models` 真实网关拉取 | 通过 | 2026-11-30 16:00 实测 `GET http://127.0.0.1:3425/v1/models` 返回 200，`agent.provider` 日志 `count=429`，`/models` 输出“可用模型（429 个）”。 |
| `/model <id>` 切换后请求改用新模型 | 通过 | 交互模式：`/model dsh/deepseek-v4.1-flash` → 状态栏更新 → `/model` 显示“来源：会话切换” → 下一轮日志 `agent.llm \| 模型请求开始 model=dsh/deepseek-v4.1-flash messages=6 tools=6`，回复正常返回。 |
| `/models` 失败时提示可读、不抛栈 | 通过（仅单测/离线） | provider 异常已转可读消息，CLI 侧 `cli/commands.py` 捕获并输出提示；未在真实网关上断网演练。 |
| 本机地址绕过系统代理、协议按配置原样使用 | 通过 | `provider.is_local_base_url` + `trust_env=False`；真实请求 `http://127.0.0.1:3425/v1` 直连成功，未强制 HTTPS。 |
| `.env.example` 配置项与代码一致 | 通过 | 逐项比对 `agent/config.py`（13 项）、`agent/memory/history.py`（`HISTORY_MAX_ENTRIES`）、`cli/render.py`（`PERSONAL_AGENT_DEBUG`/`NO_COLOR`/`COLOR`）；`MAGPIE_CALLER_ID` 见下方缺口。 |

## 缺口（代码待办，本轮未改代码）

- `MAGPIE_CALLER_ID`：`.env.example` 与 README 已登记（默认 `personal-agent`，供 Magpie 用量页归类），但当前 `agent/config.py` 与 `agent/provider.py` 尚未读取该变量，也没有把它作为请求头等任何形式发给网关。要让默认值真正生效，需要在 config 增加字段并在 llm/provider 请求中带上；在此之前设置该变量不改变任何行为。
- `/model` 切换只影响当前进程（规格 4.4），重启后回到 `DEFAULT_MODEL`，实测行为一致，不作为缺陷。