# 工具能力标签（自动生成，勿手改）

本文件由 `cli/tests/test_tainted_guard.py` 生成并与 `TOOL_REGISTRY` 逐项比对；
修改工具定义后请重新生成，测试会在文档漂移时失败。

## 能力标签常量

`CAPABILITIES = {"delete", "execute", "persist", "read_external", "read_local", "send_external", "write_outside", "write_workspace"}`

含义：
- `read_local`：读取本地文件、本地配置或本地状态
- `read_external`：读取邮件、网页、远端服务等外部不可信内容
- `write_workspace`：只写工作区内文件或工作区内数据
- `write_outside`：可能写工作区外路径
- `execute`：执行命令、启动进程或操控浏览器产生动作
- `send_external`：对外发送数据（邮件、网页表单提交、点击外部页面）
- `persist`：创建或修改会自动运行、长期影响行为的数据（定时任务、监控、记忆、联系人、规则、技能）
- `delete`：删除或不可逆地改动用户数据（删日程、移动/归档邮件、删定时任务等）

tainted 守卫：当前会话读过外部内容后，带 `execute` / `send_external` / `persist` /
`delete` / `write_outside` 任一标签的调用一律返回 `needs_confirmation`（reason=tainted），
与权限模式无关；只带 `write_workspace` 的写工作区调用放行。MCP 工具一律视为
`execute`、`send_external`、`read_external`。

## 敏感写入路径（A2）

命中以下敏感判定的写目标按 `persist` 判定（tainted 守卫下需要确认，四个写
文件工具与 `mail_save_attachment` 一致）：工作区内返回
`{"write_workspace", "persist"}`，工作区外返回
`{"write_outside", "persist"}`。

### agent 配置面（按真实函数取目录，不看工作区内外）

- 项目技能目录 `project_skills_dir()`：开发态 `<仓库根>/cli/skills`，打包态 `<安装目录>/skills`；
- 用户技能目录 `user_skills_dir()`：开发态与打包态均为 `<app_data_dir()>/skills`（Windows `%APPDATA%\personal-agent\skills`，其他平台 `~/.local/share/personal-agent/skills`）；
- 项目提示词目录 `project_prompts_dir()`：开发态 `<仓库根>/cli/prompts`，打包态 `<安装目录>/prompts`；
- 用户提示词目录 `user_prompts_dir()`：开发态与打包态均为 `<app_data_dir()>/prompts`；
- 当前数据目录 `agent.memory.paths.data_dir()`：开发态默认 `<仓库根>/cli/data`，打包态默认 `<app_data_dir()>`；`DATA_DIR` 环境变量可覆盖两者；
- 应用数据目录 `app_data_dir()`：开发态与打包态相同（Windows `%APPDATA%\personal-agent`，其他平台 `~/.local/share/personal-agent`）；
- `.env` 文件本身 `env_file_path()`：开发态 `<仓库根>/cli/.env`，打包态 `<app_data_dir()>/.env`。

豁免：当 `workspace_base()` 是数据目录或 `app_data_dir()` 的严格子目录（不等于
它本身；桌面端备用工作区 `<DATA_DIR>/workspace`）时，位于 `workspace_base()`
子树内的目标不因「位于数据目录内」这一条算敏感；技能目录、提示词目录、
`env_file_path()` 与下面的文件名/目录/路径清单照常判定。工作区等于数据目录
本身时不豁免；开发态 `workspace_base()` 为 `<仓库根>/cli`（`PROJECT_ROOT`，包含数据目录），不适用豁免。

### 文件名、目录与路径清单

- 文件名（任意层级，不区分大小写）：`.env`、`.env.*`、`.envrc`、`.git`、`.gitmodules`、`AGENTS.md`、`CLAUDE.md`、`PERSONAL_AGENT.md`；其中 `.env.*` 按前缀匹配（如 `.env.local`）；
- 目录（其下任意文件）：`.git/`、`.github/`；
- 路径（相邻两段）：`.vscode/tasks.json`。

