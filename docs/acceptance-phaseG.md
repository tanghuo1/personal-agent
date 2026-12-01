# CLI v3 阶段 G 验收说明（实际结果）

依据 `SPEC-CLI-v3.md` 第 5.1–5.3 节核对 Magpie 接入：调用方标识与鉴权头（G1）、用量数据层（G2）、界面模型选择对接（G3）。G1 在合并提交 `64bfb44`、G2 在合并提交 `9daa5b9`（`agent/provider.py` 的 `get_usage_summary` / `get_usage_requests`）进入主线；本文只记实测与现有用例。

复现命令：

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_g1_provider tests.test_provider_v2 -v
D:\私人agent\.venv\Scripts\python.exe -c "from agent import provider; print(provider.get_usage_summary()); print(provider.get_usage_requests(limit=3))"
D:\私人agent\.venv\Scripts\python.exe main.py "你好"   # 之后再查一次 /usage 数据，看用量是否归到 personal-agent
```

最近一次执行：2026-11-30 16:36，本机 Magpie `127.0.0.1:3425` 在线。

## G1 调用方标识与鉴权头（通过）

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 模型列表请求带 `Authorization` | 通过 | 用例 `tests.test_g1_provider.AuthorizationHeaderTests.test_list_models_sends_bearer_authorization_header`；本地 stub 服务器实测收到 `Authorization: Bearer magpie-personal-agent`、`User-Agent: personal-agent`。 |
| 调用方标识默认 `personal-agent`，可被 `MAGPIE_CALLER_ID` 覆盖 | 通过 | 用例 `test_settings_default_caller_id_is_personal_agent`、`test_settings_caller_id_follows_env`；实测未设置该变量时 `provider.get_gateway_settings().caller_id == "personal-agent"`。 |
| 用量记录按 `agent=personal-agent` 归类 | 通过（实测） | 用量页分项 `agents[]` 出现 `id: personal-agent`；清空标识（旧行为）的请求会落到 `python-httpx` / `local-placeholder` 等名下，对照明显。真实跑一轮对话后 `get_usage_summary()` 的 `calls` 从 18 涨到 20，`get_usage_requests(limit=3)` 最新一条 `time=2026-11-30T16:36:42`、`model=deepseek-v4.1-flash-1017`、`agent=personal-agent`。 |
| 无标识时回退 api_key | 通过 | 用例 `test_authorization_falls_back_to_api_key_when_caller_id_empty`。 |
| 入口配置判断（P2-4） | 通过 | 用例 `tests.test_g1_provider.IsConfiguredTests.test_base_url_and_key_configured_is_true`、`test_configured_without_model_is_true`、`test_base_url_only_is_false`；实测只配 `MAGPIE_BASE_URL`、不填 `DEFAULT_MODEL` 也能进 REPL，并在面板给提示而不是退出。 |
| 本地地址判定与代理绕过 | 通过 | `LocalBaseUrlTests.test_local_forms_detected`、`test_local_forms_case_and_scheme_variants`、`test_lookalike_host_is_not_local`、`test_local_gateway_bypasses_proxy`。 |
| 网关异常可读、不泄漏 Key | 通过 | `GatewayErrorTests.test_connection_refused_becomes_readable_gateway_error`、`test_http_error_status_becomes_readable_error`、`test_non_json_body_becomes_readable_error`、`test_connection_error_message_does_not_leak_api_key`。 |

## G2 用量数据层与 `/usage` 命令（通过）

`agent/provider.py` 已提供 `get_usage_summary(period="30d")` 与 `get_usage_requests(limit=20, offset=0, period="30d", agent=None)`，两者都走 `GET {base_url}/magpie/usage[...]`，带 `Authorization: Bearer magpie-<caller_id>`，默认 `agent` 取 `MAGPIE_CALLER_ID`。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 汇总字段归一化 | 通过（实测） | `get_usage_summary()` → `period=30d`、`since=2026-11-01T00:00:00+08:00`、`agent=personal-agent`、`scope=agent`、`calls=20`、`input=10416`、`output=403`、`cache_read=4480`、`cache_write=0`、`cost=0.001270032`、`errors=0`。缺失字段一律 `None`，不补 0。 |
| 逐条请求记录 | 通过（实测） | `get_usage_requests(limit=3)` → `total=20`、`count=3`，记录形如 `time=2026-11-30T16:36:42`、`model=deepseek-v4.1-flash-1017`、`status=200`、`input=64`、`output=92`、`cache_read=1024`、`cost=0.000067872`、`duration_ms=7956`、`agent=personal-agent`、`session=null`（网关未返回 session 时为 `None`）。 |
| 只读本 Agent 记录 | 通过（实测 + 代码约束） | `/magpie/usage/requests` 的 `agent=` 过滤实测生效：`agent=personal-agent` → `total=26`，不带过滤时全网关 `total=17830`（2026-11-30 16:40 观测）；`agent` 参数传空时回落到 `MAGPIE_CALLER_ID`，不会读到别的应用。 |
| 汇总按 Agent 取值（网关限制） | 通过（带说明） | 网关的 `/magpie/usage` **忽略 `agent=` 参数**（恒返回全网关 `calls≈17339`），因此实现从响应的 `agents[]` 分项里取本 Agent 数值，并用 `scope=agent` 标注；查不到该 Agent 时字段返回 `None`，退回全网关数字的情况只用 `scope=gateway` 标出。 |
| 网关不可达 | 通过（实测） | `MAGPIE_BASE_URL=http://127.0.0.1:3426/v1` → 两函数均抛 `GatewayUnavailableError`：“用量网关暂不可用，无法连接 …：目标计算机积极拒绝”。 |
| 非 200 / 坏 JSON | 通过（实测） | 本地 stub 验到 `GatewayResponseError`：`用量接口返回异常状态码 404：…`、`用量接口返回内容不是合法 JSON：…`。 |
| 参数非法 | 通过（实测） | `limit=0`/`abc`/`201`、`offset=-1` 抛 `ProviderConfigError`（如 `limit 不能大于 200：201`）。 |
| CLI `/usage` 命令 | 通过（已接线） | `cli/commands.py: cmd_usage` 已绑定 handler，实测 `/usage` 输出「用量汇总（period=30d · agent=personal-agent）」+ 请求次数 26 / 输入 12,445 / 输出 468 / 缓存读 9,344 / 费用 0.001628，`/usage requests 2` 输出最近两条记录（时间 / 模型 / 状态 / 输入输出 / 耗时），不带参数时默认 5 条（上限 200）；网关异常时输出`/usage 失败：…`可读提示，不中断 REPL。 |

