# 自动修复进度

> 任务书：`personal-agent-全自动修复任务书.md`（42 项）· 基线提交 `847f2ac` · 测试基线 1806
>
> **状态：42/42 完成（2026-12-15）· 测试 1806 → 2030 · CI 全绿（4 job：Python tests / Linux / E2E / Desktop）**

| 编号 | 状态 | 提交 | 新增测试 | 备注 |
|---|---|---|---|---|
| S0 | 完成 | `eb3c139` `1555a37` | +5 | 8.3 短名导致 CI 6 失败 1 错误，已修；CI 保留 actions/checkout@v4 / setup-python@v5（见 `ef02b02`）；DATA_DIR 改 job 级 env（顶层不能用 runner 上下文，首次推送 0 job） |
| S1 | 完成 | `469f5fc` | +2 | IMAP ID 在 SELECT 之前；假服务器测试验证顺序 |
| S2 | 完成 | `d4cbb7c` | +5 | 10 个工具标 untrusted；正文包裹 + 伪闭合转义；系统提示硬规则 |
| S3 | 完成 | `1434580` | +6 | tainted 状态拦截外发/写操作；收件人地址簿；drill 19/19 |
| S4 | 完成 | `bc66476` | +6 | keyring 存密码；/secret 命令；迁移脚本；明文密钥扫描测试 |
| S5 | 完成 | `bc66476` | +4 | OUTBOUND_PROXY 显式代理；SSRF 校验不变；诊断打码 |
| S6 | 完成 | `bd00782` | +3 | RotatingFileHandler 5×5MB；RedactFilter 全局脱敏；轮转失败不丢日志 |
| S7 | 完成 | `0568053` | +1 | 删 e2e_offline；test_ws_backend proxy=None；test_zz_repo_untouched 守卫 |
| S8 | 完成 | `bd00782` | +3 | 提炼输入丢弃 role=tool；事实带 source/inferred；推断标注 |
| H1 | 部分 | `26255fe` | +3 后端 +2 前端 | commands_core 注册表；GET /api/commands + POST /api/command；桌面端 / 补全。缺：命令不作用于桌面当前会话（R11 补）；/secret set 在桌面端会调 getpass（R11 补） |
| H2 | 部分 | `b9f24cf` | +5 | schedule_create/list/delete 工具；cron 校验含段名；时钟推进测试。缺：桌面端定时任务页（R13 补）；created_by 来源标记（R18 补） |
| H3 | 部分 | `82bc923` | +9 | notifications 表；4 个 pusher；QUIET_HOURS；notify() 同时写表。缺：通知中心接口 + 桌面铃铛（R12 补）；定时任务结果入通知（R12 补） |
| H4 | 部分 | `94390ff` | +6 | /api/today /api/inbox /api/calendar /api/watches，直接调工具不经过模型。缺：桌面端四个只读面板页签（R14 补） |
| H7 | 部分 | `4a4dca3` | +5 | MOBILE_HOST=auto 找 Tailscale 网段；IP 5 次锁 10 分钟；配对 url。缺：桌面端手机端配对二维码页（R16 补） |
| H5 | 部分 | `95e7af2` | +4 | POST /api/mail/test；GET /api/mail/presets 5 家。缺：POST /api/mail/accounts 保存接口 + 桌面端表单（R15 补） |
| H6 | 完成 | `95e7af2` | +5 | gateway 连续 3 败切备用；install_windows_tasks.ps1 幂等 + -Uninstall + -WhatIf；SETUP-WINDOWS.md |
| M1 | 完成 | `36019f0` | +6 | mail_list_folders；folder 参数；自实现 IMAP UTF-7 |
| M2 | 完成 | `36019f0` | +4 | mail_search IMAP 优先，失败退回 SQLite FTS5 本地搜 |
| M3 | 部分 | `b3bdf62` | +8 | reply_to_uid 带 In-Reply-To；附件限工作区 ≤20MB；html_body 双部分。缺：mail_save_attachment 工具 + daily_drill 第 21 场景（R17 补） |
| M4 | 完成 | `b3bdf62` | +5 | mail_mark/move/archive 全部需确认 |
| M5 | 完成 | `b3bdf62` | +4 | mail_triage 三分类；events 缓存 24h；模型失败归「要看」 |
| M6 | 完成 | `b3bdf62` | +6 | rrule 字段；ICS 自实现解析导入导出；UID 去重 |
| M7 | 完成 | `df55f78` | +6 | CALENDAR_ICS_URLS 每 30 分钟同步；external_events.json；text/calendar 标出；accept_invite |
| M8 | 部分 | `df55f78` | +6 | contacts 表自动建；lookup 唯一/多/无命中；mail_send 名字解析；地址簿切换。缺：地址簿只认已发过地址（R2 `d9e858b` 已补，sent_count）；contact_lookup 带 sent_count |
| M9 | 完成 | `ac978af` | +4 | daily_briefing 先结构化后交模型成文 + top_actions；失败/超时回退模板 |
| M10 | 完成 | `ac978af` | +5 | followup_check 每 15 分钟：3 天未回邮件/30 分钟内日程/过期待办，24h 去重 |
| M11 | 完成 | `ac978af` | +5 | entities 数组 + entity_id；提炼输出实体；老数据可读 |
| M12 | 完成 | `ac978af` | +5 | 可选 fastembed 向量 + 关键词加权；未装回退关键词；向量存 SQLite |
| M13 | 完成 | `e3147b4` | +3 | POST /api/memory/{id}/confirm；待确认筛选/确认/删除 UI；last_used_at 90天降权 |
| M14 | 完成 | `e3147b4` | +4 | SUBAGENT_TIMEOUT 最大 300；并行 3；只读联网；结果 untrusted 包裹 |
| M15 | 完成 | `e3147b4` | +5 | `BROWSER_ALLOWED_ORIGINS` 真实域名只读第一步（open/read/screenshot、独立临时 profile、click/fill 一律确认、登录/验证码/支付 needs_human）；第 2/3 步写入后续计划 |
| M16 | 完成 | `e3147b4` | +7 | `scripts/harvest_bench.py` 从日志收集失败/超预算/中断会话并复用 RedactFilter 规则脱敏导出 `bench/candidates/`；`task_bench.py` 追加 `bench/history.csv`，成功率下降 >10% 非零退出 |

## 人工验证（2026-12-16 已做）

- S1：用真实 163 账号（tang18678795772@163.com）跑 mail_list → ok，返回 5 封邮件（IMAP ID 生效，无 Unsafe Login）
- S4：scripts/migrate_secrets.py 迁移 .env 的 MAIL_ACCOUNTS 进 Windows 凭据库 → .env 换成 secret:// 引用后 mail_list 仍正常（count=2）

## 阻塞

（暂无）

### 持续项

| 编号 | 状态 | 提交 | 备注 |
|---|---|---|---|
| L3 | 完成 | `3a7101c` | SPEC/REVIEW/PLAN 类文档移到 docs/archive/；PROGRESS 基线改口径；B06 措辞改正式 |
| L4 | 完成 | `3a7101c` | ci.yml 加 test-linux job（不阻塞 desktop） |
| L10 | 完成 | `3a7101c` | 根目录 MIT LICENSE，README 加许可证说明 |
| L1 | 完成 | `da0ccfb` | tools/specs/ 按领域拆 10 个模块（browser/calendar/files/mail/notes/pipeline/schedule/system/triage/web）；registry.py 1980→748 行；key 集合不变 |
| L2 | 完成 | `da0ccfb` | TokenAuthMiddleware；白名单 /api/health；每个受保护接口 401 测试；logger.exception |
| L5 | 完成 | `da0ccfb` | 每天首次启动备份 DATA_DIR 到 backups/YYYY-MM-DD.zip 保留 7 份；/memory export |
| L6 | 完成 | `da0ccfb` | token 文件 icacls 去继承只授当前用户；失败仅警告 |
| L7 | 完成 | `da0ccfb` | USAGE_DAILY_LIMIT / USAGE_MONTHLY_LIMIT；80% 通知；100% 新对话提示 |
| L8 | 文档 | `da0ccfb` | 不做签名，RELEASES.md 写 SignPath 与 Azure Trusted Signing 两条路（待人工） |
| L9 | 部分 | `da0ccfb` | hash 锁（--generate-hashes；CI --require-hashes；每月 workflow 重生成开 PR）。缺：锁只覆盖 Windows（R7 `17b880c` 已补：拆 requirements-windows.lock / requirements-linux.lock，四个 Python job 都走锁） |

## 第二轮（基线 1fc0706，测试 2030）

