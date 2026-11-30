# CLI v2 阶段 B 验收说明

依据 `SPEC-CLI-v2.md` 第 4.1–4.6 节记录 Magpie provider 与会话模型切换验收契约。本说明在 `agent/provider.py` 并行实现合入前列出离线测试接口与预期证据；实现合并后重跑并更新真实结果。

## 当前状态

当前分支尚无 `agent/provider.py`，阶段 B 测试会明确 skip；`MAGPIE_BASE_URL`、`MAGPIE_API_KEY`、`DEFAULT_MODEL` 配置断言待 provider/config 实现合入后启用。以下为所需验收合同，不代表阶段 B 已通过。

| 验收项 | 用例/证据 | 预期结果 |
| --- | --- | --- |
| 配置缺省值与覆盖 | `tests.test_provider_v2.ProviderV2Tests.test_magpie_config_defaults_and_environment_overrides` | 缺省为本地 Magpie URL、占位 Key、空 `DEFAULT_MODEL`；环境变量可以覆盖。 |
| 模型列表字段归一化 | `test_list_models_normalizes_id_name_and_model_fields` | `data[]` 的 `id`、`name`、`model` 字段均抽取为模型名列表；全程 mock HTTP，不访问真实网关。 |
| 空模型列表 | `test_list_models_empty_list` | `{ "data": [] }` 解析为空列表。 |
| 网关异常可读 | `test_list_models_non_200_and_bad_json_raise_readable_errors` | 非 200 与无效 JSON 转成含可读消息的 Provider 异常。 |
| 模型优先级 | `test_resolve_model_priority_active_then_default_then_legacy`、`test_resolve_model_fails_readably_when_all_sources_empty` | 依次使用会话 active、`DEFAULT_MODEL`、`AGENT_MODEL`；全空抛可读配置异常。 |
| 会话模型设置 | `test_set_active_model_trims_and_rejects_empty` | 设置值 trim 后保存在内存；空白值拒绝。 |

实现合并后运行：

```powershell
python -m unittest tests.test_provider_v2 -v
python -m unittest discover -s tests -v
```

预期证据：provider 单元测试全部通过，HTTP 请求由 mock 拦截；真实网关验收需在本机 Magpie 已启动后额外执行 `/models` 与 `/model <id>`，不能由 mock 测试代替。

网关 HTTP 由 mock 拦截，不需要 Magpie 服务、网络或真实密钥。CLI `/models`、`/model` 与下一轮请求使用新模型的端到端行为，待 CLI/provider 实现合并后补做集成复验；不能把离线解析测试写成真实网关联调通过。实现合入前的 skip 不可计作阶段 B 通过。
