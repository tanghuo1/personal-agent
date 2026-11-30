# 私人助理 Agent CLI

私人助理 Agent

本机命令行私人助理：通过 LangGraph 编排对话和工具，通过 OpenAI 兼容接口连接 Magpie 网关；记忆保存在本地 JSON 文件。

## 安装

需要 Python 3.11 或更高版本。建议创建并激活虚拟环境：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

开发模式安装后即可在终端运行 `personal-agent`。修改代码后重新执行 `python -m pip install -e .`。如果还要安装/验证项目列出的依赖，也可执行 `python -m pip install -r requirements.txt`；依赖清单与 `pyproject.toml` 一致。

macOS/Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

## 配置

CLI v2 同时保留原 OpenAI 兼容配置与 Magpie 配置；网关模式优先使用 `MAGPIE_*`。编辑本机 `.env`，不要提交包含个人密钥的数据。

| 环境变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `MAGPIE_BASE_URL` | 否 | `http://127.0.0.1:3425/v1` | Magpie 本机网关；使用网关提供的 HTTP 明文地址 |
| `MAGPIE_API_KEY` | 否 | `magpie-local-placeholder` | 本机网关占位 Key；不代表可提交真实密钥 |
| `DEFAULT_MODEL` | 否 | 空 | CLI/provider 默认模型；为空时回退到 `AGENT_MODEL` |
| `AGENT_MODEL` | 否 | `gpt-4o-mini` | 兼容保留的默认模型名 |
| `AGENT_TEMPERATURE` | 否 | `0.7` | 模型温度 |
| `AGENT_MAX_TOKENS` | 否 | `1024` | 单次回复最大 token 数 |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | 旧版 OpenAI 兼容网关地址 |
| `OPENAI_API_KEY` | 否 | 空 | 旧版 OpenAI 兼容密钥 |
| `HISTORY_LIMIT` | 否 | `10` | 带入上下文的历史条数 |
| `TOOL_CALL_LIMIT` | 否 | `3` | 单轮最大工具调用次数 |
| `REQUEST_TIMEOUT` | 否 | `30` 秒 | 模型/网关请求超时 |
| `DATA_DIR` | 否 | 项目根目录 `data/` | 本地记忆及日志目录 |
| `LOG_LEVEL` | 否 | `INFO` | `DEBUG`、`INFO`、`WARNING` 或 `ERROR` 日志级别 |
| `PERSONAL_AGENT_DEBUG` | 否 | `0` | 设为 `1` 时显示工具原始结果调试信息 |

以上共 14 个变量；Magpie 三项用于网关配置，`PERSONAL_AGENT_DEBUG` 控制原始工具结果调试输出。

## 使用

```powershell
personal-agent
personal-agent "把这段内容总结成要点"
```

无参数时进入交互模式；提供一段文本时以一次性模式处理、打印回复并退出。一次性处理成功退出码为 `0`，处理失败为 `1`。输入普通文本交给 Agent；输入斜杠命令执行 CLI 功能。

### 命令

| 命令 | 用途 |
| --- | --- |
| `/help` | 列出命令帮助 |
| `/models` | 从网关刷新并列出可用模型 |
| `/model` | 显示当前模型 |
| `/model <模型名>` | 切换当前进程会话模型；重启后不保留 |
| `/todos` | 查看待办及状态 |
| `/memory` | 查看偏好和记忆条目数 |
| `/clear` | 清空当前会话上下文，不删除持久化历史 |
| `/exit`、`exit`、`quit`、`退出` | 退出交互模式 |

命令名忽略大小写；命令参数会 trim 首尾空白。未知命令显示提示并引导输入 `/help`。

### 工具

CLI 使用六个已登记工具：`summarize_items`、`add_todo`、`list_todos`、`complete_todo`、`read_text_file` 和示例 `echo_params`。待办写入统一走 `add_todo`；工具通过 `tools/registry.py` schema 供模型选择，并返回 `{ok, data, message}`。