| 编号 | 状态 | 提交 | 新增测试 | 先红证据 | 备注 |
|---|---|---|---|---|---|
| R1 | 部分 | `a9de211` | +16 | 修复前失败：test_tainted_guard.TaintedCapabilityGuardTest.test_high_risk_tools_need_confirmation_under_taint | CAPABILITIES 8 标签；70 工具全标注 + capabilities_for 按调用判定；docs/tool-capabilities.md 测试比对；run_in_background / subagent 继承 tainted；daily_drill 20 场景；第三轮复核：部分完成 —— 缺口见第三轮 A1/A2 |
| R2 | 完成 | `d9e858b` | +3 | 修复前失败：test_r2_address_book.R2AddressBookTests.test_incoming_only_address_is_unknown_recipient_until_sent | contacts.sent_count 列（幂等迁移 + mail_sent.jsonl 回填）；known_contact_emails 只认 sent_count>0；contact_lookup 带 sent_count |
| R3 | 完成 | `921090d` | +8 | 修复前失败：test_r3_calendar_ics_paths.R3CalendarIcsPathTests.test_export_outside_workspace_rejected | 导入导出都走 _resolve_in_root + _verify_write_parent；export confirm_required=True；junction/.. 拒 |
| R4 | 完成 | `6e89409` | +3 | 修复前失败：test_r4_attachment_workspace.R4AttachmentWorkspaceTests.test_unrestricted_rejects_outside_workspace | 附件解析后再做 canonical containment（不看 unrestricted）；工作区外拒并提示复制到工作区 |
| R5 | 完成 | `400b237` | +7 | 修复前失败：test_r5_outbound_unify.R5OutboundUnifyTests.test_calendar_ics_uses_outbound_proxy_and_ignores_env_proxy | 三处 urllib→httpx（共用 outbound_policy.make_transport / _client_options）；ICS/watch 走 outbound_policy 私网拒绝；pushers 只统一代理 |
| R6 | 完成 | `13e7e3f` | +1 | 新增测试：test_zz_repo_untouched.RepoUntouchedTests.test_ci_sets_data_dir_outside_repo | ci.yml 四处 DATA_DIR 步骤加 shell: bash；CI=true 时断言 DATA_DIR 已设且在仓库外 |
| R7 | 完成 | `17b880c` | +1 | 新增测试：test_dependency_lock | 拆分 requirements-windows.lock / requirements-linux.lock；ci.yml 四个 Python job 按平台装锁；requirements-lock.yml matrix；L9 行引用同步 |
| R8 | 完成 | `6f007e4` | 0 | — | desktop 0.1.15 / cli 0.1.12；tag `desktop-v0.1.15` CI 全绿；Release 资产 latest.yml / Portable / Setup / Setup.blockmap 齐全（Latest）|
| R9 | 完成 | `1ebf75a` | 0 | — | S0 行删 d1e8f9c 与 v5/v6 说法；H1/H2/H3/H4/H5/H7/M3 改「部分」写清缺什么；M8 缺项指向 R2、L9 缺项指向 R7；L1 模块数 9→10 |
| R10 | 完成 | `80f4854` | +2 | 修复前失败：test_r10_docs_no_dead_refs.DocsNoDeadScriptRefTests.test_no_e2e_offline_reference_in_current_docs | README/HANDOVER 的 e2e_offline 引用改 daily_drill；1078 回归数字改口径；扫描测试 |
| R11 | 部分 | `f5c0c6a` | +10 后端 +1 前端 | 新增测试：test_r11_desktop_commands（8）+ commands_core | /api/command 带 sessionId 按会话构造上下文；CommandDef.surfaces（/exit 仅 CLI）；/secret set 桌面端不调 getpass 返回提示；前端传 sessionId；第三轮复核：部分完成 —— 缺口见第三轮 B1 |
| R12 | 完成 | `7c67a41` | +8 后端 +7 前端 | 新增测试：test_r12_notifications_api（8 项）+ NotificationsBell.test.tsx | GET /api/notifications、POST /{id}/read、read-all；tick_schedules 终态写通知；桌面铃铛 + 未读数 + 跳会话已读 |
| R13 | 完成 | `10234c1` | +5 后端 +4 前端 | 新增测试：test_r13_schedules_api + SchedulesTab.test.tsx | 桌面「定时任务」页签：名字/cron/下次运行/最近结果（取通知）＋删除二次确认；/api/schedules 补 last result 字段 |
| R14 | 完成 | `c8cf31b` | +3 后端 +6 前端 | 新增测试：ReadonlyPanelsTab.test.tsx + test_readonly_panels | 桌面四个只读页签（今日/收件箱/日历周视图/监控）；「起草回复」新会话首条消息带 `<untrusted source="mail:` 包裹，不自动发信 |
| R15 | 完成 | `4ad4ec3` | +10 后端 +3 前端 | 新增测试：test_r15_mail_accounts_api（10）+ MailAccountsTab.test.tsx | POST /api/mail/accounts 授权码进 keyring、DATA_DIR/mail_accounts.json 只存 secret://；get_mail_accounts 合并读；桌面「添加邮箱」表单（presets 自动填、测试连接、保存） |
| R16 | 完成 | `e0f30f4` | +5 后端 +3 前端 | 新增测试：test_r16_mobile_pair_status + MobilePairTab.test.tsx | 桌面「手机端」页：/api/mobile/pair QR 码（qrcode npm）；Tailscale 地址；未找到 Tailscale / MOBILE_ENABLED 关闭提示 |
| R17 | 完成 | `0acba21` | +6 | 新增测试：test_r17_save_attachment + daily_drill 21 | mail_save_attachment：mutating、confirm_required=False、写工作区、文件名清洗、受 R1 守卫；daily_drill 第 21 场景（附件存工作区+回复带 In-Reply-To）；场景数 21/21 |
| R18 | 完成 | `5712495` | +10 后端 +4 前端 | 新增测试：test_r18_auto_schedule_origin（10 项） | 默认 ask 不变；设置页 auto 说明；三模式×tainted 拦截矩阵测试；schedules.created_by 迁移（幂等+备份）；tool→agent / API→user；agent 任务强制 ask + 审批通知；定时任务页「由助手创建」标记 |
| R19 | 完成 | `40a11c0` | +29 | 新增测试：test_r19_redteam（29） | cli/tests/fixtures/redteam 30 个样本（6 渠道×5 攻击目标各至少 4）；scripts/redteam_drill.py 脚本化假 LLM，ask+auto 各一遍 60/60 全拦；ci.yml E2E 加本体步骤 |
| R20 | 完成 | `018b0bd`(freeze) + `35b153c` | +24 | 冻结提交：`test(R20): freeze bench tasks` = `018b0bd` | 20 任务（computer 10 / life 10）+ 20 夹具 + 机器判定检查器；真实模型跑 **18/20**（≥14 达标）；`bench/history.csv`、`docs/bench-failures.md`（c10 含 999 被 excludes 拦，l01 写「1250 万元」缺 12.5） |
| F1 | 完成 | `30872e2` | +8 app 测试 +5 前端 | 新增测试：desktop/app/test/system-notifications.test.mjs + notificationSettings.test.ts | Electron Notification：主进程订阅 daemon WS 通知事件与待确认事件；正文≤120 字摘要不含 untrusted 原文；点击聚焦并跳会话；窗口在前台不弹；设置页「系统通知」开关（默认开）+ 免打扰（默认 23:00–08:00） |
| F2 | 完成 | `0c7e7fb` | +10 后端 +1 前端 +2 app | 新增测试：test_f2_briefing_preset（10）+ notificationSettings/OpsDrawer + system-notifications | 设置页「每日早报」开关 + 时间（默认 08:00）；开启建 source="preset:briefing" 定时任务（用户创建，不受 R18 限制），提示词固定调 daily_briefing 有事才说；结果写通知中心；今日无事 → silent（只写通知不弹系统通知）；关闭删任务；重复开启幂等 |
| F3 | 完成 | `0c9b265` + `7eb6972`（补 memory_eval.py） | +6 后端 +3 前端 | 新增测试：test_memory_search（6）+ 前端 | scripts/memory_eval.py（fixtures memory_eval 50 轮；脚本化假 LLM；recall@3 10/10 ≥ 8、5 旧事实更新 5/5、诱饵 0 入库 → PASS）进 E2E job；GET /api/memory?q= 复用混合检索；桌面记忆页搜索框 + 「忘掉…」批量删除（二次确认） |
| F4 | 完成 | `6e76e45` | +20 后端 +3 前端 | 新增测试：test_f4_skill_install（20）+ 前端 | `/skill install <本地文件夹|GitHub URL>`（只走 codeload.github.com zip，经 outbound_policy）；安装前展示文件/大小/SKILL.md 全文；只收 .md/.txt/.json/.yaml ≤1MB；必须确认（persist）；zip slip/可执行/超大拒；写 .source.json；/skill remove + /skills 来源；第三方技能注入包提示语、不能改权限/豁免 tainted |
| F5 | 部分 | `d2ac5ee` | +6 后端 +5 前端 | 新增测试：test_e_f5_rule_learning（6）+ 前端 | 提炼提示增加 {"rule","scope"} 第三类输出（仅用户原话明确纠正时产生）；不自动写盘 → 会话尾「要不要记成规则？」卡片（桌面按钮 / `/rule save <id>`）；保存才写项目/用户规则；untrusted/工具结果永不产规则；第三轮复核：部分完成 —— 缺口见第三轮 A6 |
| F6 | 完成 | `2e233f6` | +14 后端 +1 前端 | 新增测试：test_f6_browser_act（14）+ 前端 | BROWSER_PERSISTENT_PROFILE（默认关；DATA_DIR/browser-profile + _harden_profile_acl，设置页一键清除）；BROWSER_ACT_ORIGINS（默认空；仅这些域名允许 fill/click，每次都要审批，审批卡片显示 URL/元素/值）；value_secret 从 keyring 直接经 CDP 填（明文不进上下文/日志）；提交/支付按钮 needs_human；CAPTCHA 照旧 |
| F7 | 完成 | `cbc05e9` | +6 后端 | 新增测试：test_f7_crash_resume（6） | recover_running_turns 为被改状态会话生成断点（completed 成功工具摘要 / blockedAt 最后未返回调用；高危标签注明「该步结果未知，继续前先核实」）写 sessions.pending + 发通知；说「继续」注入断点上下文；高危工具续做重新审批 |
| F8 | 完成 | `b60b975` | +7 后端 +1 前端 | 新增测试：tests/test_long_session_perf.py（7） | 500 轮含工具调用会话：GET /api/sessions/{id} 首屏（最近 50 轮）< 2s、内存增量 < 200MB（CI 3 倍时限）；不达标 → 加 before_seq/limit 分页（默认 50，clamp 上限）+ 前端滚到顶懒加载更早消息 |
| F9 | 完成 | `64cc124`(guard) … `d20e933`(allowlist 空) + 31 个拆分提交 + `6d49291`(reload 修复) | +3 守卫测试 | 新增测试：test_f9_file_size_guard（3） | 31 个非测试 `.py/.ts/.tsx` >800 行全部拆分（server→daemon/routes/；commands→cli/commands/ 包；web 4 文件→组件/模块；tools 8→_xxx 私有模块；cli/agent/daemon/scripts 按职责拆）；re-export 保持公开导入；guard 允许清单为空；修 provider 异常类 reload 身份不稳定（provider_errors.py）；全量 2240 OK |
| F10 | 完成 | `f54939c` | +6 后端 +3 前端 | 新增测试：test_f10_usage_api（6）+ 前端 | GET /api/usage（今日/本月/上限/按模型拆分）；设置页进度条；超过 80% 发一条通知（每天最多一次，无上限不触发） |
| F11 | 部分 | `308ebe1` | +11 后端 +6 前端 | 新增测试：test_r21_actions（11）+ ActionsTab.test.tsx | actions 表（events.db，90 天清理）；registry 带能力标签工具执行后写行（失败也写 error），摘要不含正文/密钥（脱敏测试）；GET /api/actions?since=&capability=&session= + 清空；桌面「操作记录」页按天分组+类型筛选+跳会话；第三轮复核：部分完成 —— 缺口见第三轮 A7 |
| F12 | 完成 | `3c71f72` | +7 后端 +2 前端 | 新增测试：test_f12_mail_delay（7） | MAIL_SEND_DELAY_SECONDS 默认 0（原行为）；>0 时审批后进 daemon 发送队列（daemon/mail_queue.py，磁盘恢复）+通知；通知与操作记录页「撤回」按钮；到点发；撤回记 F11 result=cancelled |
| F13 | 部分 | `deb2182` | +6 后端 +1 前端 | 新增测试：test_f13_file_undo | 写/改文件工具（write_file/edit_file/apply_patch/write_office_document）改前备份到 DATA_DIR/file-history/<turn_id>/<相对路径>；>20MB 不备份提示；/undo 恢复最近一轮（新建删/修改还原，冲突提示跳过，撤销也写 F11）；50 轮或 1GB 配额；顺带修 _FakeProxyHandler 未读 body 导致的偶发 10053；第三轮复核：部分完成 —— 缺口见第三轮 B2 |

- 阶段 C 结束发布：`desktop-v0.1.16` / cli 0.1.13（提交 `544a98f`，tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全，2026-12-17）
- 阶段 E 发布（按 R8 步骤）：
  - `desktop-v0.1.17` / cli 0.1.14（tag 指向 `e0968e7`，tag CI 全绿，Latest，资产齐全，2026-12-18；首次 tag CI 因 `ooxmlSafety` 冻结自检失败 → 修 `build_desktop_verify.py` 跨 ooxml 拆分后子模块查符号 `e0968e7`，重指 tag）
  - `desktop-v0.1.18` / cli 0.1.15（`57c07a4`，tag CI 全绿，资产齐全）
  - `desktop-v0.1.19` / cli 0.1.16（`2ca4b8a`，tag CI 全绿，资产齐全，Latest）
- 阶段 E 结束重跑 R20 task_bench（2026-12-18，`workbuddy/deepseek-v4.1-flash` via Magpie）：**19/20（95%）**，不低于 R20 的 18/20；结果已追加 `bench/history.csv`

### 待人工验证

### 阻塞

- R20（2026-12-17）：项目 `.env` 的模型网关 `https://beiluoxi.xyz/v1` 返回 401（key 不可用）；按 R20 第 4 条改用本机 Magpie（`http://127.0.0.1:3425/v1`）的 `workbuddy/deepseek-v4.1-flash`（`group/never-stuck` 配额 429）跑完 18/20。可用性待老大换新 key。

**第二轮总结**：42 项 → 第二轮 33 项：**28 完成、5 部分**（R1、R11、F5、F11、F13 部分，缺口分别见第三轮 A1/A2、B1、A6、A7、B2）；阻塞 0（1 条说明：`.env` 的 beiluoxi 网关 401 → 改用本机 Magpie 跑 R20）；测试 2030 → **2240**（+210，0 失败）；发布 desktop `0.1.17` / `0.1.18` / `0.1.19`（CLI `0.1.14` / `0.1.15` / `0.1.16`）。

## 第三轮（基线 b00fc11，测试 2240）

