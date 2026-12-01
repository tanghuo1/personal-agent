# v4 阶段 I 验收说明（实际结果）

依据 `MASTER-PLAN-2026-12-01.md` 第 5 节 P0、第 6 节与第 9.1 节「阶段 I（基础补全）」，逐条核对阶段 I 的 1–7 项：斜杠补全、联网搜索、URL 抓取、文件写/编辑/目录浏览、受控 shell、事实记忆 `/memory`、会话保存与恢复。第 8 项 MCP 客户端与第 7 节 UI 复刻**不在本阶段范围**，文末单列进度。

本文只记实测与现有用例，不写规格预期。实现已随阶段 I 各分支进入主线（`main` 起点 `5cf79c5`），本文是该基线上的复验记录。

## 复现命令

本机使用仓库外的虚拟环境 `D:\私人agent\.venv`（Python 3.12.10），其余机器换成自己的解释器即可：

```powershell
# 分模块用例
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_i_a_completion -v
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_i_b_file_tools -v
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_i_b_shell_tool -v
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_i_c_web_tools -v
D:\私人agent\.venv\Scripts\python.exe -m unittest tests.test_i_d_memory_sessions -v

# 全量回归 + 离线脚本
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests
D:\私人agent\.venv\Scripts\python.exe -m compileall -q agent tools cli scripts tests main.py
D:\私人agent\.venv\Scripts\python.exe scripts\dry_run.py
D:\私人agent\.venv\Scripts\python.exe scripts\e2e_offline.py
D:\私人agent\.venv\Scripts\python.exe scripts\fault_injection.py
D:\私人agent\.venv\Scripts\python.exe scripts\selfcheck_provider.py
D:\私人agent\.venv\Scripts\python.exe scripts\build_exe.py --dry-run
node --test magpie-plugin/personal-agent.test.mjs
```

最近一次执行：**2026-12-01 10:48–10:56（Windows / Python 3.12.10 / Node v26.13.0）**。

## 全量回归结果

| 验证项 | 命令 | 实测结果 |
| --- | --- | --- |
| 单元测试 | `python -m unittest discover -s tests` | **338 项全部 OK**（约 29s，0 失败 0 错误；含阶段 II/IV 新增的 MCP / Skills / UI 用例） |
| 源码编译 | `python -m compileall -q agent tools cli scripts tests main.py` | 退出 0，无输出 |
| 离线干跑 | `python scripts/dry_run.py` | 退出 0，返回值 `ok: true` |
| 离线 E2E | `python scripts/e2e_offline.py` | `E2E_OFFLINE_OK`，退出 0 |
| 故障注入 | `python scripts/fault_injection.py` | `FAULT_INJECTION_OK`，退出 0 |
| provider 自检 | `python scripts/selfcheck_provider.py` | `"ok": true`，退出 0 |
| 打包 dry-run | `python scripts/build_exe.py --dry-run` | 退出 0；onedir + `--console`，hidden-imports 535 项 |
| 插件自检 | `node --test magpie-plugin/personal-agent.test.mjs` | 3 项 pass，0 fail（0.49s） |

阶段 I 五个用例文件的规模：`test_i_a_completion` 8 项、`test_i_b_file_tools` 17 项、`test_i_b_shell_tool` 10 项、`test_i_c_web_tools` 14 项、`test_i_d_memory_sessions` 29 项，合计 78 项，单跑均为 OK。

## 1. 斜杠命令自动补全（P0 #1，通过）