| 工具 | 用途 | 参数 | 结果重点 |
| --- | --- | --- | --- |
| `summarize_items` | 汇总文本、提取 URL 和后续动作 | `items: list[str]` | `topic`、`key_points`、`follow_ups`、`count`、`links`、`actions` |
| `add_todo` | 唯一待办写入入口 | `text: str` | 新 todo 条目 |
| `list_todos` | 列出或按状态筛选待办 | `status?: pending/done` | todos 与 count |
| `complete_todo` | 将指定待办标为完成 | `id: str` | 更新后 todo |
| `read_text_file` | 按固定项目根读取文本，拒绝越界 | `path: str` | 文本与截断信息 |
| `echo_params` | 注册表插拔示例 | JSON object | 回显的 data |

工具参数由 registry schema 在 handler 前校验。新增工具须新增 handler 并登记 `ToolSpec`，不需要改 graph 节点。`save_note` 与待办写入重叠，已移除，由 `add_todo` 统一处理。

## Magpie 网关与代理

Magpie 默认监听 `127.0.0.1:3425`，OpenAI 兼容 Base URL 为 `http://127.0.0.1:3425/v1`，协议是本机 HTTP 明文，不要改成 HTTPS。模型列表通过 `{MAGPIE_BASE_URL}/models` 获取；选择优先级是当前会话模型、`DEFAULT_MODEL`、`AGENT_MODEL`。

本地地址应绕过系统代理。在 Bash 中可运行：

```sh
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost
```

PowerShell 可设置当前会话环境变量：

```powershell
$env:NO_PROXY = "127.0.0.1,localhost"
```

网关关闭或模型列表请求失败时，CLI 应显示可读提示，不输出未捕获异常堆栈。

## 工具

工具统一返回 `{ok, data, message}`，通过 `tools/registry.py` 的 JSON Schema 和 handler 注册。上方工具表列出当前六个工具及其参数和结果重点。

## 本地验证

```powershell
python -m unittest discover -s tests -v
python -m compileall -q agent tools cli scripts tests main.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
```

CLI/provider 的离线单测会使用 mock；真实 Magpie 联调需要网关本机运行。

## 常见问题

- **本机网关连不上：** 确认 Magpie 正在监听 `127.0.0.1:3425`，`MAGPIE_BASE_URL` 包含 `/v1`，并检查 `NO_PROXY` 是否包含 `127.0.0.1,localhost`。
- **模型列表为空或请求失败：** 检查 `/models` 响应；兼容数据字段包括 `id`、`name`、`model`。请求失败会提示网关不可用，模型名可按 `DEFAULT_MODEL`/`AGENT_MODEL` 回退。
- **Windows 控制台中文乱码：** 设置 `PYTHONUTF8=1`，或在命令提示符运行 `chcp 65001` 后重启 CLI。
- **不希望泄露密钥：** 真实密钥只放在本机 `.env` 或安全环境变量中，不提交 `.env`；Magpie 占位 Key 不需要换成个人密钥。
- **本机服务要求 HTTP：** 不要为 Magpie 强制设置 HTTPS；协议按配置地址原样使用。
- **查看原始工具结果：** CLI renderer 尚未合入；renderer 支持后才由 `PERSONAL_AGENT_DEBUG=1` 开启详情，默认应显示摘要。

## 验收记录

- [CLI v2 阶段 A 验收](docs/acceptance-phaseA.md)
- [CLI v2 阶段 B 验收](docs/acceptance-phaseB.md)
- [基础工具阶段验收](docs/acceptance-phase3.md)
- [稳定性阶段验收](docs/acceptance-phase4.md)
- [CLI v2 阶段 C 人设验收](docs/acceptance-phaseC.md)
- [CLI v2 阶段 D 工具验收](docs/acceptance-phaseD.md)
- [CLI v2 阶段 E 稳定性验收](docs/acceptance-phaseE.md)