比较前对路径每一段去掉末尾的空格和点并转小写（Windows 会把 `.git.`、
`AGENTS.md ` 当作 `.git`、`AGENTS.md`）。`.git` 作为文件（git 的 gitfile，
内容 `gitdir: <目录>`）同样按敏感路径处理，切断「写 `.git` 指向任意目录，
再写 `core.fsmonitor` 等配置」的绕过链（A1）。`calendar_export_ics` 接入
`write_capabilities_for_path`，与写文件工具一样按目标路径判定能力。

## 外部来源文件读取（A4 / A3）

`mail_save_attachment` 与 `download_url` 写出的文件登记在
`DATA_DIR/external-files.json`（规范化路径、sha256、来源；最多 10000 条、
保留 90 天；文件缺失或损坏时按空表处理，下次登记时先经 `daemon/backups.py`
备份再重建，老格式迁移幂等）。`read_text_file`、`read_attachment`、
`read_office_document`、`read_many`、`grep_files`、`file_index_search`
读到已登记且 sha256 未变的文件时（多文件结果里任一文件命中，整个结果包裹），
结果用 `wrap_untrusted` 包裹并置会话 tainted；`run_shell` 的命令文本里出现
任一登记文件的文件名（不区分大小写）时同样包裹并置 tainted（保守近似，常见
文件名会多标）。文件被用户修改（sha256 变）后按普通文件处理。

已知限制：经 `run_shell` 复制或改名后再用新名字读取、或命令里用通配符、
变量、间接引用（如 `cat downloads/*.txt`）读取，不追踪。命令里只给目录（如 `grep -r`、`find … -exec cat`）读取时不追踪。

## 路径里的冒号（A5）