实现：`cli/completion.py`（`CommandRegistry` / `CommandCompleter` / `build_key_bindings` / `build_prompt_session`），`cli/app.py` 的 `_LineReader` 在 TTY 下走 prompt_toolkit，其余情况与任何初始化/读取异常都降级为裸 `input()`。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 输入 `/` 列出全部命令 | 通过 | `tests.test_i_a_completion.TriggerTests.test_slash_lists_every_command`；实测 `'/'` → 11 条候选（help models model usage todos memory chat resume config clear exit）。 |
| 子串过滤 + 大小写不敏感 | 通过 | `FilterTests.test_prefix_filter_narrows_candidates`、`test_filter_is_case_insensitive`、`test_unique_prefix_filters_to_single_command`；实测 `'/mem'` → `memory`，`'/CH'` → `chat`。 |
| 参数态不误弹菜单 | 通过 | `FilterTests.test_argument_state_does_not_pop_command_menu`；实测 `'/memory add x'` → 无候选。 |
| 非斜杠输入不触发 | 通过 | `TriggerTests.test_non_slash_input_has_no_command_candidates`。 |
| 候选带 `/help` 同源说明 | 通过 | `MetadataTests.test_candidates_carry_help_descriptions`；实测候选第二列即 `COMMAND_HELP` 的描述文本。 |
| 非 TTY 降级 | 通过（代码 + 既有回归） | `cli/app.py: _interactive_input_enabled()` 对管道/重定向、`unittest`/`pytest` 进程一律返回 False；`PERSONAL_AGENT_INPUT` 取 `plain` 或 `prompt` 可强制切换。全量 338 项用例都在裸 `input()` 路径下跑通。 |
| prompt_toolkit 缺失降级 | 通过（代码路径） | `cli/app.py: _enable_prompt_toolkit()` 捕获 ImportError/任何异常，记 WARNING 后永久降级；该分支未单独建用例（`prompt-toolkit` 属声明依赖）。 |

## 2. 联网搜索 `web_search`（P0 #2，通过；真实提供商未联调）

实现：`tools/web_tools.py: web_search`，注册于 `tools/registry.py`。提供商 `SEARCH_PROVIDER`（`tavily` 默认 / `brave`），密钥 `SEARCH_API_KEY` 留空时回退 `TAVILY_API_KEY` / `BRAVE_API_KEY`；本机地址直连、公网走环境代理。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 缺密钥可读失败 | 通过（实测） | 用例 `WebSearchConfigTests.test_missing_api_key_is_readable`；实测输出「未配置搜索 API Key：请设置环境变量 SEARCH_API_KEY（当前提供商 tavily），或 TAVILY_API_KEY」。 |
| 未知提供商可读 | 通过 | 用例 `test_unknown_provider_is_readable`。 |
| 参数非法可读 | 通过 | 用例 `test_invalid_query_and_time_range_are_readable`。 |
| 结果归一化（标题/链接/摘要/时间） | 通过（离线 stub） | 用例 `test_tavily_results_are_normalized`。 |
| HTTP 异常可读、不抛栈 | 通过（离线 stub） | 用例 `test_search_http_error_is_readable`。 |
| 真实提供商返回结构 | **未在线联调** | 本机无 `SEARCH_API_KEY`，全部断言基于 mock transport；列入 `MASTER-PLAN` 9.3 待在线联调项。 |

## 3. URL 抓取 `fetch_url`（P0 #3，通过；PDF 分支未覆盖用例）