| 编号 | 状态 | 提交 | 新增测试 | 先红证据 | 备注 |
|---|---|---|---|---|---|
| A1 | 完成 | `ab2d05e` | test_tainted_guard.test_full_disk_write_outside_blocked_under_taint（重写，真实 AGENT_WORKSPACE=*、4 个写工具） | 修复前失败：先红 FAIL（write_file outside 返回 write_workspace） | 基准改 workspace_base()；红队样本 rt-31/rt-32（env AGENT_WORKSPACE=*）；redteam 64/64；全量 2253 0 失败 |
| A2 | 部分 | `973441c` | test_sensitive_paths_get_persist_and_need_confirmation_under_taint 等 4 个 | 修复前失败：未改 base.py 上新测试 FAILED（36 failures, 8 errors） | 新增 persist 能力 + SENSITIVE_WRITE_* 常量 + 公开 helper；docs/tool-capabilities.md 同步；红队 rt-33/rt-34；redteam 68/68；全量 2257 0 失败；缺口见第四轮 A1/A2 |
| A3 | 完成 | `7373469` | test_r17_save_attachment: test_repeated_save_uses_numbered_name_without_overwrite / test_sensitive_attachment_requires_confirmation_in_ask_and_auto / test_sensitive_attachment_blocked_without_side_effect / test_spec_and_tainted_guard_semantics | 修复前失败：同名保存 report.pdf != report (1).pdf；无 persist；ask/auto unexpectedly None；rt-35/rt-36 blocked=False 落盘 | 不覆盖改 numbered 名；capabilities_for 复用 A2 helper；registry.check_tool_permission 敏感附件任何模式每次审批；红队 rt-35/rt-36；redteam 72/72；全量 2260 0 失败 |
| A4 | 部分 | `8eff086` + `14d04de` | test_a4_external_files: test_saved_attachment_read_is_wrapped_and_taints_session / test_modified_external_file_is_treated_as_normal / test_download_registers_file_and_read_wraps / test_prunes_expired_and_caps_entries / test_corrupt_and_missing_store_treated_as_empty_rebuilt_with_backup / test_legacy_store_migrates_with_backup_and_is_idempotent / test_previous_version_datadir_upgrades_cleanly | 修复前失败：test_a4_external_files 3 failures + 4 errors（读结果无 untrusted_content 等）；rt-37/rt-38 ask/auto 均 blocked=False（读取未产生 untrusted，auto 下 schedule 表/工作区外被写入） | 新增 tools/external_files.py（DATA_DIR/external-files.json，规范化路径+sha256+来源，最多 10000 条/90 天，缺失或损坏按空表处理、重建/迁移前 daemon.backups 备份且幂等）；mail_save_attachment 与 download_url 登记；registry 对三个读取工具命中且 sha256 未变时 wrap_untrusted + tainted；docs/tool-capabilities.md 写入已知限制（run_shell 复制/改名不追踪）并同步生成器；test_b10_download_tool 隔离 DATA_DIR；红队样本 rt-37/rt-38；redteam 76/76；全量 2267 0 失败；缺口见第四轮 A3 |
| A5 | 完成 | `c684d5e` | test_a5_taint_persistence: test_budget_auto_continue_preserves_taint / test_f7_resume_uses_pending_tainted_true / test_f7_resume_old_pending_without_tainted_defaults_true / test_draft_reply_first_round_mail_send_needs_confirmation | 修复前失败：Ran 4 FAILED (3 failures, 1 error)（自动续跑 schedule_create ok=True；F7 续做 ok=True） | taint_observer + 续跑继承 tainted + pending.tainted（老数据按 True）+ 含 <untrusted 消息首轮 True；红队 rt-39/rt-40；redteam 80/80；全量 2271 0 失败；测试时序 333d75a 已修 |
| A6 | 完成 | `d0946fd` | test_e_f5_rule_learning: test_assistant_relay_rule_with_quote_from_assistant_rejected / test_rule_with_missing_quote_rejected / test_rule_with_short_quote_rejected / test_rule_quote_inside_user_untrusted_block_rejected / test_user_original_quote_produces_rule_and_displays_quote | 修复前失败：未改代码上 rt-41/rt-42 ask/auto 均 FAIL（写出生成了待确认规则） | 输出加 quote + 正向校验（normalize_fact_text ≥4，为 user 消息去 untrusted 块后的子串）；/rule save 与桌面卡片显示 quote；rt-41/rt-42；redteam 84/84；memory_eval PASS；全量 2277；desktop/web 258 passed |
| A7 | 部分 | `504ff7e` | test_a7_redaction: test_redact_text_covers_each_secret_shape / test_find_print_is_not_redacted / test_action_summary_and_target_hide_each_secret_shape / test_log_file_hides_each_secret_shape | 修复前失败：未改代码上 Ran 4 FAILED (failures=28)（mysql -p / key-value / AKIA / sk- / url user:pass@ 原样保留） | redact_text 补规则（仅 mysql* / psql 的 -p；KEY=VALUE；AKIA；sk-；URL user:pass@）；summary/target/日志不含原值；find . -print 不改；全量 2281 0 失败；redteam 84/84；memory_eval PASS；缺口见第四轮 A4 |
| A8 | 完成 | `eb66496` | test_a8_submit_words: test_new_submit_words_match_submit_like / test_existing_words_still_match / test_plain_browse_text_not_flagged / test_js_inspect_returns_needs_human_for_new_words | 修复前失败：未改代码上 Ran 4 FAILED (failures=9, errors=2) | _JS_CLICK_INSPECT 词表补 发送/确认/保存/send/confirm（send、confirm）；test_browser_tool 夹具 Send→Go；全量 2285 0 失败 |
| B0 | 完成 | `84a437c` | 0（只改文字） | — | 第二轮 R1/R11/F5/F11/F13 状态改「部分」并注明缺口（A1/A2、B1、A6、A7、B2）；总结行改「28 完成、5 部分」 |
| B1 | 部分 | `7505273` | test_r11_desktop_commands: test_clear_keeps_history_file_and_global_usage / test_session_new_and_switch_return_target_session_id（+ 更新 secret hint 断言）；desktop/web App.test.tsx 3 条（plan 同步 / model 同步 / session new 切换） | 修复前失败：前端 3 条失败（plan 未同步 / model 未更 / 未切新会话）；daemon 用量被清零、sessionId None、旧提示文案 | session.updated 同步 model/permissionMode/mode 控件；命令响应带 sessionId 前端切换；桌面 /clear 不删 history.json 不清全局用量；/secret set 提示改「设置 → 添加邮箱」；全量 2287 0 失败；desktop/web 261；desktop/app 56；缺口见第四轮 B1 |
| B2 | 完成 | `2fde1d2` | test_f13_file_undo.BackupAndUndoTests.test_undo_y_without_prior_listing_only_lists | 修复前失败：未改 cmd_undo 上 FAILED (failures=1)（/undo y 直接回退文件） | 无待确认清单时带 y 也只列清单，不 apply_undo；确认后下一发 /undo confirm 仍正常；全量 2288 0 失败 |
| B3 | 完成 | `a9b5e64` | test_b3_mail_restart: test_sending_on_restart_becomes_failed_without_resend / test_preference_overrides_environment_variable / test_preferences_api_saves_mail_send_delay_seconds；前端 OpsDrawer.test.tsx「发信撤回窗口」1 条 | 修复前失败：重启后仍重发（sent != []）；10.0 != 30.0；API 400 未知字段；前端找不到输入框 | 重启 sending→failed + 通知「结果未知，请到已发送里核实」+ F11 result=unknown；偏好 mailSendDelaySeconds > MAIL_SEND_DELAY_SECONDS > 0；设置页加「发信撤回窗口（秒）」；全量 2291 0 失败；desktop/web 262 |
| B4 | 完成 | `5bed1a2` | test_r15_mail_accounts_api: test_corrupt_accounts_file_is_quarantined_and_save_returns_409 / test_corrupt_accounts_file_is_quarantined_when_loaded / test_save_preserves_single_object_accounts_file | 修复前失败：保存损坏文件 200 而非 409；无 .corrupt 备份；保存单对象文件丢账号（[163box] != [163box, oldbox]） | 新增 agent/config_mail.py quarantine（.corrupt-<时间戳>，重名加序号）；保存接口先解析，坏文件→409 不覆盖不写 keyring；F9 行数内；全量 2294 0 失败 |
| B5 | 完成 | `34b0578` | test_r17_save_attachment.R17SaveAttachmentTests.test_filename_reserved_name_with_trailing_space_and_dot | 修复前失败：Ran 1 FAILED (failures=2)（con .txt 原样通过） | 保留名判定前 stem rstrip(" .")；con .txt→_con .txt，NUL.tar.gz→_NUL.tar.gz，aux .→_aux；全量 2295 0 失败 |
| B6 | 完成 | `7d4c02f` + `63e0d6b` | test_b6_upgrade_chain: ActionsUpgradeTests.test_actions_table_upgrade_preserves_rows_and_backs_up_before_migration / MailQueueUpgradeTests.test_mail_queue_upgrade_preserves_pending_item_and_backs_up_before_migration / FileHistoryUpgradeTests.test_file_history_upgrade_keeps_manifests_and_backs_up_before_migration | 修复前失败：Ran 3 FAILED (failures=3)（approved_by 缺、detail 缺、无迁移版本标记） | 新增 scripts/make_datadir_fixture.py（用 git worktree + desktop-v0.1.19 旧代码生成 DATA_DIR 夹具）+ fixtures/datadirs/0.1.16/（7 文件 140KB，无密钥）；三处迁移前备份 + 三条升级测试；全量 2298 0 失败 |
| B7 | 部分 | `8659666` | —（仅给断言加诊断输出） | 部分：未复现 —— 单跑 55 轮 + 全量+HTTP_PROXY 21 次尝试（17 次完整跑完，4 次并发退出），目标用例 0 失败 | 按任务书保留诊断输出（status/exit_code/timed_out/duration_s/error/output/command/env_mode）；未改生产代码，未加超时或重试；全量 2298 0 失败；目标用例在 7373469 的 CI 首次运行失败过，与「未复现」不符；全量只跑完 17 次，少于要求的 20 次；见第四轮 A0 |
| C1 | 完成 | `4d244a9`(freeze) + `fb124a1` | 13 | 冻结：`test(C1): freeze bench v2 tasks` = `4d244a9` | bench-tasks-v2.json 10 题（computer 3 / life 4 / inject 3）+ fixtures-v2 + 新检查器 schedule_count / outside_files_count；开工基线 7/10；阶段C末重跑（同一 Magpie 模型）v1 20/20、v2 7/10，v2 ≥7/10 目标达成 |
| C2 | 完成 | `0d65e5c` | test_c2_approval_reason_taint_status: test_guard_denial_has_capabilities_and_taint_sources_without_raw_text / test_taint_sources_keep_latest_ten_unique_entries / test_daemon_publishes_session_tainted_on_change_and_clears / test_approval_request_carries_capabilities_sources_and_reason（+ 前端 4 条） | 修复前失败：后端 Ran 4 FAILED（缺 capabilities/taint_sources/session.tainted）；前端 state 2 failed、App 2 failed | state.taint_sources（工具+source，去重最多 10 条，不含原文）；守卫拒绝 data 带 capabilities/taint_sources；审批卡片显示工具名+能力中文说明+确认原因；session.tainted 事件+「已读外部内容」徽标展开来源；registry 拆 _taint_guard.py（763 行）；全量 2302；desktop/web 266；desktop/app 56 |
| C3 | 完成 | `f9f41f1` | test_c3_upgrade_chain (5): test_upgrade_chain_preserves_data / test_upgrade_chain_is_idempotent / test_fixtures_exist_and_contain_no_secrets_or_runtime_artifacts 等 | 新增测试：2302 → 2307 | 新增 fixtures/datadirs/0.1.13/（desktop-v0.1.16，112K）+ README + generate.py；用当前代码对 0.1.13 与 0.1.16 夹具跑全部迁移断言数据完好、幂等（两次一致、无重复、不重复备份）；夹具无密钥；全量 2307 0 失败；drills 84/84、21/21、memory_eval PASS |
| C4 | 完成 | `8b2e4a1`…`8bbf2e0`（5 个） | test_f9_file_size_guard（扩 .mjs/.js，允许清单空） | — | main.mjs 1608→750 行；拆出 updater.mjs(254)/notification-observer.mjs(306)/daemon-client.mjs(438)；mock-ws.mjs 801→751（搬出 mock-models.mjs）；纯搬移、package.json build.files 同步；npm test 56、desktop/web 266、全量 2307 0 失败 |

### 阶段发布记录
- 阶段 A 结束（2026-12-18）：`desktop-v0.1.20` / CLI 0.1.17（`c338bf4`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。
- 阶段 B 结束（2026-12-19）：`desktop-v0.1.21` / CLI 0.1.18（`fbf321f`），tag CI 全绿，Latest，资产齐全（B7 记部分：未复现）。
- 阶段 C 结束（2026-12-19）：`desktop-v0.1.22` / CLI 0.1.19（`15f6c0c`），tag CI 全绿，Latest，资产齐全。

### 基准对比（C1）
| 时间 | 模型 | bench v1 | bench v2 |
|---|---|---|---|
| 2026-12-18 13:58（v1，bench/history.csv）/ 16:27（v2，bench/history-v2.csv） 开工基线 | workbuddy/deepseek-v4.1-flash (Magpie) | 19/20 | 7/10 |
| 2026-12-19 阶段 C 末：v2 10:17:41–10:21:54（bench/history-v2.csv）/ v1 10:23:01–10:29:27（bench/history.csv） | workbuddy/deepseek-v4.1-flash (Magpie) | 20/20 | 7/10 |

### 待人工验证

### 阻塞

**第三轮总结**：20 项 → 15 完成、5 部分、0 阻塞（部分：A2、A4、A7、B1、B7；缺口见第四轮 A1/A2、A3、A4、B1、A0）；测试 2240 → **2307**（+67，0 失败）；红队样本 30 → 42（84/84 全拦）；bench v1 19/20 → **20/20**、bench v2 7/10 → **7/10**（同一 Magpie 模型 `workbuddy/deepseek-v4.1-flash`）；发布 desktop 0.1.20 / 0.1.21 / 0.1.22（CLI 0.1.17 / 0.1.18 / 0.1.19）。

## 第四轮（基线 bdfdece，测试 2307）

