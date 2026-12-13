# 私人助理 Agent · 项目交接文档

> 文档随代码公开，不含任何密钥（已全仓扫描确认）。

- 交接日期：2026-12-03（最后更新 2026-12-13）
- 项目目录：`D:\私人agent`
- GitHub（公开，有意公开）：https://github.com/tanghuo1/personal-agent
- 当前 HEAD：`55779bc`（本地与远程一致，2026-12-13）
- 验收状态：**1666 项单元测试 / 1665 通过 / 1 skip / 0 失败**（199.5s）；20 任务 bench **19/20**（唯一未过项见第 9 节）

---

## 1. 这是什么

一个跑在本机的命令行私人助理：LangGraph 内核 + OpenAI 兼容接口（主用本机 Magpie 网关），带工具调用、记忆、技能、MCP 扩展、全屏 TUI 和 Windows exe 分发。

它不是某个平台的托管 bot，代码、记忆、模型网关全部在用户本机，数据不上传外部服务。

---

## 2. 接手前必须拿到 / 确认的东西

| 项 | 说明 |
|---|---|
| GitHub 权限 | 公开仓库 `tanghuo1/personal-agent`，任何人可只读访问；写权限仍由 owner 控制（collaborator 或 PR） |
| 模型入口 | 本机 Magpie 网关 `http://127.0.0.1:3425/v1`（不校验 Key，HTTP 明文）。没有 Magpie 时也可用任意 OpenAI 兼容地址：改 `.env` 的 `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `AGENT_MODEL` |
| `.env` | **不在仓库里**。开发态在项目根 `.env`，打包态在 `%APPDATA%\personal-agent\.env`；至少填 `MAGPIE_BASE_URL` 或 `OPENAI_API_KEY` |
| 本地数据 | `data/`（开发态）或 `%APPDATA%\personal-agent\`（exe）：`preferences.json`、`todos.json`、`history.json`、`memory.json`、`sessions/`、`agent.log`。**不入库、不外传** |
| 本机环境 | 开发机为 Windows 11 + Python 3.12；项目自带 `.venv`（解释器也可用系统 Python 3.11+ 重建） |

---

## 3. 目录结构

```
personal-agent/
├── main.py                 # 薄入口（一次性/交互）
├── cli/                    # 入口层：app 循环、commands 命令、render 渲染、completion 输入控件、theme、messages、sessions、notify、clipboard、fragments、l2layout
├── agent/                  # 内核：config、provider、llm、graph、state、memory/(preferences|todos|history|facts|sessions)、mcp_bridge、skills、subagents、tasks、logging_setup
├── tools/                  # 工具层：registry + 各工具函数（文件/待办/联网/shell/技能/子代理/后台任务）
├── skills/example/         # 示例技能（SKILL.md，可复制扩展）
├── prompts/writing.md      # 示例提示词模板（自动变斜杠命令）
├── magpie-plugin/          # Magpie Agents 页集成插件（选模型写 config.json）
├── scripts/                # build_exe / dry_run / e2e_offline / fault_injection / selfcheck_provider
├── tests/                  # 905 项 unittest
├── docs/                   # 各阶段验收说明（见第 8 节索引）
├── pyproject.toml          # 依赖与 console script（personal-agent）
└── requirements.txt
```

依赖方向（禁止反向引用）：`cli → agent.graph → agent.llm`；`tools → agent.memory`；`llm` 不依赖 graph/memory/tools。

---

## 4. 怎么跑

### 开发态
```powershell
cd D:\私人agent
python -m venv .venv                       # 已有则跳过
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\personal-agent.exe         # 或 python main.py
personal-agent "一次性问题"                 # 一次性模式，退出码 0/1
```

### 测试与离线回归（每次改动必须全绿）
```powershell
python -m compileall -q agent tools cli scripts tests main.py
python -m unittest discover -s tests -q       # 905 项
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run
node --test magpie-plugin/personal-agent.test.mjs   # 5 项
```

### Windows exe
```powershell
python scripts/build_exe.py        # 约 2.5 分钟，产物 dist/personal-agent/
```
- onedir，保留控制台；exe ≈16.7 MB，分发目录 ≈59.6 MB（含随包 `skills/`、`prompts/`）
- 打包态数据在 `%APPDATA%\personal-agent\`；工具的工作目录根是启动目录（可用 `AGENT_WORKSPACE` 覆盖）
- `dist/`、`build/` 不入库

### Magpie Agents 页集成（可选）
```powershell
magpie plugin add D:\私人agent\magpie-plugin
magpie personal-agent <模型 id>     # 写入 %APPDATA%\personal-agent\config.json
magpie personal-agent default       # 还原
```
插件沙箱限制：**不能 import Node 内置模块，连 `process` 都不是全局**；`dir` 为字面量，换机器/目录需改 `magpie-plugin/personal-agent.agent.js` 或设 `PERSONAL_AGENT_DIR`（当前沙箱下环境变量读不到，按文件内注释改）。

---

## 5. 配置（完整表见 README）

分组速览（`.env` / 环境变量）：
- 网关：`MAGPIE_BASE_URL`、`MAGPIE_API_KEY`、`MAGPIE_CALLER_ID`、`OPENAI_BASE_URL`、`OPENAI_API_KEY`
- 模型：`DEFAULT_MODEL`（优先）、`AGENT_MODEL`、`AGENT_TEMPERATURE`、`AGENT_MAX_TOKENS`、`CONTEXT_WINDOW`
- 会话与记忆：`DATA_DIR`、`HISTORY_LIMIT`、`HISTORY_MAX_ENTRIES`
- 工具与安全：`PERMISSION_MODE`（readonly/ask/auto，默认 ask）、`SHELL_TIMEOUT`、`SHELL_MAX_OUTPUT_CHARS`、`TOOL_CALL_LIMIT`、`REQUEST_TIMEOUT`
- 联网：`SEARCH_PROVIDER`（tavily/brave）、`SEARCH_API_KEY` / `TAVILY_API_KEY` / `BRAVE_API_KEY`
- 展示：`NO_COLOR`、`COLOR`、`PERSONAL_AGENT_INPUT`、`PERSONAL_AGENT_UI`、`SHOW_THINKING`、`THINKING_LEVEL`、`PERSONAL_AGENT_DEBUG`
- 阶段 V：`BG_MAX_TASKS`、`BG_TIMEOUT`、`SUBAGENT_TIMEOUT`、`SUBAGENT_MAX_DEPTH`、`NOTIFY_DESKTOP`
- 日志：`LOG_LEVEL`（文件 `agent.log`；控制台只留 WARNING+ 与对话）

模型持久化优先级：`.env DEFAULT_MODEL` → `<DATA_DIR>/config.json` → `%APPDATA%/personal-agent/config.json` → `AGENT_MODEL`。

---

## 6. 能力清单

### 命令
`/help` `/models` `/model [id]` `/usage [requests n]` `/todos` `/memory [add|list|forget]` `/chat save|list` `/resume <tag>` `/config` `/skills` `/skill:<name>` `/prompts` `/<模板名> args` `/mcp [tools|prompts]` `/mcp__<server>__<prompt>` `/plan` `/apply` `/tasks [show <id>]` `/session new|list|switch` `/clear` `/exit`

### 工具（注册 15，下发 14；`echo_params` hidden）
`summarize_items` `add_todo` `list_todos` `complete_todo` `read_text_file` `write_file` `edit_file` `list_dir` `run_shell` `web_search` `fetch_url` `load_skill` `spawn_subagent` `run_in_background`

### 行为要点
- **权限**：`readonly` 拒绝所有 mutating 工具；`ask`（默认）写文件/shell/后台任务/MCP 工具必须由真实用户在当前终端或界面审批，模型参数里的 `confirm` 不授权；`auto` 放行
- **Plan 模式**：`/plan` 后只下发只读工具，写操作被闸门拒绝；`/apply` 退出；Footer 显示「计划模式」
- **子代理**：`spawn_subagent` 只读子集、深度 1、60s、不写历史
- **MCP**：`data/mcp.json` 配 stdio/HTTP server，工具自动成 `mcp__server__tool`；prompts 走 `/mcp__server__prompt`
- **技能**：`skills/<name>/SKILL.md`（项目优先，用户目录兜底），模型可 `load_skill` 自取，也可 `/skill:<name>` 手动
- **多会话**：`/session` 隔离模型与对话历史；待办/事实/偏好共享
- **指标**：上下文上限优先取网关模型元数据，其次 `CONTEXT_WINDOW`，未知只显已用 token；费用按网关单价估算（不是账单）

---

## 7. 关键设计决策与坑（务必看）

1. **Magpie 插件沙箱**：agent 插件不能 import Node 内置模块，也没有 `process`；只能引用同目录文件。别「顺手」加 fs/path。
2. **git 推送到 GitHub**：本机曾需要代理 + `http.sslBackend=openssl`（schannel 经代理会握手失败）。仓库本地已配；换机器按其网络调整。
3. **数据目录两态**：开发态 `data/`，打包态 `%APPDATA%\personal-agent\`。新增文件一定走 `config` 派生路径，不要写死。
4. **工具沙箱根**：`config.workspace_root()` —— 开发态=项目根，打包态=`AGENT_WORKSPACE`→cwd→安装目录。新增文件工具必须用它做越界判断。
5. **非 TTY 降级**：管道/一次性/CI 一律纯文本、无边框、无 ANSI 背景；所有 UI 改动必须保持这条（测试会抓）。
6. **流式与 TTFT**：非流式请求没有首块事件，TTFT 省略不伪造；TPS 可由输出 token/耗时推导。
7. **上下文宽度**：中文/emoji 按显示宽度（`unicodedata.east_asian_width`），禁止 `len()`。
8. **权限统一闸门**：`ToolSpec` 默认 `mutating=True` / `confirm_required=True`（未知即高风险）；只读工具必须显式标 `mutating=False`。`ask` 模式只认 `approved=True`（来自真实审批回调）或 `readonly_call`，模型参数里的 `confirm` 永不授权；MCP server 的 `readOnlyHint`/`destructiveHint` 同样不可信。
9. **测试纪律**：任何改动后 905 项必须全绿；UI 契约变更要同步改测试，不允许为过测试放宽规格行为。
10. **不要提交**：`.env`、`data/`、`dist/`、`build/`、`*.egg-info`、`*.zip`（均在 `.gitignore`）。

---

## 8. 规格与验收文档索引

- 规格：`AGENT_SPEC.md`（v1）、`SPEC-CLI-v2.md`、`SPEC-CLI-v3.md`、`SPEC-UI-replica-v3.md`、`SPEC-L2-v1.3.md`、`MASTER-PLAN-2026-12-01.md`
- 评审：`REVIEW-L2-v1.3.md`
- 验收：`docs/acceptance-phase1~4.md`（v1）、`A~E`（v2）、`F~H`（v3）、`I/II/III/IV/V`、`acceptance-extra.md`、`acceptance-phaseIV-L1.md`、`acceptance-phaseIV-L2.md`
- 其它：`docs/mcp-browser-example.md`、`docs/l2-stream-backend-report.md`、`docs/l1-terminal-evidence.txt`

---

## 9. 已知限制 / 未做

### 记忆系统（阶段 C′）现状

| 项 | 状态 | 说明 |
|---|---|---|
| M1 自动提炼 | ✅ `55779bc` | 每轮结束消息数 ≥4 时**后台线程**提炼事实，失败静默；配置 `MEMORY_AUTOEXTRACT_ENABLED/MIN_TURNS/MAX_FACTS` |
| M2 分层存储 | 部分 | 偏好 / 待办 / 历史 / 事实 / 会话已分开存 |
| M3 语义检索 | 未做 | 现在固定注入最近 20 条（`PROMPT_FACT_LIMIT`），事实变多后旧事实注入不到 |
| M4 冲突更新 | 进行中 | 新事实与旧事实矛盾时替换而非并存 |
| M5 记忆可见 | 基本具备 | `/memory`、`/memory add`、`/memory list`、`/memory forget` |
| M6 工作区规则 | 部分 | `project_rules` 已注入系统提示，未接入提炼 |

### bench 已知限制（2026-12-13 实测）

- **C03 类任务（让 agent 跑全量测试）在沙箱必挂**：`test_b10_download_tool` 的私网/loopback 用例发真实网络请求，沙箱里等超长超时；主仓库跑 199s 正常。这类任务要在主仓库环境跑。
- 沙箱 daemon 必须用**计划任务**启动：宿主的 Bash 在 Windows Job Object 里，shell 一结束所有子进程被系统带走。
- 每次跑 bench 前先清孤儿 `task_bench` 进程；多个 bench 抢同一 daemon 时数字全废。
- 其余 19/20：C01 277s/53tools（旧版 paused_budget）、C02/C04/C05/C06-C10/I01-I10 全过；I04 一次瞬时 502，重跑即过。

- 语音输入未实现（原规格标注「按需、非主线」）
- 多会话只隔离模型与对话历史，待办/事实/偏好仍共享
- 费用为按网关价目的**估算**，不是 Magpie 账单；单价或 usage 缺失时省略
- 上下文上限依赖网关 `/v1/models` 的元数据；网关不提供时只能靠 `CONTEXT_WINDOW` 或显示已用量
- Windows 老 conhost（非 Windows Terminal）真机颜色/滚动、鼠标 `[Copy]` 点击、toast 可见性未人工确认
- 浏览器能力需用户自备 Node/npx 与对应 MCP server（见 `docs/mcp-browser-example.md`）
- 无自动更新机制；Magpie 插件路径按机器调整

---

## 10. 接手后建议的第一步

1. `pip install -e .` + 跑一遍第 4 节全部命令，确认 **1666 项**与离线脚本绿
2. 配好 `.env`（Magpie 或 OpenAI 兼容），跑 `personal-agent "你好"` 与 `/usage`
3. 在 Windows Terminal（不要用老 conhost）里跑交互模式，检查 L2/L3 视觉与鼠标 Copy
4. 用 `magpie plugin add` 验证 Agents 页选模型写回
5. 需要扩展时：工具走 `tools/registry.py` 登记（标 mutating），技能放 `skills/`，prompt 放 `prompts/`——都不需要改内核

---

## 11. 一句话交接

> 代码在 `D:\私人agent`（GitHub 公开仓库，有意公开），1666 项测试是回归基线；`.env` 和数据不随仓库走；Magpie 网关、插件沙箱、数据目录两态、权限闸门是四个最容易踩的点。按第 4 节命令跑一遍，就知道它现在能干什么。