实现：`tools/web_tools.py: fetch_url`。HTML 去导航/广告取正文；纯文本原样返回；PDF 走**可选依赖** `pypdf`（不进 `requirements.txt`）。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| HTML 标题与正文提取 | 通过（实测 + 用例） | 用例 `FetchUrlContentTests.test_html_title_and_body_are_extracted`；实测 `fetch_url("https://example.com")` → `{"ok": true, "title": "Example Domain", "chars": 156}`，message「已抓取 example.com：Example Domain，正文 156 字符」。 |
| 纯文本原样返回 | 通过 | 用例 `test_plain_text_is_returned_verbatim`。 |
| 超长截断并标注 | 通过 | 用例 `test_long_body_is_truncated_with_marker`；默认 8000 字符，`max_chars` 可调（200–200000）。 |
| 非 http/https 拒绝 | 通过 | 用例 `FetchUrlRejectionTests.test_non_http_scheme_is_rejected`。 |
| 缺主机/坏参数可读 | 通过 | 用例 `test_missing_host_and_bad_params_are_readable`。 |
| HTTP 非 2xx 可读 | 通过 | 用例 `test_http_error_status_is_readable`。 |
| 二进制内容拒绝 | 通过 | 用例 `test_binary_content_is_rejected`。 |
| 连接失败可读 | 通过 | 用例 `test_connection_failure_is_readable`。 |
| 本机地址绕过代理 | 通过 | 用例 `test_local_hosts_bypass_proxy`。 |
| PDF 文本提取 | **未覆盖用例** | 代码路径在 `tools/web_tools.py: _extract_pdf_text`，未安装 `pypdf` 时返回「未安装 pypdf，无法提取 PDF 文本（可选依赖；安装后可重试：pip install pypdf）」；当前没有 PDF 夹具用例。 |

## 4. 文件写/编辑 + 目录浏览（P0 #4，通过）

实现：`tools/file_tools.py`（`write_file` / `edit_file` / `list_dir`），与既有 `read_text_file` 共用固定项目根，拒绝 `../` 越界与根外绝对路径。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `write_file` 新建并报告字节 | 通过（实测 + 用例） | 用例 `WriteFileTests.test_creates_file_and_reports_size`；实测 → `{"ok": true, "path": "notes/a.txt", "bytes": 20, "created": true}`。 |
| 已存在文件默认拒绝覆盖 | 通过 | 用例 `test_existing_file_requires_overwrite_flag`；`overwrite=true` 时 `overwritten: true`。 |
| 写入后可读回 | 通过 | 用例 `test_written_file_can_be_read_back`。 |
| 参数非法可读 | 通过 | 用例 `test_invalid_params_are_reported`。 |
| 路径穿越/根外拒绝 | 通过 | 用例 `WriteFileTests.test_path_traversal_and_outside_root_rejected`、`EditFileTests.test_path_traversal_rejected`、`ListDirTests.test_traversal_and_absolute_outside_rejected`。 |
| `edit_file` 唯一命中替换一次 | 通过（实测 + 用例） | 用例 `EditFileTests.test_unique_match_replaces_once`；实测 → `{"ok": true, "replacements": 1, "bytes": 32}`。 |
| 0 次/多次命中报错 | 通过 | 用例 `test_zero_matches_is_an_error`、`test_multiple_matches_is_an_error`。 |
| 目标缺失或为目录可读 | 通过 | 用例 `test_missing_or_directory_target_is_readable`。 |
| `old` 为空被拒 | 通过 | 用例 `test_empty_old_is_rejected`。 |
| `list_dir` 树形 + 行数/大小 | 通过（实测 + 用例） | 用例 `ListDirTests.test_lists_tree_and_excludes_noise_dirs`；实测 `depth=2` → 1 个条目 `a.txt` 32 字节 2 行。 |
| 深度展开与子目录直列 | 通过 | 用例 `test_depth_two_expands_subdirectories`、`test_lists_subdirectory_directly`。 |
| 深度越界/目标非法可读 | 通过 | 用例 `test_depth_out_of_range_rejected`、`test_missing_directory_and_file_target_rejected`。 |

## 5. 受控 shell `run_shell`（P0 #5，通过）