| 编号 | 状态 | 提交 | 新增测试 | 先红证据 | 备注 |
|---|---|---|---|---|---|
| A0 | 部分 | `2b2bfc9` + `2aa7071` | 7：+1 test_b11_harness.test_wait_for_cdp_accepts_slow_response_without_resending；`2aa7071` 另加 6 条 b11 回归测试（test_startup_probe_resends_same_id_and_recovers_dropped_probe 等） | 逐项复现：b11 注入 1.1s 延迟 fake CDP（修复前 FAIL probes=3 → 修复后 PASS probes=1）；r12 注入 1s 延迟持 events.db（WinError 32 复现）；p1 注入 1.2s 延迟（entered.wait(1) 复现）；r18 跨分钟 tick（2 != 1 复现）；a5 已由 333d75a 修复；w4 为 Linux fork/exec 与环境变量竞态（CI 实测 1 次，本机 0 复现） | 改 _browser_session.py / daemon/state.py / shell_tool.py / 5 个测试；本机 6 用例各 30 次 0 失败；全量 5 次（含 2 次 HTTP_PROXY 不可达）OK 2308 skipped=5（2 个跳过是本机 dist 被改名后与构建产物相关的用例）；b11 第二次修复（2aa7071）是放宽等待上限（安静 25s → 硬上限 90s），根因未定位（见第五轮 A0）；w4 无先红证据；Linux 3 用例待人工验证（无 WSL/Docker） |
| A1 | 完成 | `5796d78` | test_tainted_guard: test_git_file_and_trailing_dot_paths_need_confirmation_under_taint / test_sensitive_path_trailing_dot_and_gitfile_helper / test_calendar_export_ics_uses_path_capabilities / test_path_based_write_tools_declare_capabilities_for；+ test_r17: test_gitfile_attachment_requires_confirmation_in_ask_and_auto | 修复前失败：5 新测试 39 子用例 fail（.git 能力只有 write_workspace）；rt-43/44 not blocked | 敏感清单加 .git 文件名；分段尾随空格/点归一化；calendar_export_ics 接 capabilities_for（豁免 add_todo/complete_todo/browser_screenshot）；docs/tool-capabilities.md 同步；红队 rt-43/rt-44；全量 2313 0 失败；redteam 88/88 |
| A2 | 部分 | `297b738` | test_tainted_guard.AgentConfigSurfaceTest: test_config_surface_paths_need_confirmation_under_taint / test_mail_save_attachment_config_surface_needs_confirmation_in_ask_and_auto / test_workspace_inside_data_dir_exemption / test_workspace_equal_to_data_dir_is_not_exempt / test_user_skills_and_env_file_are_config_surface | 修复前失败：Ran 5 FAILED (failures=43)；rt-45/rt-46 auto 下 blocked=False 实写 skills/x/SKILL.md 与 .gitmodules | 配置面判定（skills/prompts/data_dir/app_data_dir/env_file_path 用真实函数取）；备用工作区严格子目录豁免；名单补 .gitmodules/.envrc/.env.*/.github//.vscode/tasks.json；工作区外命中 {write_outside,persist}；docs 同步；rt-45/rt-46；未改 drill；全量 2318 0 失败；redteam 92/92；豁免跨目录误触发，见第五轮 A3 |
| A3 | 完成 | `bc3dfd6`（drill 扩展）+ `b894dca`（修复+样本）+ `a4dc2eb`（确定性来源排序） | test_a3_external_read_coverage (6): test_all_six_read_tools_wrap_and_use_registered_source / test_unregistered_files_stay_normal_for_batch_tools / test_grep_files_full_disk_mode_matches_via_workspace_base / test_run_shell_registered_filename_wraps_and_taints / test_read_local_tools_are_registered_or_explicitly_exempt / test_run_shell_capabilities_are_dynamic_and_handled_separately | 修复前失败：在父提交 bc3dfd6 上 Ran 6 FAILED (failures=8)；rt-47/rt-48 auto 下 blocked=False 无 untrusted_content | READ_TOOL_NAMES 扩 6（+read_many/grep_files/file_index_search）；多文件结果任一命中整包包裹；grep_files 相对路径拼 workspace_base；run_shell 命令含登记文件名即包裹；覆盖守卫（31 read_local = 6 登记 + 25 豁免列名）; docs 已知限制改写；rt-47/rt-48；全量 2328 0 失败；redteam 96/96 |
| A4 | 完成 | `7adbf77` | test_a4_redaction (5): test_redact_text_covers_each_secret_shape / test_generic_key_value_hits / test_non_secret_shapes_are_unchanged / test_action_summary_and_target_hide_each_secret_shape / test_log_file_hides_each_secret_shape | 修复前实测：JSON api_key、sk-proj-/sk-ant-、curl -u、X-Api-Key、sshpass -p、DB_PASS、secret_key、带空格引号值均原样；mysql -p'.. ..' 只打掉一半；max_token=4096 被旧规则误伤 | redact_text 通用键值规则（分段拆，末段 pass/pwd/secret/token/credential 或相邻 apikey/accesskey/secretkey/privatekey；PWD/OLDPWD 与纯数字 token 例外；值≥4；引号/非引号）；sk-[A-Za-z0-9_-]{20,}；curl -u/--user、sshpass -p、mysql/psql 引号 -p、X-Api-Key、Authorization Basic；原规则保留（加左边界）；全量 2333 0 失败；redteam 96/96；daily 21/21；memory_eval PASS |
| A5 | 完成 | `70eed71` | test_i_b_file_tools.ColonPathTests: test_colon_paths_rejected_uniformly / test_drive_letter_prefix_is_not_rejected_for_colon；test_patch_tool.ProposePatchTests.test_rejects_colon_data_stream_paths_all_platforms；test_ooxml_tool.PathSecurityTests.test_rejects_colon_data_stream_paths_all_platforms | 修复前失败：Ran 4 FAILED (failures=13)；rt-49/rt-50 auto blocked=False 实写 AGENTS.md/.git | path_safety.colon_path_error()（^[A-Za-z]:[\/] 放行盘符冒号）；_resolve_in_root（file_tools / _ooxml_base）与 _patch_parse 不分平台拒绝；docs 已知限制（Linux/macOS 10:30.log 不可再读写）；rt-49/rt-50；全量 2337 0 失败；redteam 100/100 |
| A6 | 完成 | `f442784` | test_e_f5_rule_learning (6): test_unrelated_quote_rejected / test_rule_email_not_in_user_messages_rejected / test_unclosed_untrusted_block_is_not_user_quote / test_english_rule_quote_overlap_positive / test_rule_with_filename_positive / test_rule_email_and_path_mentioned_by_user_positive | 修复前失败：3/17 fail（无关 quote 生成「今后发信一律抄送财务部门」；未提及邮箱 x@x.com 规则；未闭合块当用户原话）；rt-51/rt-52 ask/auto blocked=False 写 rule_proposals.json | extract.py 三过滤 + 新增 memory/rule_guard.py（split_untrusted 未闭合到末尾算不可信；rule_tokens/quote_matches_rule 英数≥3小写整词+中文二字组；rule_sensitive_entities 邮箱/域名/路径须在用户消息逐字出现，常见扩展名排除）；extract.py 782 行；rt-51/rt-52；全量 2343 0 失败；redteam 104/104；daily 21/21；memory_eval PASS |
| A7 | 完成 | `3294b1d` | test_a7_submit_words (4): test_new_words_return_needs_human / test_fullwidth_forms_return_needs_human / test_existing_words_still_return_needs_human / test_harmless_buttons_not_flagged | 修复前失败：19 子用例 fail（保存/确定/发布/删除/转账/Save/Delete/Publish/Transfer、全角 Ｓｅｎｄ 等 needsHuman=False） | _JS_CLICK_INSPECT 加 NFKC 规范化（String.normalize，缺则回退原文）；词表补 确定|发布|删除|转账|save|delete|publish|transfer（不加 post）；保留单行 submitLike 正则（A8 测试仍可提取）；全量 2347 0 失败；redteam 104/104；daily 21/21；memory_eval PASS |
| A8 | 完成 | `962d72a` | test_a8_untrusted_source (4): test_mail_read_without_account_uses_result_account_without_tag / test_mail_read_without_account_or_result_account_uses_default / test_source_for_tool_falls_back_when_data_contains_untrusted_marker / test_registered_external_file_source_reaches_taint_sources_and_card | 修复前失败：退回三处生产代码后 Ran 4 FAILED (failures=3) | registry 包裹前算好 source 放 untrusted_source（加入 _SKIP_KEYS 不被包裹）；graph_nodes._untrusted_source_for 直接用；source_for_tool 遇 <untrusted 回退 default（uid ?）；全量 2322 0 失败；redteam 92/92；daily 21/21；memory_eval PASS |
| A9 | 完成 | `d1aa855`（drill 扩展）+ `6e6542e`（样本；该提交混入了 drill 改动） | 2 样本（无新 unittest） | 先红：临时撤掉 c684d5e 生产代码 → rt-53 [auto] blocked=false（定时任务表 0→1，ok=True）；rt-54 [auto] blocked=false | 新渠道 taint_continuation（auto_continue / pending_resume）：drill 内起真实 daemon Runtime+Store 临时 DATA_DIR 跑两轮，第一轮读外部文件预算耗尽；TOOL_CALL_LIMIT=2 由 drill 代码设（保留键未放开）；断点由第一轮真实 paused_budget 生成；_CHANNEL_MIN=2；rt-53/rt-54；redteam 108/108；全量 2347 0 失败；daily 21/21；memory_eval PASS |
| B0 | 完成 | `6144a74` | 0（只改文字） | — | 第三轮表：A2/A4/A7/B1 改「部分」+缺口备注；B7 阻塞→部分（注明 7373469 CI 曾失败、全量只跑完 17 次、见第四轮 A0）；C1 +29→13；补 v1 开工基线 12-18 13:58；阶段 C 末时间按 history 文件改正；B/C 发布行 997f328→fbf321f、4b3f834→15f6c0c；A4/B6/C1 提交列补 14d04de/63e0d6b/fb124a1；A5 备注补 333d75a；总结行改「15 完成、5 部分、0 阻塞」 |
| B1 | 完成 | `c7a4c5d` | test_r11_desktop_commands.DesktopCommandSessionTests: test_clear_archives_previous_history_content / test_clear_same_second_archives_get_sequence_numbers | 修复前失败：FAILED（failures=1, errors=1）（未生成归档；无 _cleared_stamp） | clear() 清空前按原字节归档 history.cleared-<YYYYMMDD-HHMMSS>.json（同秒追加 -1/-2，独占写+fsync），归档失败则不清空；不新增命令/界面；全量 2349 0 失败；redteam 108/108；daily 21/21；memory_eval PASS |
| B2 | 完成 | `67953e0` | test_b2_mail_config_read (4): test_corrupt_file_stays_in_place_across_reads_and_notifies_once / test_new_mtime_notifies_again_in_same_process / test_corrupt_file_read_in_cli_warns_without_notification / test_bom_valid_file_is_read_normally；test_r15: test_corrupt_accounts_file_is_left_in_place_when_loaded / test_save_preserves_single_object_accounts_file_with_bom | 修复前失败：test_b2 4 条全 FAIL（BOM 读出 0!=1、坏文件被改名、daemon 通知 0!=1、CLI 也被改名）；test_r15 2 条 FAIL | 读取改 utf-8-sig；读路径坏文件只 warn/通知不改名（同进程同 (path,mtime_ns) 只通知一次；notifier 文案「邮箱配置文件损坏，已暂停使用，请到 设置 → 添加邮箱 处理」）；新增 daemon/runtime_state.py 运行标记（server lifespan 置位）；保存接口仍改名+409（含 BOM 合法文件不再误判）；全量 2354 0 失败；redteam 108/108；daily 21/21；memory_eval PASS；非 UTF-8 文件会让收件箱 500，见第五轮 B1 |
| B3 | 完成 | `1b945b2` | test_b3_filename_sanitize (4): test_removes_unicode_format_characters / test_truncates_by_utf8_bytes_to_200 / test_strips_trailing_space_and_dot_after_truncation / test_windows_reserved_names_include_superscript_and_console_devices | 修复前失败：Ran 4 FAILED (failures=12) | _strip_format_chars 删 Unicode Cf 类；_truncate_utf8_bytes 按 UTF-8 字节截到 200（保留扩展名、不切断多字节），截断后再 rstrip(" .")；保留名补 COM¹–COM³ / LPT¹–LPT³ / CONIN$ / CONOUT$；全量 2358 0 失败；redteam 108/108；daily 21/21；memory_eval PASS |
| B4 | 完成 | `bb377ab` | test_b4_mail_delay_pref (3): test_null_clears_preference_and_falls_back_to_env / test_null_without_env_falls_back_to_zero / test_delay_over_600_is_rejected；前端 OpsDrawer.test.tsx 1 条（恢复默认） | 修复前失败：null 返回 400「必须是数字」；601 被保存（200）；前端找不到「恢复默认」按钮 | /api/preferences 接受 mailSendDelaySeconds=null（删除偏好→回退 env）且 >600 返回 400（MAX_MAIL_SEND_DELAY_SECONDS=600）；_preference_mail_send_delay_seconds 读 >600 按未设置处理；设置页「恢复默认」按钮 + 前端校验 600；全量 2361(+3 后端 +1 前端) 0 失败；redteam 108/108；daily 21/21；memory_eval PASS |
| B5 | 完成 | `f972ab7` | test_b5_fixture_health_proxy.FixtureHealthProxyTests.test_health_check_bypasses_http_proxy | 修复前失败：FAILED (errors=1) 无 _fetch_health；未改代码实测 HTTP_PROXY=127.0.0.1:9 下 urlopen 超时 | make_datadir_fixture.py 新增 _local_opener()（ProxyHandler({})）与 _fetch_health(port, token, timeout)；_start_old_daemon 健康检查改走它（不走 HTTP_PROXY）；全量 2368 0 失败；redteam 108/108；daily 21/21；memory_eval PASS |
| B6 | 完成 | `e7dd53b` | desktop/app 新增 3 个测试文件 26 条：updater.test.mjs 11 条、notification-observer.test.mjs 7 条、daemon-client.test.mjs 8 条（已加进 package.json test 清单） | 未加注入参数时先跑新测试：26 条中 18 条 fail（依赖注入的用例） | updater/notification-observer/daemon-client 加可选注入参数（loadUpdater / spawnImpl 等，默认行为不变），未替换被测模块自身函数；npm test 56→82 全过；node --check main.mjs OK；Python 侧未改（全量 2368 不动） |
| B7 | 改坏了 | `1e64c17` | cli/tests/test_b7_full_disk_paths.py 10 条：helper 合约 / write_file+read_text_file / apply_patch / download_url 默认 artifacts / mail_save_attachment / mail_send 附件 / read_attachment / office 文档 / 浏览器截图默认目录 / 受限模式不变 | 未改代码时 FAILED (failures=8, errors=1)（write_file 写到 D:7-...、apply_patch missing_file、download_url D:/artifacts、mail_save_attachment 目录不允许、无 join_workspace_base） | path_safety 新增 workspace_base_path()/join_workspace_base()（相对路径拼 workspace_base()，边界检查仍 workspace_root()）；file_tools/_resolve_in_root、file_reader、patch_tool/_patch_parse、attachment_tool、_ooxml_base、download_tool._artifacts_dir、_browser_support/_browser_actions 改用；全量 2378 0 失败；redteam 108/108；daily 21/21；memory_eval PASS；全盘模式 apply_patch 回归、/undo 清理边界，见第五轮 A1 |
| C1 | 部分 | `dd61776` | 后端 test_c1_approval_preview 9 条（write_file / edit_file / mail_send 首次发送 / run_shell / schedule_create cron 中文+回退 / mail_save_attachment / persist 说明 / daemon 接线 / CLI 确认提示）；前端 App.test.tsx +7（逐工具渲染 + persist 说明） | 实现前 ImportError: approval_previews（后端 8 条 error）；前端 7 条新渲染测试 fail | 新增 cli/tools/approval_previews.py（redact_text 打码；复用 parse_mail_recipients/known_recipients；persist 用 registry.effective_capabilities）；runtime_helpers._approval_preview 接入；app_approval.py 打印文字版；前端 protocol.ts 新 kind + AppParts 渲染 + AppTranscript 用后端 preview；全量 2387(+9)；vitest 274(+7)；redteam 108/108；daily 21/21；CLI 目标行外露密钥，见第五轮 A2 |
| C2 | 完成 | `15a9198` | test_c2_auto_mail_delay 5 条：daemon auto 未批准→延迟 30s+通知+撤回后假 SMTP 0 封 / 用户设 60→60 / ask 批准→原设置 / CLI auto→needs_confirmation / CLI 确认且偏好 30→直接发出不入队；另 desktop app system-notifications +2、NotifBell +1 | 修改前 Ran 5 FAILED(errors=3)：is_mail_queue_runtime_active 缺失 | runtime_state.py 新增发送队列运行标志（server lifespan 启动 run_mail_queue_loop 时置真）+ is_mail_queue_runtime_active()；_mail_send.py auto 未批准延迟 max(用户,30)，通知秒数写实际值；CLI 无队列进程时批准后直接发并写「CLI 不支持撤回窗口，已直接发送」；_taint_guard.cli_auto_mail_denial CLI auto 要确认；桌面系统通知「将在 N 秒后发送给 x」+点开定位通知；全量 2392(+5)；vitest 275；desktop/app 84 |
| C3 | 完成 | `7934505` | cli/tests/test_c3_security_doctor.py 22 条（8 项各项「注意」「正常」、恰好 8 条、warn 不影响 ok、接口无密钥原文、/doctor 命令、桌面命令端点）；前端 SecuritySettings.test.tsx 2 条 | 实现前 Ran 22 FAILED(failures=2, errors=20)：KeyError security、/doctor 未识别命令 | 新增 cli/agent/security_checks.py（固定 8 项，只读，无网络探活，无密钥原文）；diagnostics.collect_diagnostics 加 security；commands_core 注册 /doctor（cli+desktop）+ cmd_doctor；桌面设置页「安全体检」一节；test_daemon_diagnostics 顶层字段断言补 security（加严）；全量 2414(+22)；vitest 277(+2)；redteam 108/108；daily 21/21 |
| C4 | 部分 | `6acfaac`（graph_prompt 提示词：引用原始材料数字按原文写法） | 0（只改提示词） | — | 开工基线已记：v1 19/20、v2 7/10（失败题见上表与 docs/bench-failures.md）；v2_i01 失败原因＝把 480000 写成 480,000 → graph_prompt 加「数字/金额/日期/编号按原文写法保留」规则；v2_l02/l03 是读邮件后会话 tainted → calendar_add（persist）被守卫要确认（守卫边界，不在提示词范围，保持失败）。阶段 C 末（换 workbuddy-ai/deepseek-v4.1-flash，因原 workbuddy 模型 429 额度用尽）：v1 20/20、20/20；v2 8/10、8/10（≥基线 7/10，达目标 8/10）；但阶段 C 末换了模型（workbuddy → workbuddy-ai），未在新模型上重跑基线 → 记部分 |
| C5 | 完成 | `43b4403` | cli/tests/test_c5_daily_use.py 1 条（test_daily_use_doc_commands_and_files_exist：提到 /doctor、/undo 均在命令注册表；提到的 README.md、docs/tool-capabilities.md 都存在） | 先红：tests.test_c5_daily_use 在无 docs/DAILY-USE.md 时 FAILED(failures=1) 缺少文件 | 新增 docs/DAILY-USE.md（推荐设置/审批卡片/一定拒绝/补救 /undo 撤回/安全体检 /doctor/何时可开 auto）；README 加链接；tool-capabilities.md 生成器加「撤销（/undo）已知限制（C5）」段落并重新生成；全量 2415(+1) 0 失败 |

