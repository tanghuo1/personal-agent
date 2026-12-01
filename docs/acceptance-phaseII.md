# v4 阶段 II 验收说明（MCP / Skills / Prompts，实际结果）

依据 `MASTER-PLAN-2026-12-01.md` 第 4.1 节（Pi 包四类结构：skill / prompt / theme / 扩展）、第 4.3 节（MCP 作为跨厂商扩展层）、第 5 节 P0 #8（MCP 客户端最小闭环）、P1 #9（Skills 加载）、P1 #10（提示词模板目录）。仓库没有 `SPEC-CLI-v4.md`，本阶段的规格以该计划为准。

本文的实测来自集成分支（MCP、Skills 两条并行实现合入后的 `3cb39ca`），`git show 3cb39ca:<文件>` 仍可对照；这两个模块现已随主线 `main` 合入，下列表格是当时的实测记录。

**自动化覆盖**：本阶段的回归用例已经补齐并进入主线——`tests/test_mcp_bridge.py`（22 项）覆盖 `mcp.json` 解析、离线降级、运行时注册与幂等初始化；`tests/test_skills_prompts.py`（33 项）覆盖 frontmatter、项目/用户优先级与冲突警告、`/skills` `/prompts` 输出、`/skill:<名称>` 一次性注入与 `$ARGUMENTS` 替换。全量 `python -m unittest discover -s tests` 为 **338 项通过、0 失败 0 跳过**；下列实测表作为用例之外的手工联调证据保留。

## 一、MCP 客户端（`agent/mcp_bridge.py`，717 行）

配置：`<DATA_DIR>/mcp.json`（开发态 `data/`，打包态 `%APPDATA%\personal-agent\`），`{"servers": [...]}`；stdio 型用 `command`/`args`/`env`，Streamable HTTP 型用 `url`（可选 `headers`）。文件不存在 = 不启用。

| 验收项 | 结果 | 实测证据 |
| --- | --- | --- |
| 真实 filesystem server 接入 | 通过 | `mcp.json` 声明 `npx -y @modelcontextprotocol/server-filesystem <允许目录>`，`init_mcp()` 返回 `{"enabled": true, "servers": [{"name": "filesystem", "status": "online", …}], "tool_count": 16, "errors": []}`；工具名全部为 `mcp__filesystem__*`。 |
| 工具数量与命名 | 通过 | 16 个：`read_file`、`read_text_file`、`read_media_file`、`read_multiple_files`、`write_file`、`append_file`、`edit_file`、`create_directory`、`list_directory`、`list_directory_with_sizes`、`directory_tree`、`move_file`、`copy_file`、`search_files`、`get_file_info`、`list_allowed_directories` → 注册后为 `mcp__filesystem__<原名>`；模型可见工具从 11 个变成 27 个。 |
| 工具真正可调用 | 通过 | `get_handler("mcp__filesystem__read_text_file")({"path": …/a.txt})` → `{"ok": true, "data": {"content": [{"type": "text", "text": "hello\n"}], …}}`；`list_directory` 返回 `[FILE] a.txt`。 |
| 参数 schema 校验一致 | 通过 | 同一套 `validate_params`：`{"path": "x"}` → `[]`，`{}` → `["缺少必填参数：path"]`。 |
| Streamable HTTP 型 | 通过 | 本机起一个最小 FastMCP（`transport="streamable-http"`，一个 `echo` 工具），`url: http://127.0.0.1:8765/mcp`：两个 server 同时在线（`filesystem` 16 + `echo` 1 = 17），`mcp__echo__echo({"text": "你好 MCP"})` → `echo: 你好 MCP`。 |
| 单 server 失败隔离 | 通过 | 三个 server（不存在的命令 / 连不上的 URL / 正常 filesystem）：后者 `online` 16 工具，前两者 `offline`，`errors: 2`；控制台可读提示 `MCP server 离线：broken（FileNotFoundError: [WinError 2] 系统找不到指定的文件。）`、`MCP server 离线：unreachable（ExceptionGroup: …）`，主会话不受影响。 |
| 开关语义 | 通过 | `MCP_ENABLED=0` → `mcp_enabled() = False`；未设置且 `mcp.json` 存在 → `True`；未设置且无 `mcp.json` → `False`。超时来自 `MCP_CONNECT_TIMEOUT`（默认 20s）/`MCP_CALL_TIMEOUT`（默认 60s），越界回退默认。 |
| 同步/异步桥接 | 通过 | MCP SDK 为异步、内核同步：桥接层用专用事件循环线程（`_EventLoopThread`）投递协程，`shutdown_mcp()` 在退出时关闭会话与 stdio 子进程（`atexit` 注册）。 |

未做：MCP 的 `list_prompts` / `get_prompt` / `list_resources` 未接入（只取 `list_tools()`），MCP 的 resources 与 prompts 目前进入不了 CLI。

## 二、Skills（`agent/skills.py`，652 行）