实现：`tools/shell_tool.py`。命令解析成 argv 直接启动进程（不经 shell 解释器），Windows 内建命令经 `cmd.exe /c` 以 argv 转发；超时取 `SHELL_TIMEOUT`（默认 30s，1–600），输出超 `SHELL_MAX_OUTPUT_CHARS`（默认 8000）截断并标 `truncated`。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `readonly` 拒绝一切命令 | 通过 | 用例 `ReadonlyModeTests.test_readonly_rejects_every_command`。 |
| `ask` 放行白名单只读命令 | 通过（实测 + 用例） | 用例 `AskModeTests.test_ask_allows_whitelisted_echo`、`test_ask_allows_readonly_git_status`；实测 `run_shell("git log --oneline -1")` → `exit_code 0`，stdout 单行，`duration_ms 108`。 |
| `ask` 拒绝非白名单命令 | 通过 | 用例 `test_ask_rejects_non_whitelisted_command`；提示切 `auto`。 |
| `ask` 拒绝元字符 | 通过 | 用例 `test_ask_rejects_shell_metacharacters`（重定向、管道、命令串联、反引号与 `$` 均被拒）。 |
| 输出截断 + 标记 | 通过 | 用例 `test_ask_truncates_long_output_with_marker`（`SHELL_MAX_OUTPUT_CHARS=30`）。 |
| `auto` 放行任意命令 | 通过 | 用例 `AutoModeTests.test_auto_allows_commands_outside_the_whitelist`。 |
| 单次 `timeout` 覆盖并回显 | 通过 | 用例 `test_custom_timeout_is_respected_and_reported`。 |
| 参数非法/命令不存在可读 | 通过 | 用例 `InvalidInputTests.test_invalid_params_fail_readably`、`test_missing_binary_fails_readably`。 |
| 文件写是否受权限模式约束 | **未做** | `PERMISSION_MODE` 目前只拦 `run_shell`；`write_file`/`edit_file` 仍只受项目根限制。完整三档文件权限属阶段 III（`MASTER-PLAN` P1 #12），README 已按实际行为标注。 |

## 6. 事实记忆 `/memory`（P0 #6，通过）

实现：`agent/memory/facts.py`（`DATA_DIR/memory.json`，条目 `{"id","text","created_at"}`）+ `cli/commands.py: cmd_memory`；系统提示注入见 `agent/graph.py: _build_system_prompt` 的 `[长期记忆]` 段落（最近 20 条、单条截断 200 字）。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `add` / `list` 往返 | 通过（实测 + 用例） | 用例 `FactsStorageTests.test_add_and_list_roundtrip`；实测「已记住（fact_001）：偏好用中文回答，简洁一点」→ `/memory list` 列出 `fact_001` 与时间。 |
| 空正文拒绝 | 通过 | 用例 `test_blank_fact_is_rejected`。 |
| `forget` 接受 id 变体 | 通过（实测 + 用例） | 用例 `test_forget_accepts_id_variants`；实测「已忘记：fact_001」，随后 `/memory list` 输出「当前没有事实记忆条目」。 |
| 缺失 id 返回 False | 通过 | 用例 `test_forget_missing_id_returns_false`。 |
| 新 id 不撞现存编号 | 通过 | 用例 `test_new_ids_stay_above_existing_maximum`。 |
| 坏 JSON 降级空列表 | 通过 | 用例 `test_corrupted_json_degrades_to_empty_list`、`test_malformed_structure_and_blank_entries_are_skipped`。 |
| 系统提示注入 `[长期记忆]` | 通过 | 用例 `test_system_prompt_injects_facts_block`、`test_model_node_injects_facts_block_from_state`、`test_no_facts_means_no_block`、`test_block_contains_header_and_recent_facts`、`test_limit_and_text_truncation`。 |
| 命令级概览与用法/未命中 | 通过 | 用例 `MemoryCommandTests.test_add_list_forget_lifecycle`、`test_overview_reports_fact_count`、`test_usage_and_not_found_are_readable`；实测非法子命令给出用法行（`/memory`、`/memory add <内容>`、`/memory list`、`/memory forget <id>` 四种形式）。 |

## 7. 会话保存与恢复 `/chat`、`/resume`（P0 #7，通过）