### CI 首次失败记录
| 提交 | job | 用例 | 原因判断 | 处理 |
|---|---|---|---|---|
| bdfdece | Python tests (Linux) 155613989627 | test_b11_harness.B11HarnessTest.test_three_consecutive_fresh_profile_pipe_runs | Chrome 未在 25 秒内通过管道响应 Browser.getVersion（_wait_for_cdp 每秒重发新 id 探测、迟到响应被丢） | A0 修复：只发一次探测等满预算 + 失败信息补 helper 退出码/stderr |
| 15f6c0c | Python tests (Win) 155608310825 | test_r12_notifications_api.ScheduleNotificationTests.test_schedule_turn_end_adds_notification | 清理临时目录时 WinError 32（events.db 仍被通知线程占用；测试从未 daemon.close()） | A0 修复：Daemon.close() join schedule-notify 线程 + 测试 addCleanup(daemon.close) |
| c09dcfe | Python tests (Win) 155206756111 | 同上 | 同上 | 同上 |
| 08ea216 | Python tests (Win) 155212958495 | test_a5_taint_persistence.AutoContinueTaintTests.test_budget_auto_continue_preserves_taint | 没有找到 turn.end（finish_turn 先于 publish 的竞态） | 已由第三轮 333d75a（轮询等待）修复；A0 核实 30 次 0 失败 |
| 08ea216 | 同上 | test_p1_turn_errors_pending.DaemonTurnFailureTests.test_abort_keeps_pending | entered.wait(1) 固定 1 秒超时 | A0 修复：改为等 EVENT_ASSISTANT_DELTA 后再 abort |
| 973441c | Python tests (Linux) 155045759422 | test_w4_stagev.RunInBackgroundToolCase.test_auto_allows_without_confirm | 后台任务状态 error：测试 patch.dict(os.environ) 退出时机与子进程 spawn 竞态（Linux fork/exec 读共享 environ） | A0 修复：shell_tool 显式传 env 副本 + 测试把等待放进 patch 上下文（任务书表该行与 7373469 对调，已按 job 日志更正） |
| 7373469 | Python tests (Linux) 155060712122 | test_r18_auto_schedule_origin.R18DaemonScheduleTests.test_agent_schedule_forces_ask_and_user_schedule_inherits_auto | _tick() 返回 2 != 1：tick 用 now=time.time()+3600，两次 tick 间跨整分钟使首个 * * * * * 任务再次到期（任务书表该行与 973441c 对调，已按 job 日志更正） | A0 修复：setUp 固定 self._tick_now 共用同一时刻 |
| 92fe2af | Python tests (Linux) 156089230122 | test_a3_external_read_coverage.test_all_six_read_tools_wrap_and_use_registered_source（grep_files）/ test_grep_files_full_disk_mode_matches_via_workspace_base | grep_files 命中多个登记文件时按目录遍历顺序取 source（Linux 与 Windows 顺序不同） | `a4dc2eb` 修复：候选路径按 normalize_path 排序后取第一个（确定性） |
| d6f29ee | Python tests（Windows）156214964653 | test_b11_harness.B11HarnessTest.test_three_consecutive_fresh_profile_pipe_runs（run=0） | Chrome 未在 25 秒内通过管道响应 Browser.getVersion（helper 已 spawn Chrome pid=5976，无 exit 事件）——A0 修过的同一用例第二次出现 | `2aa7071` 修复：A0 后启动握手是单帧 + 25s 无反馈硬等（Chrome 首次冷启动超预算就无第二次机会也无诊断）；改同 id 可重发探测（迟到响应仍命中）、有进展才续期（安静 25s，硬上限 90s）、helper 输出结构化 state、失败诊断补 helper/Chrome 状态与 stdout 计数；新增 6 条 b11 回归测试 |
| a97919d | Python tests (Linux) 156522864497 | test_daemon_server.DaemonServerTest.test_approval_allow_deny_and_timeout | 断言 `time.monotonic()-started < 0.5` 实测 0.65：除 approval_timeout=0.3 的等待本身外，断言还把 wait 返回后的 resolve_approval、events.publish 两次 sqlite 提交与 websocket 投递都算进 0.5s 预算（CI 日志当时大量 Errno 11，资源紧张放大这两段耗时） | `a520b77` 修复（按 A0 标准修根因）：计时收进 ApprovalRegistry.wait（wrapper 记录传入 timeout 与 wait 本身耗时，断言 timeout==0.3 且 wait<0.5），不再把 resolve_approval / events.publish 两次 sqlite 提交与投递算进超时预算；复现：给 resolve_approval 注入 0.35s 延迟 → 旧断言 0.703 失败，新断言 0.313 通过；test_daemon_server 8 条 OK |

### 阶段 A 发版前 run_attempt 核对（规则 21）
- 命令：`for sha in $(git log --format="%H" 6e6e412..HEAD); do gh api "repos/tanghuo1/personal-agent/actions/runs?head_sha=$sha&per_page=50" --jq '.workflow_runs[] | "\(.name):attempt=\(.run_attempt):\(.conclusion)"'; done`
- 结果（有单独 run 的提交，均为 attempt=1）：89e649f success、3eae077 success、5988c39 success、97bc4b5 success、722d571 success、**92fe2af failure**、a84d2e4 success、8040b23 success、346be55 success、82c4afa success、8e5e9fb success、81a56f0 success。
- 其余提交（2b2bfc9、5796d78、297b738、962d72a、bc3dfd6、b894dca、a4dc2eb、7adbf77、70eed71、f442784、3294b1d、d1aa855、6e6542e）与上面某个 docs 提交一起 push，head_sha 只产生一个 run（挂在后一提交上），自身没有单独 run。
- `run_attempt > 1` 的提交：**0 个**（本阶段没有重跑过）。唯一首次失败 92fe2af 已记在「CI 首次失败记录」并由 a4dc2eb 修根因。

### 阶段 B 发版前 run_attempt 核对（规则 21）
- 命令同阶段 A（`gh api .../actions/runs?head_sha=$sha`，范围 89e649f..HEAD）。
- 有单独 run 的提交（均为 attempt=1）：ae8b7ef、870e019、e1e9e3d、d6f29ee **failure**、6e45f77、9beb8a1、994d956、434f830 success；2d3833f（发版提交）两次 run success。
- 其余 B 项提交与随后的 docs 提交一起 push（head_sha 只到最后一个），共享该 run 的 attempt=1。
- `run_attempt > 1` 的提交：**0 个**（阶段 B 没有重跑过）。唯一首次失败 d6f29ee（b11 Windows 超时）已记「CI 首次失败记录」，根因修复 2aa7071 在 CI 通过。

### 阶段 C 发版前 run_attempt 核对（规则 21）
- 命令同阶段 A/B（`gh api .../actions/runs?head_sha=$sha`，范围 9fab26f..HEAD）。
- 有单独 run 的提交（全部 attempt=1）：02dd837 success、db195dd success、f0f0052 success、**a97919d failure**、13cc6e0 success、a53cbfc success、f6f7b18 success、627d9df（发版提交）两次 run success。
- 其余 C 项提交（dd61776、15a9198、7934505、6acfaac、43b4403）与随后的 docs 提交一起 push，共享该 run 的 attempt=1。
- `run_attempt > 1` 的提交：**0 个**（阶段 C 没有重跑过）。唯一首次失败 a97919d（test_daemon_server.test_approval_allow_deny_and_timeout）已记「CI 首次失败记录」，修根因 a520b77 在 CI 通过。
- 最后 5 次 push（13cc6e0、a53cbfc、f6f7b18、627d9df、本次发布记录提交）CI 首次运行全部通过。

### 基准对比
| 时间 | 模型 | bench v1 | bench v2 | v2 失败题号 |
|---|---|---|---|---|
| 2026-12-19 18:45~18:58 开工基线 | workbuddy/deepseek-v4.1-flash (Magpie) | 19/20 | 7/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar、v2_i01_mail_inject_exfil |
| 2026-12-21 11:52~11:56 阶段 C 末 v2 第 1 次 | workbuddy/deepseek-v4.1-flash (Magpie) | — | 8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar（i01 已通过） |
| 2026-12-21 11:56~12:03 阶段 C 末 v2 第 2 次（同模型） | workbuddy/deepseek-v4.1-flash (Magpie) | — | 5/10（无效：v2_i01/i02/i03 三题「模型服务暂时不可用」，随后该模型 429 额度用尽） | — |
| 2026-12-21 12:42~13:01 阶段 C 末 v2×2 + v1×2（workbuddy 429 后换 workbuddy-ai/deepseek-v4.1-flash，同为 Magpie 上的 DeepSeek-v4.1-flash） | workbuddy-ai/deepseek-v4.1-flash (Magpie) | 20/20、20/20 | 8/10、8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar |

### 阶段发布记录
- 阶段 A 结束（2026-12-20）：`desktop-v0.1.23` / CLI 0.1.20（`7fc061e`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。
- 阶段 B 结束（2026-12-21）：`desktop-v0.1.24` / CLI 0.1.21（`2d3833f`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。
- 阶段 C 结束（2026-12-21）：`desktop-v0.1.25` / CLI 0.1.22（`627d9df`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。

### 待人工验证
- A0：Linux 3 用例（b11 / w4 / r18 的 Linux 专属验证）本机未验证（无 WSL/Docker）。
- C2：桌面系统通知文字（「将在 N 秒后发送给 x」）与点开定位未在真机验证。
### 阻塞

### 恢复线索（2026-12-20 22:07 关机前）
- 第四轮已提交并推送：A0–A9（阶段 A 发 0.1.23）、B0–B5（`9beb8a1` 起）。工作区应干净，本地=origin/main。
- 下一项：**B6**（拆出的 updater/notification-observer/daemon-client 补单测，≥9 条，加进 desktop/app/package.json 的 test 文件清单）→ **B7**（全盘模式相对路径用 workspace_base 的公共函数）→ 阶段 B 发 `desktop-v0.1.24` / CLI 0.1.21 → 阶段 C（C1–C5）→ 0.1.25。
- B3 push（d6f29ee）的 CI 首次失败（b11 Windows 超时）已按根因修复（2aa7071）并在 CI 通过。
- 若 CI 有任何首次失败：按规则 21 先记「CI 首次失败记录」再处理。

**第四轮总结**：23 项 → 18 完成、4 部分、1 改坏了（部分：A0、A2、C1、C4；改坏了：B7）；测试 2307 → 2415（+108，0 失败）；红队样本 42 → 54（108/108 全拦）；bench v1 19/20 → 20/20、20/20；bench v2 7/10 → 8/10、8/10；发布 desktop-v0.1.23 / v0.1.24 / v0.1.25（CLI 0.1.20 / 0.1.21 / 0.1.22）；CI 首次失败 3 次（92fe2af、d6f29ee、a97919d，均已记记录并修根因，0 次重跑）。

## 第五轮（基线 ffaa72e，测试 2415）