## G3 Magpie 界面模型选择对接（已完成：`magpie-plugin/` 已落地）

`magpie-plugin/`（提交 `f7359aa`）就是路径 B：`package.json` 用 `"magpie": {"agent": "./personal-agent.agent.js"}` 声明，`personal-agent.agent.js` 导出 agent 描述对象（`id` / `name` / `bin` / `dir` / `config` / `format` / `model`），magpie 自己负责把选中的模型写进 `%APPDATA%\personal-agent\config.json` 的 `default_model`，断开时还原。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 插件文件与契约声明 | 已完成 | `magpie-plugin/package.json`（`type: module`、`magpie.agent` 指向插件文件）+ `magpie-plugin/personal-agent.agent.js`（`id: personal-agent`、`name: 私人助理`、`bin: personal-agent`、`config: ~/AppData/Roaming/personal-agent/config.json`、`format: json`、`model: default_model`）；无 `connect` / `own`，只写模型一个键。 |
| 插件 node 自检 | 通过（实测） | `node --test magpie-plugin/personal-agent.test.mjs` → 3 项 pass、0 fail（2026-12-01，Node v26.13.0）：`package.json 声明了 magpie.agent，且文件存在`、`agent 描述满足 magpie 的 agent 字段要求`（含 `agent.dir` 为绝对路径或 `~`/`$` 形式）、`不写网关配置：本插件只让 magpie 写模型这一个键`。 |
| 模型写回读取（`config.json` → `default_model`） | 通过 | 用例 `tests.test_config.MagpieConfigTests.test_persisted_default_model_read_from_config_json`（`<DATA_DIR>/config.json`）、`test_appdata_fallback_reads_config_json`（打包态 `%APPDATA%\personal-agent\config.json`）、`test_data_dir_takes_priority_over_appdata`、`test_environment_default_model_overrides_config_json`（`DEFAULT_MODEL` 优先）、`test_malformed_config_json_does_not_break_settings`（坏 JSON 回落空模型）。 |
| CLI 侧配置契约 | 已完成 | `/model` 只改进程内会话模型（`provider.set_active_model`），模型解析顺序为 `.env DEFAULT_MODEL` → `<DATA_DIR>/config.json` → `%APPDATA%\personal-agent\config.json` → `AGENT_MODEL`；插件写入后**重启 CLI 生效**。 |
| 换机器不写死路径（P2-1） | 已完成 | 插件 `dir` 不再写死 `D:/私人agent`：依次取环境变量 `PERSONAL_AGENT_DIR`、PATH 中 `personal-agent` 所在目录，兜底 `~`；实测 PATH 命中时 `dir = D:/私人agent/.venv/Scripts`，设 `PERSONAL_AGENT_DIR` 时按该值。 |
| Magpie 宿主真实加载 | **未在线联调** | 尚未在装了 Magpie 的机器上执行 `magpie plugin add ./magpie-plugin` + `magpie ls`；离线阶段只验证了插件文件契约与模型写回读取链路（对应 `MASTER-PLAN` 2.4 第 1、2 项）。 |
| 早期能力探测结论（保留存档） | 探测受限（历史结论） | 对本机网关探测 `GET /v1/magpie/agents`、`/v1/magpie/agent`、`/v1/magpie/config`、`/v1/agents` 均返回 404，网关没有 Agent 注册/模型选择接口，所以走插件宿主而非网关 API。 |

## 说明

- `tests.test_g1_provider`（28 项）与 `tests.test_provider_v2`（7 项）全绿；全量 `unittest discover -s tests` 当前 261 项全部通过（2026-12-01 复验；早期本文写下的 120 项是当时基线）。
- G2 的实测数字随真实使用变化，引用时请连同观测时间一起写；本文数字来自 2026-11-30 16:36 的一次观测。
- 状态栏 token 字段与 `/usage` 命令共用这套数据层，两者均已接通（见 `docs/acceptance-phaseF.md` 的 F4 与 `docs/acceptance-phaseH.md`）。