路径解析（写文件/编辑/列目录、补丁、Office 文档）在所有平台上一律拒绝含冒号的
路径，唯一例外是开头的盘符（`^[A-Za-z]:[\\/]`，如 `C:/`、`C:\`）。Windows 上
冒号会落到 NTFS 备用数据流（如 `AGENTS.md::$DATA` 写入 `AGENTS.md` 主数据流），
按文件名判断会绕过敏感写入清单，因此不分平台拒绝。

已知限制：Linux/macOS 上名称含冒号的普通文件（如 `10:30.log`）不能再用这些
工具读写。

## 撤销（/undo）的已知限制（C5）

`/undo` 只跟踪写文件类工具记录的文件改动清单；经 `run_shell` 等命令删除或改动的文件不能 `/undo` 恢复。

## 早报（C2 / A4）

早报 `daily_briefing` 标记为 `returns_untrusted`：未读邮件主题等外部文本按
`wrap_untrusted` 包裹并置会话 tainted（来源 `mail:<账户>`，未配置邮箱时为 `external`）。
「等你批准的 N 件事」「昨天 agent 做了什么」两节只含工具名、打码后的邮箱、
条数与计数，不含邮件主题/正文、日程标题或操作记录 summary 等外部文本。

## 全部内置工具（72 个）

| 工具 | mutating | confirm_required | capabilities | 按调用判定 |
|---|---|---|---|---|
| `summarize_items` | 否 | 是 | `read_local` | 否 |
| `add_todo` | 是 | 否 | `write_workspace` | 否 |
| `list_todos` | 否 | 是 | `read_local` | 否 |
| `complete_todo` | 是 | 否 | `write_workspace` | 否 |
| `read_text_file` | 否 | 是 | `read_local` | 否 |
| `read_attachment` | 否 | 否 | `read_local` | 否 |
| `read_office_document` | 否 | 否 | `read_local` | 否 |
| `write_office_document` | 是 | 是 | `write_workspace` | 是 |
| `write_file` | 是 | 是 | `write_workspace` | 是 |
| `edit_file` | 是 | 是 | `write_workspace` | 是 |
| `list_dir` | 否 | 是 | `read_local` | 否 |
| `grep_files` | 否 | 是 | `read_local` | 否 |
| `read_many` | 否 | 是 | `read_local` | 否 |
| `run_shell` | 是 | 是 | `execute` | 是 |
| `web_search` | 否 | 是 | `read_external` | 否 |
| `fetch_url` | 否 | 是 | `read_external` | 否 |
| `calendar_add` | 是 | 否 | `persist` | 否 |
| `calendar_list` | 否 | 否 | `read_local` | 否 |
| `calendar_today` | 否 | 否 | `read_local` | 否 |
| `calendar_remove` | 是 | 是 | `delete` | 否 |
| `calendar_remind_due` | 否 | 否 | `read_local` | 否 |
| `mail_list` | 否 | 否 | `read_external` | 否 |
| `mail_read` | 否 | 否 | `read_external` | 否 |
| `mail_save_attachment` | 是 | 否 | `write_workspace` | 是 |
| `mail_send` | 是 | 是 | `send_external` | 否 |
| `mail_draft` | 是 | 否 | `write_workspace` | 否 |
| `mail_mark` | 是 | 是 | `delete` | 否 |
| `mail_move` | 是 | 是 | `delete` | 否 |
| `mail_archive` | 是 | 是 | `delete` | 否 |
| `mail_accounts` | 否 | 否 | `read_local` | 否 |
| `mail_list_folders` | 否 | 否 | `read_external` | 否 |
| `mail_search` | 否 | 否 | `read_external` | 否 |
| `mail_triage` | 否 | 否 | `read_external` | 否 |
| `calendar_import_ics` | 是 | 否 | `persist` | 否 |
| `calendar_export_ics` | 是 | 是 | `write_outside`, `write_workspace` | 是 |
| `calendar_accept_invite` | 是 | 是 | `persist`, `read_external` | 否 |
| `contact_lookup` | 否 | 否 | `read_local` | 否 |
| `browser_open` | 是 | 否 | `read_external` | 否 |
| `browser_read` | 否 | 否 | `read_external` | 否 |
| `browser_click` | 是 | 是 | `send_external` | 否 |
| `browser_fill` | 是 | 是 | `send_external` | 否 |
| `browser_screenshot` | 是 | 否 | `read_external`, `write_workspace` | 否 |
| `propose_patch` | 否 | 是 | `read_local` | 否 |
| `apply_patch` | 是 | 是 | `write_workspace` | 是 |
| `download_url` | 是 | 是 | `write_workspace` | 是 |
| `load_skill` | 否 | 是 | `read_local` | 否 |
| `spawn_subagent` | 否 | 是 | `read_external`, `read_local` | 否 |
| `run_in_background` | 是 | 是 | `execute` | 否 |
| `echo_params` | 否 | 是 | `read_local` | 否 |
| `file_index_build` | 是 | 否 | `persist` | 否 |
| `file_index_search` | 否 | 否 | `read_local` | 否 |
| `file_index_status` | 否 | 否 | `read_local` | 否 |
| `file_index_clear` | 是 | 是 | `delete` | 否 |
| `watch_add` | 是 | 否 | `persist` | 否 |
| `watch_check` | 否 | 否 | `read_local` | 否 |
| `watch_list` | 否 | 否 | `read_local` | 否 |
| `watch_remove` | 是 | 是 | `delete` | 否 |
| `daily_briefing` | 否 | 否 | `read_external`, `read_local` | 否 |
| `schedule_create` | 是 | 是 | `persist` | 否 |
| `schedule_list` | 否 | 否 | `read_local` | 否 |
| `schedule_delete` | 是 | 是 | `delete` | 否 |
| `gateway_health` | 否 | 否 | `read_external` | 否 |
| `triage_windows` | 否 | 否 | `read_local` | 否 |
| `triage_port` | 否 | 否 | `read_local` | 否 |
| `triage_process` | 否 | 否 | `read_local` | 否 |
| `triage_proxy` | 否 | 否 | `read_external`, `read_local` | 否 |
| `triage_disk` | 否 | 否 | `read_local` | 否 |
| `pipeline_add` | 是 | 否 | `persist` | 否 |
| `pipeline_dedup` | 否 | 否 | `read_local` | 否 |
| `pipeline_status` | 否 | 否 | `read_local` | 否 |
| `pipeline_group` | 是 | 否 | `persist` | 否 |
| `pipeline_ledger` | 否 | 否 | `read_local` | 否 |