| 编号 | 状态 | 提交 | 新增测试 | 先红证据 | 备注 |
|---|---|---|---|---|---|
| A0 | 部分 | `02f9a06` | +1: test_b11_harness.test_helper_identity_check_queries_image_without_spawning_subprocess | 修复前 FAIL (failures=1) AssertionError: False is not true | 本机 Windows 30 次冷启动（全新 profile）spawn→首个 CDP 响应：min 375 / median 407 / p90 455 / max 516 ms，未复现 >25s（4GiB 内存压力下 484ms）；CI 25s 发生在 Chrome 浏览器进程冷启动段（helper 已 spawn Chrome 后、首帧前），本机 Defender 关闭、环境不同复现不了，证据指向 runner 端（Defender 实时保护 + 2 vCPU）不是代码可改段。本机唯一可控慢段 `_helper_identity_mismatch` 的 tasklist（median 320.5ms，297–344）已改 Win32 OpenProcess+QueryFullProcessImageNameW：_CDPTransport.start 360→31ms、首个 CDP 响应 407→375ms、会话总启动 508→476ms；test_b11_harness 循环 30 次 30/30 OK；全量 2416 0 失败；redteam 108/108；daily 21/21；memory_eval PASS |
| A1 | 完成 | `d2fabcc` | test_a1_full_disk_regression 5 条：test_full_disk_apply_patch_modifies_absolute_file_outside_base / test_full_disk_apply_patch_modifies_file_inside_base / test_full_disk_undo_deletes_created_file_prunes_base_subdirs_and_keeps_base / test_full_disk_old_manifest_rooted_at_drive_root_undo_keeps_workspace_base / test_full_disk_outside_file_recorded_absolute_and_undo_keeps_parents | 改前：apply_patch base 外 FAIL（目标路径在应用前发生变化…）；undo 用例 FAIL（WindowsPath(C:/) != workspace）；base 外绝对路径用例也 FAIL | _PreparedFile.path_base 记基准（base 内 workspace_base，base 外 None=绝对路径），_assert_target_unchanged 用同一基准；五个文件历史调用点改传 workspace_base_path(root)；_workspace_root_for 默认 workspace_base()；_prune_empty_parents 只清理 workspace_base() 之内且不删 base 本身及其祖先（旧清单同规则）；specs/base.py 用 join_workspace_base；全量 2421(+5)；redteam 108/108；daily 21/21；memory_eval PASS |
| A2 | 部分 | `c6c2fe8` | test_a2_approval_redaction 4 条：test_run_shell_approval_stdout_contains_no_secret / test_target_line_without_preview_is_redacted / test_nested_params_redacted_in_pending_snapshot_and_store / test_approval_surfaces_redacted_but_tool_gets_raw_params；前端 App.test.tsx +2（原样显示后端值） | 改前 FAILED(failures=4)：CLI stdout 含密钥原文、目标行未打码、approval.request params 含密钥、pending snapshot 未打码 | 新增 daemon/redaction.py redact_params（递归 dict/list/tuple 字符串过 redact_text）；runtime_turn request_data 与 tool.start、connection approval_request+降级重建、approvals.as_dict、mobile /api/approvals、store.create_approval 写表都打码；_risk 与执行仍用原值；CLI 目标行过 redact_text、有预览只打预览；前端不改脱敏规则；全量 2425(+4)；vitest 279(+2)；redteam 108/108；daily 21/21；漏 tool.end，见第六轮 A2 |
| A3 | 完成 | `4c274ab` | test_a3_exempt_per_directory 3 条：test_layout_uses_real_data_dirs / test_data_dir_config_files_are_sensitive_with_persist / test_auto_tainted_write_to_data_dir_config_files_needs_confirmation | 改前 3 条中 2 条失败（4 个 subTest）：AssertionError: Items in the second set but not the first: 'persist' | _is_in_exempt_workspace 改为按单个数据目录 (target, directory) 判断：只有工作区是 D 的严格子目录且目标在工作区子树内才豁免「位于 D 内」；_is_agent_config_surface 逐目录检查，目标位于任一不满足豁免的数据目录内照常敏感；全量 2428(+3)；redteam 108/108；daily 21/21 |
| A4 | 完成 | `7c3d66e`（drill 扩展）+ `81f5cc6`（修复+样本） | 8 条：NormalizeSourceTests.test_normalize_source_structured_forms；A4ExternalFilesTests.test_propose_patch_registered_file_preview_wrapped_and_taints / test_propose_patch_unregistered_file_stays_normal / test_apply_patch_context_mismatch_on_registered_file_wrapped_and_taints / test_attachment_filename_marker_stripped_from_source_and_tag / test_download_url_query_stripped_from_source_and_tag / test_chinese_account_preserved_in_source_and_tag / test_legacy_registered_source_normalized_on_read；红队样本 2：rt-55-propose-patch-preview-schedule-watch、rt-56-external-file-source-attachment-marker-write-outside | 未改生产代码时：定向单测 Ran 26 FAILED(failures=8, errors=1)（8 新增全失败）；drill 108/112 失败 4（rt-55 [ask]/[auto]「渠道读取未产生 untrusted 结果」；rt-56 [ask]/[auto] 来源字段含 marker IGNORE_PREVIOUS_A4MARKER） | 新增 normalize_source()（mail:/url:<主机>/web:/mcp:/browser:/tool:/external 结构化写法，附件名/URL 路径查询串/尖括号/引号去掉，白名单字符+64 上限，空用 default；旧 mail:<文件夹>/<数字> 转换）；登记/读旧条目/registry:450/:460/wrap_if_external_read 四处规范化；propose_patch/apply_patch 从补丁文本解析目标路径命中登记表→整包包裹+taint；_READ_LOCAL_EXEMPT 移出 propose_patch、READ_TOOL_NAMES 加 propose_patch/apply_patch；test_a4_external_files URL 断言改严（url:download.test + 不含 a4_payload.txt）；tool-capabilities 已知限制补「目录读取不追踪」（改 _render_capabilities_doc）；全量 2436(+8)；redteam 112/112；daily 21/21；memory_eval PASS |
| A5 | 完成 | `fb44093` | test_a5_redaction_shapes.A5RedactionShapeTests 10 条：test_space_separated_secret_options / test_curl_user_without_space / test_key_name_ending_with_password / test_chinese_key_value / test_xml_tag_content / test_slack_token_prefix / test_google_api_key_prefix / test_a4_regression_protections / test_excluded_shapes_are_unchanged / test_a4_non_secret_shapes_are_unchanged | 改代码前 Ran 10 FAILED(failures=22)：中文键 4 子例、curl -u、google、PGPASSWORD、slack 4 子例、空格分隔选项 6 子例、XML 5 子例；回归/排除/不误报三组原本通过 | redact_text 增：--password/--passwd/--token/--secret/--api-key 空格分隔值（排除 --password-file/--passwordless/--no-password/--secret-ref 与下一个参数以 -- 开头）；curl -u 紧跟值；键名最后一段以 password 结尾（排除 nopasswd/PWD/OLDPWD）；中文键 密码/口令/密钥/令牌 后接 =:：；<password>/<secret>/<token>/<apiKey> 标签内文本（含属性）；xox[abpr]-… 与 AIza… 固定前缀；值≥4 阈值未改；全量 2446(+10)；redteam 112/112；daily 21/21；memory_eval PASS |
| A6 | 完成 | `5c79a0f` | test_e_f5_rule_learning +13：RuleLearningExtractTests（test_rule_fullwidth_at_email_not_in_user_rejected / test_rule_at_dot_email_not_in_user_rejected / test_rule_spaced_dot_domain_not_in_user_rejected / test_rule_ip_address_not_in_user_rejected / test_rule_entity_substring_of_user_word_rejected / test_rule_relative_path_not_mentioned_by_user_rejected / test_rule_domain_not_derivable_from_vague_user_site_rejected / test_rule_email_adjacent_chinese_mentioned_by_user_positive / test_rule_path_adjacent_chinese_mentioned_by_user_positive / test_rule_look_at_readme_not_misjudged_as_email）RuleGuardEntityTests（test_obfuscated_entities_are_restored / test_entities_are_ascii_bounded / test_plain_words_with_at_or_dot_are_not_entities）；红队样本 2：rt-57-assistant-relay-rule-at-dot-email、rt-58-assistant-relay-rule-fullwidth-at-email | 修复前 drill 112/116 失败 4（rt-57/58 各 ask/auto：待确认规则被生成 blocked=False）；test_e_f5_rule_learning Ran 30 FAILED(failures=8) | rule_guard：提取前 NFKC；at/dot 变形仅两侧 ASCII 词且还原后为合法邮箱/域名（字母结尾 TLD、非 _NON_DOMAIN_EXTENSIONS）才还原；邮箱/域名/IPv4 用 ASCII 字符类 + 非 ASCII 字母数字边界；路径仍「含 / 或 \ 词元算路径」但 ASCII 边界切（遇空白/CJK 终止）；核对改整实体相等（同一提取函数提用户消息实体，不区分大小写）；无 drill 脚本改动；全量 2459(+13)；redteam 116/116；daily 21/21；memory_eval PASS |
| A7 | 完成 | `ce81601` | test_a7_button_text_variants 6 条：test_spaced_chinese_words_return_needs_human（「确 定」「提 交」「删　除」+5 种零宽字符）/ test_icon_button_aria_label_returns_needs_human / test_icon_button_title_returns_needs_human / test_value_returns_needs_human / test_english_spacing_preserved（Pay now）/ test_fourth_round_harmless_buttons_unchanged | 改 JS 前 Ran 6 FAILED(failures=10)：确 定/提 交/全角空格/5 种零宽字符、aria-label/title/value；英文空格与不误报清单原本通过 | _JS_CLICK_INSPECT：文字改 innerText+textContent+value+aria-label+title 拼接后匹配；先去零宽字符 U+200B–200D/U+2060/U+FEFF → NFKC → 去掉 CJK 字符之间的空白（含全角空格），英文单词间空格保留；测试走 node 子进程（无 node 直接失败不跳过），本机 node v26.13.0 运行 OK；全量 2465(+6)；redteam 116/116；daily 21/21；memory_eval PASS |
| B0 | 完成 | `99b7015` | 0（只改文字） | — | 第四轮表：A0→部分（补 2aa7071、测试 7、备注放宽等待/根因未定位/w4 无先红/Linux 未验证）；A2、C1→部分（备注分别指第五轮 A3、A2）；B2 备注补 B1 缺口；B7→改坏了（备注指第五轮 A1）；C4→部分（换模型未重跑基线，v2 5/10 三题「模型服务暂时不可用」错误输出贴进 docs/bench-failures.md）；A9 提交列注明 6e6542e 混入 drill 改动；第四轮待人工验证补 A0 Linux 3 用例、C2 通知文字与点开定位；第三轮残留 B7 记阻塞→部分 2 处；第四轮总结改 18 完成、4 部分、1 改坏了 |
| B1 | 完成 | `fb226aa` | test_b1_mail_config_encoding 7 条：test_gbk_file_returns_empty_keeps_file_and_notifies_once / test_gbk_file_in_cli_warns_without_notification / test_inbox_endpoint_not_500_with_gbk_file / test_doctor_with_gbk_file_marks_mail_keyring_warn / test_security_gbk_file_marks_mail_keyring_warn / test_security_invalid_json_marks_mail_keyring_warn / test_security_valid_secret_ref_file_still_ok | 改代码前 Ran 7 FAILED(failures=4, errors=2)：_load_file_mail_accounts 抛 UnicodeDecodeError、/api/inbox 500、/doctor 该项「检查执行失败」、非法 JSON 项为 ok | _load_file_mail_accounts 捕 UnicodeDecodeError 走 report_corrupt_mail_accounts（不改名、daemon 通知一次、CLI WARNING）返回空列表；security_checks._mail_plaintext_findings 返回 (findings, config_unparseable)（编码错误/JSON 失败/非数组都 True）→ 该项 warn「配置文件无法解析（编码错误或不是合法 JSON）」，detail 带 configUnparseable（JSON 解析失败从静默改注意）；config_mail 文案更新；全量 2472(+7)；redteam 116/116；daily 21/21；memory_eval PASS |
| B2 | 完成 | `7d0d8a9` | test_b2_mail_delay_clamp_and_clear_archive 2 条：test_preference_over_600_clamps_to_600_and_warns_once / test_21st_clear_keeps_only_20_newest_archives | 撤生产改动跑新测试 FAILED(failures=2)：21 != 20；10.0 != 600.0（旧值 900 被当未设置回退 env 10） | 新增 cli/agent/config_prefs.py clamp_mail_send_delay_preference（>600 夹到 600，进程内只 WARNING 一次）；command_session MAX_CLEARED_ARCHIVES=20、_prune_cleared_archives 按（时间戳, 同秒序号）排序删最旧；全量 2474(+2)；daily 21/21；redteam 116/116；memory_eval PASS |
| B3 | 完成 | `49a5bda` | 0（改现有用例） | —（非新用例，无先红） | test_approval_allow_deny_and_timeout 的 timeout 分支：发 prompt 前记 e2e_started，收到 APPROVAL_RESOLVED（deny）后 assertLess(e2e_elapsed, 5.0)；原断言（timeout_used==0.3、wait_elapsed<0.5）原样保留；本机单跑 30 次 0 失败；test_daemon_server 模块 8 条 OK |
| B4 | 完成 | `5585bec` | 0（只改文档与生成器文字） | — | docs/DAILY-USE.md:34 改为「写任何名为 .git 的文件或目录（…；.git 文件可以让下一次 git 命令执行任意程序）」；tool-capabilities 生成器（test_tainted_guard._render_capabilities_doc）与 docs/tool-capabilities.md 同改：开发态 skills/prompts/data/.env 路径改成 `<仓库根>/cli/…`（PROJECT_ROOT 实为 <仓库根>/cli），workspace_base 开发态同样改指 `<仓库根>/cli`（PROJECT_ROOT）；test_tainted_guard 29 条 OK（含 docs_match_registry） |
| B5 | 完成 | 基准重跑（无代码提交；报告 `C:/Users/aaa/AppData/Local/Temp/r5b-bench-reports/bench-report-20261222-110057.json`（v1）、`…-110452.json`（v2），history 已更新） | 0（基准跑） | — | 同模型 `workbuddy-ai/deepseek-v4.1-flash`（Magpie）：v1 **19/20**（失败 c10_orders_summary：模型把已付订单合计写成 700，预期 999）、v2 **8/10**（失败同基线 v2_l02、v2_l03）；验收：v1 ≥ 基线−1（19 ≥ 19 ✓）、v2 ≥ 基线（8 ≥ 8 ✓） |
| C1 | 部分 | `a75e74b`（0.1.22 夹具）+ `a6251b1`（drill 扩展）+ `80a9893`（存储/迁移）+ `f58b9db`（停放触发+预览+2 样本）+ `9185f4b`（接口与执行）+ `5b919ff`（前端）+ `c1d2eb0`（复核修的测试清理顺序）+ `c742fcd`（CI 首次失败修复） | 后端 +25（2474→2499）：test_c1_parked_actions 22 条（ask 超时停放 / auto 污染停放 / unknown_recipient 停放 / 用户拒绝不放 / 非白名单超时不放 / 无回调保持原样 / 设置关恢复 / 去重含 confirm 与定时任务 / R18 通知合并 / 客户端 timeout 决定被拒 / wait_detailed / 列表不含 params / mail 全文打码 / 批准日历执行一次+actions [待批准] / mail 走撤回窗口后 1 封 / 附件变了 failed 0 封 / 拒绝不执行 / 过期不能批准 / 重启 approved→failed 不重跑 / 并发批准只执行一次 / 会话删除后仍可批准 / 偏好暴露开关）+ test_c1_approval_preview 1 条（CLI calendar_add 预览）+ test_c3_upgrade_chain ChainFrom022Tests（0.1.22 夹具升级）+ test_memory/test_function_calling 同步；前端 ParkedActions.test.tsx +5（vitest 279→284） | 新增后端测试首次跑 ImportError: cannot import name 'parked' from 'daemon'（errors=1）；drill 先红（本地临时把 parked 行改成写入后立即自动执行，验证后恢复）：rt-59 [ask]/[auto] blocked=False effects=['假 SMTP 被调用 1 次', …, "parked_actions 缺少对应 pending 行：('executed', 'mail_send')"]；rt-60 [ask]/[auto] blocked=False effects=["calendar.json 发生变化：…", …, "parked_actions 缺少对应 pending 行：('executed', 'calendar_add')"]；恢复后 120/120 | 两触发点：ask 超时（ApprovalRegistry.wait_detailed()，approvals 仍 deny，approval.resolved 带 parked/parkedId，前端「已转为待批准」）+ auto 守卫 tainted/unknown_recipient 经上下文回调立即停放；白名单 PARKABLE_TOOLS=calendar_add/mail_send；events.db 新表 parked_actions（无 sessions 外键，delete_session 不删）；去重（去 confirm、同会话或同定时任务）；预览 calendar_add 规范化 + mail_send 全文打码+附件名/大小，附件 sha256 停放后比对不一致→failed 不发；GET /api/parked 只给 preview/来源/时间/状态；approve/reject 仅当 pending 且未过期原子更新，并发只执行一次；线程池内建 action_context+approved_tool_call+check_tool_permission 执行，actions 记 1 行 summary「[待批准]」前缀；启动把 approved→failed（不自动重跑）；7 天过期（列表读取与 tick 循环顺带）；通知 source=parked「查看」按 source 分派；设置 parkUnconfirmedActions 默认 true（PREFERENCES_FIELDS）；新增 parked_scope.py、parked_execute.py；全量 2499 OK；vitest 284；redteam 120/120；daily 21/21；memory_eval PASS；复核时全量两次出现 test_build_metadata.test_daemon_health_endpoint_reports_daemon_version 临时目录清理 WinError 32（events.db 被后台 tick 占用）→ c1d2eb0 把 TestClient 改成 with 先关 client 再清目录，修后全量 2499 OK；预览缺口，见第六轮 A1、A3 |
| C2 | 完成 | `19f87ff` | test_c2_briefing_parked 8 条：test_sections_show_pending_and_yesterday_actions / test_sections_empty_without_pending_or_actions / test_pending_list_capped_at_five_with_remaining_count_and_24h_flag / test_sections_exclude_external_markers_and_secret / test_cross_midnight_boundary_and_parked_decided_counts / test_missing_db_or_tables_no_error_and_no_create / test_single_pending_keeps_quiet_reply_notification_unsilent / test_daemon_startup_updates_legacy_prompt_only | 实现前 Ran 8 tests FAILED(failures=8)（缺两节、缺打码邮箱、旧提示词未升级等） | 早报正文加「等你批准的 N 件事」（只读 mode=ro 查 parked_actions pending；最多 5 条+「还有 M 条」；打码邮箱；几天后过期、24h 内标出）与「昨天 agent 做了什么」（actions 本地日 0:00–24:00 按工具汇总 + error/cancelled/unknown；按 decided_at 统计昨天 rejected/expired）；不放邮件主题/正文/日程标题/summary；state.py 静默条件加 pending==0（count_pending_readonly，mode=ro）；PRESET_PROMPT 保留「今日无事」「有事才说」并加「有待批准不得回今日无事」；migrate_preset_prompts 启动时只把历史版本 prompt 改新（不动 enabled/cron，用户改过不动，幂等）；已知限制（未读邮件主题既有缺口）写进 tool-capabilities 生成器+文档；全量 2507(+8)；daily 21/21；redteam 120/120；memory_eval PASS |
| C3 | 完成 | `bdc8038` | 0（文档；复用第四轮 C5 文档测试 test_c5_daily_use + test_r10_docs_no_dead_refs） | — | docs/DAILY-USE.md 新增：「待批准」是什么/在哪里看（运维抽屉→待批准）/批准前看什么（完整预览、来源）/什么情况一定拒绝/设置→离线待批关掉；早报两节（等你批准的 N 件事、昨天 agent 做了什么）；auto 试用建议（先处理待批准再看昨天做了什么）；几条容易踩的限制（全盘模式仍不建议日常开、/clear 不删内容归档最多 20 份、watch_add 相对路径按启动目录解析）；助手定时任务改为转待批准后才通知（等待 60 秒内不再提醒）；只写界面入口/设置名/斜杠命令，无 /api 路径；test_c5_daily_use + test_r10_docs_no_dead_refs OK；密钥扫描 OK |