| 验收项 | 结果 | 实测证据 |
| --- | --- | --- |
| 扫描与来源标注 | 通过 | `scan_skills()` 返回 `[('example', '项目', '示例技能：把口语化的草稿改写成…')]`；根顺序为项目 `skills/` → 用户 `%APPDATA%\personal-agent\skills\`。 |
| 同名冲突：项目优先 + 警告 | 通过 | 项目与用户目录各放一份 `example`：仍解析为 `[项目]`，`warnings` 里一条「技能 example 在项目目录与用户目录均存在；按项目优先使用 …\skills\example\SKILL.md，已忽略 …\AppData\Roaming\personal-agent\skills\example\SKILL.md」，CLI 控制台同步打印该 WARNING。 |
| frontmatter 解析 | 通过 | 只认 `---` 块里的 `key: value`（`name`、`description`），不引入 pyyaml；解析失败跳过该条目并记 WARNING。 |
| `/skills` 输出 | 通过 | `可用技能（1 个）：` + `example  [项目]  示例技能：…` + 提示「用 /skill:<名称> 载入该技能完整指令（一次性，本轮生效）。」 |
| `/skill:<name>` 注入（一次性） | 通过 | 注入前系统提示 582 字符且不含技能正文；`/skill:example` 后 `_build_system_prompt` 变为 1061 字符，含 `[已加载技能 example]` 与正文「不要替用户编造事实」；下一次 `begin_input_line()` 后回到 582 字符（一次性生效）。 |
| 模型可见的技能清单 | 通过 | 系统提示里有 `[可用技能]` 段（最多 8 条、描述截断 120 字），并提示“需要完整指令时让用户输入 `/skill:<名称>`”。 |
| 注入不改内核源码 | 通过 | `install_system_prompt_hook()` 在运行期包装 `graph._build_system_prompt`（带 `__wrapped__` 可撤销），`agent/skills.py` 导入即安装；`agent/graph.py` 未改动。 |
| 目录缺省 | 通过 | 两个目录都不存在时不报错、无技能段，启动照常。 |

## 三、提示词模板（`prompts/*.md`）

| 验收项 | 结果 | 实测证据 |
| --- | --- | --- |
| 目录 → 斜杠命令 | 通过 | `prompts/writing.md` → `/writing`；`/prompts` 输出 `提示词模板（1 个）：/writing  [项目]  把给定的文字改写得更通顺、更适合直接发送`。 |
| `$ARGUMENTS` 替换 | 通过 | `render_prompt(find_prompt("writing"), "把这句话改短")`：正文中 `$ARGUMENTS` 被替换为该参数，其余正文原样保留。 |
| 无占位符时追加 | 通过 | 正文不含 `$ARGUMENTS` 时把参数追加到末尾；参数为空时原样输出正文。 |
| 端到端执行 | 通过 | CLI 输入 `/writing 我觉得这个方案可能不太行吧，要么我们再看看` → 模型回复「这个方案可能不太可行，建议再评估一下。」+「改动：删掉“我觉得”“吧”“要么”这类口头语，结论前置，两句并一句收短。」（模板要求的“再补一行说明”生效）。 |
| 与补全同源 | 通过 | `prompt_command_entries()` 把模板与 `/skills`、`/help` 一起注入 prompt_toolkit 补全候选。 |

复现命令（集成分支上）：

```powershell
$env:DATA_DIR="D:\tmp\mcpdata"; $env:MCP_ENABLED="1"
python -c "from agent import mcp_bridge; import json; print(json.dumps(mcp_bridge.init_mcp(), ensure_ascii=False))"
python -c "from agent import skills; print(skills.scan_skills()); print(skills.scan_prompts())"
python main.py   # 交互里依次输入 /skills、/skill:example、/prompts、/writing <文本>
```

## 已补齐的回归用例

| 文件 | 项数 | 覆盖内容 |
| --- | --- | --- |
| `tests/test_mcp_bridge.py` | 22 | `mcp.json` 缺文件 / 坏 JSON / 缺 `name` / 既无 command 又无 url；`MCP_ENABLED` 三态；连接不存在的命令 → `offline` 且其它 server 照常注册工具（`FakeSession` 替换 `request`，不启动子进程）；`register_tool`/`unregister_tool` 的 schema 与 handler 同步、同名不覆盖；`init_mcp` / `ensure_mcp_registered` 幂等；`mcp__<server>__<tool>` 命名；结果规整（文本块、`isError`、二进制截断）。 |
| `tests/test_skills_prompts.py` | 33 | frontmatter 正常 / 无 / 缺结束符 / 坏行 / CRLF+BOM；坏条目（坏 frontmatter、空正文、非法名）跳过并记 warning；项目优先于用户目录且 warning 含两份路径；`/skills`、`/prompts` 输出名称/来源/描述；`/skill:<名称>` 注入一次、下一行输入清空（未使用时不清）；`/<模板名> 参数` 的 `$ARGUMENTS` 替换与追加、内置命令优先；系统提示 `[可用技能]` 注入与钩子幂等。 |

仍然只能手工验证的部分（测试不联网、不起 MCP 子进程）：真实 `npx -y @modelcontextprotocol/server-filesystem` 的 16 个工具接入、本地 FastMCP（streamable-http）联调、以及模板命令触发真实模型回复的端到端效果——这些结果见上文实测表。