实现：`agent/memory/sessions.py`（`DATA_DIR/sessions/<tag>.json`：`tag`、`saved_at`、`model`、`history`、`todos`；标签限 `[A-Za-z0-9_-]{1,32}`）+ `cli/commands.py` 的 `cmd_chat` / `cmd_resume`。

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `/chat save` 写快照并汇总 | 通过（实测 + 用例） | 用例 `ChatAndResumeCommandTests.test_chat_save_and_list`；实测「已保存会话快照「work」（2026-12-01 10:50:46）：历史：0 条 · 待办：0 条 · 模型：maas-qianwenaiapi/deepseek-v4.1-flash-1017」+ 快照文件路径。 |
| `/chat list` 列出快照 | 通过（实测 + 用例） | 同一用例；实测「会话快照（1 个，目录：…）」。 |
| 缺参数给用法、非法标签拒绝 | 通过 | 用例 `test_chat_usage_and_invalid_tag`。 |
| `/resume` 写回历史/待办并备份旧文件 | 通过（实测 + 用例） | 用例 `test_resume_restores_and_reports_backups`；实测「已恢复会话快照「work」… 覆盖前备份：无（原数据文件不存在）」，有旧文件时报告 `*.bak`。 |
| 模型只写回会话、不改配置 | 通过（实测 + 用例） | 实测「模型：…（已写入当前会话，未改动配置文件）」；用例 `test_resume_restores_and_reports_backups` 断言 `provider.set_active_model` 生效。 |
| 缺参数给用法与可用标签 | 通过 | 用例 `test_resume_usage_lists_available_tags`。 |
| 快照缺失/损坏可读、不覆盖现有数据 | 通过 | 用例 `test_restore_missing_or_corrupted_snapshot_fails_readably`、`test_resume_missing_snapshot_is_readable`、`test_resume_corrupted_snapshot_is_rejected`。 |
| 命名单调与快照目录约束 | 通过 | 用例 `SessionSnapshotTests.test_save_writes_snapshot_and_summary`、`test_load_and_list_sessions`、`test_list_sessions_flags_broken_and_skips_illegal_names`、`test_invalid_tag_is_rejected_without_writing`、`test_restore_without_live_files_reports_no_backup`。 |
| 快照不含密钥 | 通过（代码约定） | `agent/memory/sessions.py` 只序列化 `tag`/`saved_at`/`model`/`history`/`todos`，不落 `.env`、Key 或网关地址。 |

## 不在本阶段：MCP 与 UI

| 项目 | 状态 | 说明 |
| --- | --- | --- |
| MCP 客户端（P0 #8） | **阶段 II 进行中，未实现** | 仓库内没有 MCP 客户端模块（`agent/`、`tools/` 无 mcp 实现），`cli/completion.py` 只为 `/mcp__<server>__<prompt>` 预留了注释级扩展位；`list_tools()` 命名空间注册、连接失败降级都还没落地。 |
| Skills `/skills`、`/skill:<name>`、模板 `/prompts` | **阶段 II 进行中，未实现** | `COMMAND_HELP` 无这三项，输入会走未知命令提示；`cli/completion.py: register_commands()` 是它们的候选表入口。 |
| UI 复刻（分区面板/状态栏/输入框分离） | **阶段 IV 进行中** | 当前观感仍是 CLI v3 阶段 F/H 的启动页 + 命令面板 + 底部状态栏（见 `docs/acceptance-phaseF.md`、`docs/acceptance-phaseH.md`），Pi 式分区面板与 Hero 双列尚未做。 |

## 备注

- 本文引用的真实数字（token 用量、模型 id、时间戳）来自 2026-12-01 这台开发机的实测，换机器会变；测试项与命令可直接复现。
- 联网类工具的断言基于 mock transport（离线），真实搜索提供商与 PDF 夹具仍是待办；真实 Magpie 网关下的补全与快照行为见 `MASTER-PLAN` 9.3。
- 阶段 I 新增依赖：`prompt-toolkit>=3.0,<4`（声明依赖）；`pypdf` 为可选依赖，故意不写进 `requirements.txt`。