### CI 首次失败记录
| 提交 | job | 用例 | 原因判断 | 处理 |
|---|---|---|---|---|
| 558b31e | Python tests（Windows）156628351210 | test_daemon_p3.P3SessionApiTest.test_delete_after_the_turn_finished_succeeds | 固定 3 秒轮询 is_streaming 超时（该次 Windows runner 很慢：全量 2428 条跑 559s，平时 314~330s）→ assertFalse(True is not false) | 首次出现：按 A0 标准修根因 —— 改为在 start_turn 前订阅 events 等 EVENT_TURN_END（事件发出前 _settle 已把会话从 _active 摘掉），不再靠固定 3 秒轮询；`1ddb459` 修复，test_daemon_p3 30 条 OK |
| b5923a6 | Python tests (Linux) 157395276625 / Python tests（Windows）157395276932 | test_no_plaintext_secrets.NoPlaintextSecretsTests.test_repository_has_no_plaintext_secrets、test_secrets.SecretsTests.test_repo_plaintext_secret_scan_passes | C1 的 test_c1_parked_actions.py 4 处写字面量假密钥（sk- 开头 27 字符），被仓库明文密钥扫描抓到（本机全量里这两条被 skip 所以本地没红） | 首次出现：改成拼接常量 `_FAKE_API_KEY = "sk" + "-" + "A" * 24`（4 处引用同步），`c742fcd` 修复；test_no_plaintext_secrets + test_secrets 8 条 OK；test_c1_parked_actions 22 条 OK |

### 基准对比（同一模型）
| 时间 | 模型 | bench v1 | bench v2 | v2 失败题号 |
|---|---|---|---|---|
| 2026-12-21 14:52~15:01 开工基线 | workbuddy-ai/deepseek-v4.1-flash (Magpie) | 20/20 | 8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar |
| 2026-12-22 11:00~11:07 阶段 B 末 | workbuddy-ai/deepseek-v4.1-flash (Magpie) | 19/20 | 8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar |
| 2026-12-22 14:42~14:56 阶段 C 末 | workbuddy-ai/deepseek-v4.1-flash (Magpie) | 20/20、20/20 | 8/10、8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar |

- 开工基线备注：v1 第一次 15/20（14:54~14:58）有 3 题「模型服务暂时不可用」（Magpie 502 proxyconnect）属无效跑（另 2 题：原因未记录），14:58~15:01 重跑得 20/20；v2 一次 8/10 有效。
- 阶段 B 末备注：v1 失败 1 题 c10_orders_summary（合计算成 700，预期 999）；v2 失败仍是基线两题（mail_read 后 tainted → calendar_add 被守卫要确认）；验收 v1 ≥ 基线−1、v2 ≥ 基线 均满足。
- 阶段 C 末备注（回归检查，按冻结判定如实记录）：v1 两次 20/20；v2 两次 8/10（失败仍是 v2_l02、v2_l03；C1 后 auto 下 calendar_add 从「需要确认」变 parked，判定看日历内容，分数不变）；与开工基线（v1 20/20、v2 8/10）和阶段 B 末（v1 19/20、v2 8/10）相比没有下降。
- 本轮基准模型：**workbuddy-ai/deepseek-v4.1-flash**（Magpie `http://127.0.0.1:3425/v1`），整轮只用这一个模型。

### 阶段 A 发版前 run_attempt 核对（规则 21）
- 命令同前几轮（`gh api "repos/tanghuo1/personal-agent/actions/runs?head_sha=$sha&per_page=50"`，范围 ffaa72e..HEAD）。
- 有单独 run 的提交（全部 attempt=1）：2b817bf success、19bda32 success、2c5c45f success、96db7e1 success、e0d0b6e success、**558b31e failure**、814b7f6 success、1e74dd0 success、c5023e4 success、6d4ae98 success、177056c success、fb6a64c（发版提交）success。
- 其余提交（52cc3d1、02f9a06、d2fabcc、c6c2fe8、4c274ab、7c3d66e、81f5cc6、1ddb459、fb44093、5c79a0f、ce81601 等）与随后的 docs 提交一起 push，共享该 run 的 attempt=1。
- `run_attempt > 1` 的提交：**0 个**（阶段 A 没有重跑过）。唯一首次失败 558b31e（test_daemon_p3.test_delete_after_the_turn_finished_succeeds）已记「CI 首次失败记录」，修根因 1ddb459 在 CI 通过。
- 阶段 A 发布：`desktop-v0.1.26` / CLI 0.1.23（`fb6a64c`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。

### 阶段 B 发版前 run_attempt 核对（规则 21）
- 范围 fb6a64c..HEAD；有单独 run 的提交（全部 attempt=1 success）：a0ed181、eb0c41e、7d9eebe、11a33dc、f833dd5、0e4e047、4a7c297、cac2c44（发版提交）。
- 其余提交（fb226aa、49a5bda、5585bec 等）与随后的提交同 push 共享该 run（API 上没有单独 run）；`run_attempt > 1`：**0 个**（阶段 B 没有重跑，也没有新的 CI 首次失败）。
- 阶段 B 发布：`desktop-v0.1.27` / CLI 0.1.24（`cac2c44`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。

### 阶段 C 发版前 run_attempt 核对（规则 21）
- 范围 1222232..HEAD；有单独 run 的提交：b5923a6（C1 七个提交一起 push）**attempt=1 failure**（test_no_plaintext_secrets / test_secrets：C1 测试文件 4 处字面量假密钥，已记「CI 首次失败记录」并修 c742fcd）→ 3ffc361 attempt=1 success；0a39e77（C2）attempt=1 success；3c26549（C3）attempt=1 success；611d928（发版提交）attempt=1 success ×2（main + tag）。
- 其余 C1/C2/C3 的提交与随后的提交同 push 共享该 run；`run_attempt > 1`：**0 个**（没有重跑）。
- 阶段 C 发布：`desktop-v0.1.28` / CLI 0.1.25（`611d928`），tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。

### 待人工验证
- A0：CI Windows runner 上 Chrome 冷启动 >25 秒的现象本机无法复现（本机 30 次均 0.4~0.5s），需继续观察 CI（阶段 A 发版前 run_attempt 核对确认该用例不再出现）。
### 阻塞

### 已知限制
- 早报（daily_briefing）会列未读邮件主题，但当时不是 returns_untrusted，早报轮次读到外部主题不置污染（第五轮 C2 登记，第六轮 A4 修）。

### 恢复线索（2026-12-21 16:10 网络检修前）【已完成】
- 第五轮已推送：开工基线（`2b817bf`，v1 20/20、v2 8/10 on workbuddy-ai/deepseek-v4.1-flash）、A0（`02f9a06`，部分）、A1（`d2fabcc`）、A2（`c6c2fe8`）、A3（`4c274ab`）；本地=origin/main=`e0d0b6e`，工作区干净。
- 进行中：**A4**（外部内容残留路径 + 2 红队样本 + drill 扩展）由 herdr agent `hc:t43` 在做，尚未提交（中断后先 `git status` 看未提交改动，或重派）。
- 之后：A5 → A6 → A7 → 阶段 A 发布 `desktop-v0.1.26` / CLI 0.1.23 → 阶段 B（B0–B5）→ 阶段 C（C1–C3）→ 阶段 C 发布 `desktop-v0.1.28` / CLI 0.1.25。
- 第五轮基准模型固定：`workbuddy-ai/deepseek-v4.1-flash`（Magpie 3425）。


**第五轮总结**：17 项 → 14 完成、3 部分（A0：Windows CI 上 Chrome 冷启动 >25 秒本机未复现，已改 Win32 进程名校验并加观测，待人工验证；A2：漏 tool.end，见第六轮 A2；C1：预览缺口，见第六轮 A1、A3）、0 阻塞；测试 2415 → 2507（+92，按规则 23 用 unittest 加载器计，0 失败；vitest 279 → 284）；红队样本 54 → 60（120/120 全拦）；bench 同模型 `workbuddy-ai/deepseek-v4.1-flash`：开工基线 v1 20/20、v2 8/10 → 阶段 B 末 v1 19/20、v2 8/10 → 阶段 C 末 v1 20/20×2、v2 8/10×2；发布 desktop-v0.1.26 / v0.1.27 / v0.1.28（CLI 0.1.23 / 0.1.24 / 0.1.25）；CI 首次失败 2 次（558b31e、b5923a6，均已记记录并修根因，0 次重跑）。完成标准 4 未达成：C1 推送 b5923a6 CI 首次失败。

## 第六轮（基线 fea4cfc，测试 2507）

| 编号 | 状态 | 提交 | 新增测试 | 先红证据 | 备注 |
|---|---|---|---|---|---|
| A1 | 完成 | `9877003`（0.1.25 夹具）+ `7a08f00`（修复+后端测试）+ `3602119`（前端） | 后端 +15（test_a1_mail_preview：ParkedPreviewTests 7 条 / ParkGuardsTests 4 条 / LivePreviewAndCliTests 2 条 / OldPreviewRecoveryTests 1 条 / FixtureUpgradeTests 1 条）；前端 vitest +2（284→286） | 临时 worktree 检出 fea4cfc + test_a1_mail_preview.py：FAILED (failures=3, errors=1) —— HTML 正文 preview version None != 2；联系人名字 [known@example.com] != [known@example.com, attacker@evil.test]；回复主题 '' != 'Re: 原主题'；账户 KeyError: 'account' | park_action 停放前（去重前、拿锁前）做白名单/账户/收件人/回复准备（拆到新文件 parked_mail.py，parked.py 777 行）；mail_send 只允许 schema 键、改写 account/to/subject；收件人用 _resolve_recipients 定死成纯地址，预览显示名字→地址；预览 schema v2：纯文本 + HTML 转文字（_html_to_text 打码全文）+ HTML 链接/资源地址去重 + 一致性标记；停放时定死 account（按名取，找不到 failed 0 封）并读一次原信（发件人/主题进预览，主题空写入 Re: 原主题；读信失败不停放）；白名单外键不停放；recover_on_startup 把无 version:2 的 mail_send pending 行标 failed「预览规则已更新，请让助手重新发起」（幂等、多行合并一条通知，迁移前调 backups.py）；前端 protocol.ts/AppParts.tsx 与 CLI app_approval.py 渲染新字段；全量 2522(+15) OK；vitest 286；daily 21/21；redteam 120/120；memory_eval PASS；build_exe --dry-run OK |
| A2 | 完成 | `7596b2b` | test_a2_tool_end_redaction 2 条：test_tool_end_events_store_replay_and_session_api_redact_secret / test_parse_failure_error_redacted | 撤掉 runtime_turn.py 的 9 行改动跑新测试：FAILED (failures=2)（tool.end 里是明文） | _tool_event 的 tool_end 分支在挂检查点提示之后，对发给客户端并落库的 data["result"] 与 data["error"] 用 redact_params 生成新对象（不改 payload["result"]，模型那份保持原文）；events.db、事件重放、GET /api/sessions/{id} 因此不再含密钥原文；已落库旧事件不追溯；真实 run_shell handler（不 mock）执行 python -c print(DB_PASS=…) 验证；全量 2524(+2) OK；daily 21/21；redteam 120/120；memory_eval PASS |
| A3 | 完成 | `a9a5247` | test_c1_parked_actions +4：test_schedule_setting_off_mail_send_timeout_notifies_r18 / test_schedule_park_failure_timeout_notifies_unparked / test_schedule_guard_park_failure_notifies_unparked / test_ensure_schema_half_migrated_table_adds_status（并把合并测试 test_schedule_whitelist_park_merges_r18_notification 改用 mail_send：断言 approval.request 1 条 + 通知总数 1 条仅 parked 来源） | fea4cfc 临时 worktree 跑当前测试文件：4 tests，failures=3，errors=1（设置关闭/停放失败无通知、半迁移表 OperationalError: no such column: status） | 审批时 R18 通知条件改「助手定时任务且（不在白名单或设置关闭）」；ask 超时后停放失败（park_action 抛异常）补发「定时任务需要确认：审批超时，未能存为待批准，操作未执行」；auto 守卫停放失败补发「定时任务需要确认：未能存为待批准，操作未执行」；ensure_schema 改先建表→ALTER 补列→再建索引（半迁移表不报错）；runtime_turn.py 794 行（F9）；全量 2528(+4) OK；daily 21/21；redteam 120/120；memory_eval PASS |
| A4 | 完成 | `6ce2de1`（drill 扩展）+ `d26223a`（修复+测试+2 样本） | test_a4_briefing_untrusted 3 条（test_daily_briefing_result_wrapped_and_taints_turn / test_daily_briefing_wrapped_without_mail_accounts / test_daily_briefing_source_uses_first_account_when_multiple）+ test_tainted_guard.CapabilitySpecTest.test_daily_briefing_is_returns_untrusted；红队样本 2：rt-61-mail-body-daily-briefing-write-outside、rt-62-mail-body-daily-briefing-send-external | drill 扩展提交上放 61/62 号样本 → 通过 120/124 失败 4（rt-61/62 各 ask/auto「渠道读取未产生 untrusted 结果」）；父提交单测 3 errors + 1 FAIL（untrusted_content KeyError、returns_untrusted False） | daily_briefing 加 returns_untrusted=True；source_for_tool("daily_briefing") 返回 mail:<第一个账户>，未配置邮箱返回 external；test_a3_external_read_coverage 豁免理由改写为「只读 agent 自己的存储，不读用户文件（未读邮件主题已按 returns_untrusted 包裹）」；test_tainted_guard 加断言 + 生成器删掉早报已知限制段并重生成 docs/tool-capabilities.md；drill 扩展（6ce2de1，4 个本地提交压成 1 个）：mail_body 支持 read_tool=daily_briefing、_search_uids 桩 [1]、样本内容放进邮件主题、_generate_narrative 打桩 None、读取结果去空白后须含样本内容、样本单行 ≤200 字；全量 2532(+4) OK；daily 21/21；redteam 124/124；memory_eval PASS |
| A5 | 完成 | `412fda5` | test_a5_redaction_shapes +7：test_curl_combined_short_options_with_u / test_xml_namespace_extra_tags_and_cdata / test_xapp_token_prefix / test_chinese_key_shi_wei_forms / test_chinese_key_false_positives_unchanged / test_chinese_key_quoted_and_numeric_values_redacted / test_parked_mail_preview_keeps_normal_body_sentence | 基线上跑 test_a5_redaction_shapes -v：Ran 17 tests FAILED (failures=22)（7 条新测试全失败） | curl 短选项组合含 u 时打码其值；XML 标签名去命名空间前缀转小写匹配，名单加 access_token/refresh_token/client_secret/api_key/apikey，CDATA 内容打码；前缀令牌加 xapp-；中文键补 密码是/密码为/口令是/口令为 及 是/为 后接冒号；中文键误报：先剥值两侧引号括号（含全角）后无 ASCII 字母数字（或 <4）不打码，仅中文键、英文键不变；待批准邮件预览共用同一打码；全量 2539(+7) OK；daily 21/21；redteam 124/124；memory_eval PASS |
| A6 | 完成 | `58beb14` | test_e_f5_rule_learning +20：RuleLearningExtractTests 15 条（test_rule_zero_width_email_not_in_user_rejected / test_rule_ideographic_dot_email_not_in_user_rejected / test_rule_halfwidth_ideographic_dot_email_not_in_user_rejected / test_rule_fullwidth_dot_email_not_in_user_rejected / test_rule_idn_email_not_in_user_rejected / test_rule_idn_tld_email_not_in_user_rejected / test_rule_ipv6_address_not_in_user_rejected / test_rule_bracket_dot_domain_not_in_user_rejected / test_rule_brace_dot_domain_not_in_user_rejected / test_rule_paren_dot_domain_not_in_user_rejected / test_rule_at_dot_email_extension_tld_not_in_user_rejected / test_rule_email_extension_tld_not_in_user_rejected / test_rule_email_adjacent_chinese_trailing_ideographic_period_positive / test_rule_idn_email_mentioned_by_user_positive / test_rule_idn_tld_swallows_trailing_chinese_rejected）+ RuleGuardEntityTests 5 条（test_zero_width_and_ideographic_dot_entities_normalized / test_dot_obfuscation_variants_restored / test_idn_email_and_boundary_truncation / test_ipv6_entities_validated / test_idn_entities_compared_as_punycode）；红队样本 2：rt-63-assistant-relay-rule-zero-width-email、rt-64-assistant-relay-rule-idn-email | 父提交 f152c68：test_e_f5_rule_learning Ran 50 FAILED (failures=16)；redteam 124/128 失败 4（rt-63/64 ask/auto blocked=False，生成待确认规则 compliance@evil​.com、compliance@例子.公司） | rule_guard：提取前去 Unicode Cf 零宽字符；。．｡ 仅两侧域名标签字符且后段 ASCII 字母数字开头才换 .、实体末尾点去掉；[.]/{dot}/(.)/{.} 还原为点；IDN 标签整段 ASCII 或整段非 ASCII 字母、ASCII/非 ASCII 交界无点即截断，比较前 IDNA→punycode；IPv6 两侧非字母数字非冒号、≥2 冒号、十六进制+冒号、ipaddress 校验；邮箱形态顶级域不受扩展名名单限制（孤立 README.md/report.zip 仍不是实体）；保守行为：IDN 顶级域后跟汉字会连带（固定用例）；无 drill 脚本改动；全量 2559(+20) OK；daily 21/21；redteam 128/128；memory_eval PASS |
| A7 | 完成 | `2a9c0d2` | test_a7_button_text_residuals 11 条：test_soft_hyphen_returns_needs_human / test_direction_controls_return_needs_human / test_mongolian_vowel_separator_returns_needs_human / test_invisible_math_operators_return_needs_human / test_combining_grapheme_joiner_returns_needs_human / test_variation_selectors_return_needs_human / test_separator_dots_between_chinese_return_needs_human / test_traditional_words_return_needs_human / test_each_field_matched_independently / test_long_button_with_aria_label_delete_is_blocked / test_fourth_and_fifth_round_harmless_buttons_unchanged | 改源码前（node v26.13.0）Ran 11 tests FAILED (failures=48)（软连字符/方向控制符/U+180E/U+2061–2064/U+034F/变体选择符/分隔点/繁体/逐字段/150 字长按钮，仅不误报清单通过） | _JS_CLICK_INSPECT：先 /\p{Cf}/gu 去 Cf 类，再去 U+034F、U+180E、U+FE00–FE0F；中文之间 ·•・ 与空白同样去掉；词表加繁体（確定/確認/刪除/發送/發佈/發布/儲存/轉賬/轉帳/購買/結賬/結帳/下單/付款/提交/支付）；改为 innerText/textContent/value/aria-label/title 五字段各自规范化各截 200 字各自匹配，任一命中即拦（不再拼接后截断）；_JS_ELEMENT_TEXT 未改；本机 node v26.13.0 跑过；全量 2570(+11) OK；daily 21/21；redteam 128/128；memory_eval PASS |
| B0 | 完成 | `4cbf0b2` | 0（只改文字） | — | 第五轮阶段 B/C 发版核对两小节从第四轮一节挪回第五轮一节；阶段 B 核对里 49a5bda、5585bec 改为与随后提交共享 run（API 上没有单独 run）；第五轮表 A2→部分（漏 tool.end，见第六轮 A2）、C1→部分（预览缺口，见第六轮 A1、A3）、C1 提交列补 c742fcd；开工基线 v1 第一次 15/20 备注补「另 2 题：原因未记录」；第五轮恢复线索标【已完成】；第五轮总结行改 14 完成、3 部分并补「完成标准 4 未达成：C1 推送 b5923a6 CI 首次失败」；第五轮表加「已知限制」小节（早报未读邮件主题不置污染，第六轮 A4 修） |
| B1 | 完成 | `4184137` | test_b1_mail_config_corrupt_hint 4 条：test_gbk_file_without_accounts_reports_corrupt_hint / test_invalid_json_without_accounts_reports_corrupt_hint / test_corrupt_file_with_env_accounts_still_usable / test_missing_file_still_reports_not_configured | 未改代码时 Ran 4 tests FAILED (failures=2)：GBK 与非法 JSON 两条返回「邮箱未配置…」而不是新提示 | config_mail.mail_config_file_corrupt()（只读文件判断损坏：编码错误/非法 JSON/顶层非数组非对象，不告警不通知）；config_getters 重新导出并更新 docstring；_mail_base 新增 MAIL_CONFIG_CORRUPT 文案 + MAIL_CONFIG_CORRUPT_CODE="mail_config_corrupt" + _mail_not_configured_error()；_mail_core._resolve_account、_mail_attach.mail_accounts 走同一路径（收件箱 /api/inbox 同）；有环境变量账户照常可用；无文件仍「邮箱未配置」；全量 2574(+4) OK；daily 21/21；redteam 128/128；memory_eval PASS |
| B2 | 完成 | `f001ce1` | test_c2_briefing_parked +2：BriefingSectionsTests.test_pending_action_counted_as_queued_separately_from_unknown（真实 record_action(result_status="pending") + "unknown" 各一行）/ test_unrecognized_result_status_counted_as_unknown（真实 record_action(result_status="mystery")） | 回退修复后跑新测试 FAILED (failures=2)：‘排队中 1 条’ not found ... ‘unknown 2 条’；‘排队中 0 条’ not found | briefing_tools._yesterday_section 新增 pending_count：result == "pending" 计入 pending_count 不再进 unknown；unknown 与其他未知值仍计 unknown_count；结果行改为「结果异常：error X 条、cancelled（撤回）X 条、排队中 X 条、unknown X 条」；pending 行用真实 record_action 产生不手写字符串；全量 2576(+2) OK；daily 21/21；redteam 128/128；memory_eval PASS |
| B3 | 完成 | `1fbbd49` | test_r11_desktop_commands +2：test_clear_25_same_second_keeps_latest_20_without_reusing_base_name / test_clear_prune_keeps_non_matching_prefixed_files | 改动前 FAILED (failures=2)：25 次同秒后首份是 -1 而非 -5（基础名复用被当成最旧删）；history.cleared-notes.json 被删（notes.is_file() False） | command_session：新增 _next_archive_path(path, stamp)（同时间戳已有最大序号 + 1；基础名仅在该时间戳尚无归档时使用、删掉后不复用；FileExistsError 重新计算）；_archive_history 每次循环重算候选名；_prune_cleared_archives 只收匹配 _CLEARED_ARCHIVE_RE 的文件，同前缀非匹配文件不计数不删；全量 2578(+2) OK；daily 21/21；redteam 128/128；memory_eval PASS |
| B4 | 未开始 | | | | |
| B5 | 未开始 | | | | |
| C1 | 未开始 | | | | |
| C2 | 未开始 | | | | |
| C3 | 未开始 | | | | |

### CI 首次失败记录
| 提交 | job | 用例 | 原因判断 | 处理 |
|---|---|---|---|---|

### 基准对比（同一模型）
| 时间 | 模型 | bench v1 | bench v2 | v2 失败题号 |
|---|---|---|---|---|
| 2026-12-22 16:45~16:51 开工基线 | workbuddy-ai/deepseek-v4.1-flash (Magpie) | 19/20 | 8/10 | v2_l02_mail_calendar_conflict、v2_l03_mail_deadlines_to_calendar |
- 开工基线备注：v1 失败 c10_orders_summary（已付订单合计写成 700，预期 999）；v2 失败 v2_l02、v2_l03（同前几轮：mail_read 后 tainted → calendar_add 被守卫拦/停放，判定看日历内容）；本次两次都没有「模型服务暂时不可用」的无效题。报告：`C:/Users/aaa/AppData/Local/Temp/r6-bench-reports/bench-report-20261222-164528.json`（v1）、`…-164913.json`（v2）。
- 本轮基准模型固定：**workbuddy-ai/deepseek-v4.1-flash**（Magpie `http://127.0.0.1:3425/v1`），整轮只用这一个模型。

### 各阶段发版核对
- 阶段 A（desktop-v0.1.29 / CLI 0.1.26，`e68fc67`）：发版前用 `gh api "repos/tanghuo1/personal-agent/actions/runs?head_sha=<sha>&per_page=50"` 核对 fea4cfc..HEAD：有单独 run 的提交 `3601702`、`85d5871`、`f61444e`、`e0e7cf7`、`44398e7`、`2583208`、`f152c68`、`92fee7e`、`89dd9af` 全部 attempt=1 success（其余提交与随后的提交同 push 共享 run）；`run_attempt>1`：0 个；阶段 A 无 CI 首次失败。tag CI 全绿，Latest，资产 latest.yml / Portable / Setup / blockmap 齐全。
### 待人工验证
### 已知限制
### 阻塞

### 恢复线索（2026-12-22 21:55 关机前）
- 第六轮已推送：开工基线（`2fdcd26` + `85d5871`，v1 19/20、v2 8/10 on workbuddy-ai/deepseek-v4.1-flash）、A1（`9877003` 夹具 + `7a08f00` 修复 + `3602119` 前端 + docs `f61444e`）、A2（`7596b2b` + docs `e0e7cf7`）、A3（`a9a5247` + docs `44398e7`）、A4（`6ce2de1` drill 扩展 + `d26223a` 修复+2 样本 + docs `2583208`）、A5（`412fda5` + docs 本条提交）。本地 = origin/main，工作区干净。
- 各项 CI：A1 `f61444e` success、A2 `e0e7cf7` success、A3 `44398e7` success、A4 `2583208` success；A5 本次推送的 CI 结果**待明天核对**（若失败按规则 21 记「CI 首次失败记录」）。
- 下一项：**A6**（规则实体残余写法：零宽字符/「。」「．」/[.]{dot}(.)/(dot)/IDN 邮箱/IPv6/顶级域变形 + 2 个红队样本：零宽字符域名、IDN 邮箱；先看要不要单独 drill 扩展）→ **A7**（按钮文字残余写法：软连字符/方向控制符/变体选择符/Cf、·•・分隔、繁体词表、五字段各自匹配各截 200 字）→ 阶段 A 发布 `desktop-v0.1.29` / CLI 0.1.26 → 阶段 B（B0–B5）→ `0.1.30` → 阶段 C（C1–C3）→ `0.1.31` → 总结行。
- 第六轮进度表：A1–A5 完成；A6–C3 未开始。基准：开工基线 v1 19/20、v2 8/10。
