"""配置默认值与常量（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

APP_NAME = "personal-agent"

DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 兼容常量：AGENT_MODEL 的历史缺省值。
# 注意它与环境变量 DEFAULT_MODEL 同名但含义不同：
#   - 本常量 = AGENT_MODEL 的默认模型名；
#   - 环境变量 DEFAULT_MODEL = 网关模型 id（写入 Settings.default_model）。
# P3-9：配置命名统一为 DEFAULT_MODEL，不再保留 MAGPIE_DEFAULT_MODEL 别名。
DEFAULT_MODEL = "group/never-stuck"

# Magpie 本地网关缺省配置（CLI v2 4.2）。
DEFAULT_MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_MAGPIE_API_KEY = "magpie-local-placeholder"
# G1：调用方标识。Magpie 用量页按该标识归类本 Agent 的请求。
DEFAULT_MAGPIE_CALLER_ID = "personal-agent"
# 打包态首启生成的默认模型：Magpie 自带的 "永不卡住" 分组模型，
# 始终可用；用户可在 .env 里改成别的模型 id，或用 /model 临时切换。
DEFAULT_GATEWAY_MODEL = "group/never-stuck"
DEFAULT_HISTORY_LIMIT = 10
# P4-1：上下文压缩。按字符/4 估算的 token 预算；<=0 表示关闭压缩。
DEFAULT_HISTORY_TOKEN_BUDGET = 12000
# 压缩时保留最近多少条原文，更旧的折叠成抽取式摘要。
DEFAULT_HISTORY_KEEP_RECENT = 4
# 阶段 C′ M1：每轮结束后自动从对话提炼长期事实。
# 开关、触发阈值（本轮新增消息数）与单次最多写入条数。
DEFAULT_MEMORY_AUTOEXTRACT_ENABLED = True
DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS = 4
DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS = 5
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_TEMPERATURE = 0.7
DEFAULT_MAX_TOKENS = 8192
# 单轮工具调用预算（B06）。窗口 12 是试用值：够跑完一段 6+ 步的小任务，
# 又能在失控循环时及时暂停。超过预算的调用会被丢弃，daemon 把该轮标成
# ``paused_budget``，不会自动重放。可用 ``TOOL_CALL_LIMIT`` 覆盖。
DEFAULT_TOOL_CALL_LIMIT = 12
# 任务级工具预算：单个用户任务允许跨轮自动续跑的总工具调用量（默认 3 轮×12）
# 与总时长（秒）。只在单轮预算耗尽时生效；两者任一超出即停下来等用户。
DEFAULT_TASK_TOOL_BUDGET = 60
DEFAULT_TASK_TOOL_ROUNDS = 5
DEFAULT_TASK_TIMEOUT = 600.0
DEFAULT_LOG_LEVEL = "INFO"

# ---------------------------------------------------------------------------
# 上下文窗口上限（规格 UI-replica-v3 9.3）
# ---------------------------------------------------------------------------
# 环境变量名：``CONTEXT_WINDOW``（可写进 .env）。
# 未设置 / 非法 / 非正数时上限为 ``None``：界面只显示已用 token，不显示百分比
# 与 ``used/limit``，也不允许用历史条数或已用 token 反推假上限。
CONTEXT_WINDOW_ENV = "CONTEXT_WINDOW"
# 可配置的默认上下文窗口；``None`` 表示“未知上限”。
DEFAULT_CONTEXT_WINDOW: int | None = None

# ---------------------------------------------------------------------------
# 阶段 I-B：权限分级与受控 shell 默认值
# ---------------------------------------------------------------------------
# 权限模式三档：
#   readonly —— 只读模式，文件写与 shell 一律拒绝；
#   ask     —— 默认模式，仅放行白名单内的只读 shell 命令；
#   auto    —— 放开 shell（写文件仍受项目根限制）。
PERMISSION_MODE_READONLY = "readonly"
PERMISSION_MODE_ASK = "ask"
PERMISSION_MODE_AUTO = "auto"
PERMISSION_MODES: tuple[str, ...] = (
    PERMISSION_MODE_READONLY,
    PERMISSION_MODE_ASK,
    PERMISSION_MODE_AUTO,
)
DEFAULT_PERMISSION_MODE = PERMISSION_MODE_ASK
# 受控 shell 默认超时（秒）与单次输出字符上限（超出部分截断并标注）。
DEFAULT_SHELL_TIMEOUT = 30.0
DEFAULT_SHELL_MAX_OUTPUT_CHARS = 8000
# shell 超时的允许区间（秒）：太短无法执行，太长会拖住会话。
MIN_SHELL_TIMEOUT = 1.0
MAX_SHELL_TIMEOUT = 600.0
# G3：Magpie 插件（magpie-plugin/）写入的数据目录配置文件。
# 插件只声明路径与字段，实际写入由 Magpie 完成，例如 {"default_model": "<模型 id>"}。
PERSISTED_CONFIG_FILENAME = "config.json"
PERSISTED_MODEL_KEY = "default_model"

# ---------------------------------------------------------------------------
# W2-B：thinking / reasoning 展示配置
# ---------------------------------------------------------------------------
# THINKING_LEVEL：推理档位（供 UI 选色与显示）。
#   合法取值：off / minimal / low / medium / high / xhigh / max；
#   默认空串 = “未知”——网关与模型没报档位时不猜，UI 自行决定怎么画。
#   注意 ``off`` 是“显式关闭”的合法档位，与空串（未知）不同。
THINKING_LEVEL_ENV = "THINKING_LEVEL"
THINKING_LEVELS: tuple[str, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
DEFAULT_THINKING_LEVEL = ""
# SHOW_THINKING：是否把推理内容展示给用户；0/1，默认 0（不展示）。
SHOW_THINKING_ENV = "SHOW_THINKING"
DEFAULT_SHOW_THINKING = False
# 视为“开”的写法（与 MCP 开关的口径一致）。
SHOW_THINKING_ON_VALUES = frozenset({"1", "true", "on", "yes", "enable", "enabled"})

# ---------------------------------------------------------------------------
# 阶段 II：MCP 客户端配置（MASTER-PLAN 4.3 / P0 #8）
# ---------------------------------------------------------------------------
# MCP server 声明文件：<data_dir>/mcp.json，结构示例：
#   {"servers": [
#       {"name": "filesystem", "command": "npx",
#        "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/tmp"],
#        "env": {}},
#       {"name": "remote", "url": "https://example.com/mcp", "headers": {}}
#   ]}
# stdio 型用 command/args/env；Streamable HTTP 型用 url（可选 headers）。
# 文件不存在 = 不启用 MCP（默认行为不受影响）。
MCP_CONFIG_FILENAME = "mcp.json"
# 单个 server 的连接超时（秒）：超过即标记离线，不阻塞其它 server。
DEFAULT_MCP_CONNECT_TIMEOUT = 20.0
MIN_MCP_CONNECT_TIMEOUT = 1.0
MAX_MCP_CONNECT_TIMEOUT = 300.0
# 单次 MCP 工具调用的超时（秒）。
DEFAULT_MCP_CALL_TIMEOUT = 60.0
MIN_MCP_CALL_TIMEOUT = 1.0
MAX_MCP_CALL_TIMEOUT = 600.0
# MCP 开关的关闭关键字（环境变量 MCP_ENABLED）。
MCP_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "disable", "disabled"})

# ---------------------------------------------------------------------------
# P4-5：语音转写（OpenAI 兼容上游）
# ---------------------------------------------------------------------------
# TRANSCRIBE_BASE_URL 非空才算配置好（如 http://host:port/v1）；
# 未配置时 daemon 的 /api/transcribe 明确返回 503，而不是假装可用。
DEFAULT_TRANSCRIBE_MODEL = "whisper-1"
DEFAULT_TRANSCRIBE_TIMEOUT = 60.0
DEFAULT_TRANSCRIBE_MAX_BYTES = 25 * 1024 * 1024

# ---------------------------------------------------------------------------
# 阶段 III：轻量子代理（MASTER-PLAN P1 #13）
# ---------------------------------------------------------------------------
# M14：子代理一次对话的最长等待时间（秒）：默认 60s，可配上限 300s。
DEFAULT_SUBAGENT_TIMEOUT = 60.0
MIN_SUBAGENT_TIMEOUT = 1.0
MAX_SUBAGENT_TIMEOUT = 300.0
# 子代理最大嵌套深度（层）：1 表示子代理内不能再派生新的子代理。
DEFAULT_SUBAGENT_MAX_DEPTH = 1
MIN_SUBAGENT_MAX_DEPTH = 0
MAX_SUBAGENT_MAX_DEPTH = 1

# ---------------------------------------------------------------------------
# W4 阶段 V：后台任务 / 桌面通知 / 多会话（MASTER-PLAN P2 #14/#16/#18）
# ---------------------------------------------------------------------------
# 后台任务并发上限：环境变量 ``BG_MAX_TASKS``，默认 3；允许 1–10。
# 超出的任务排队（状态 queued），不会丢弃。
DEFAULT_BG_MAX_TASKS = 3
MIN_BG_MAX_TASKS = 1
MAX_BG_MAX_TASKS = 10
# 后台任务超时（秒）：环境变量 ``BG_TIMEOUT``，默认 600。
# 与受控 shell 的 MAX_SHELL_TIMEOUT 一致（单条命令最长 10 分钟）。
DEFAULT_BG_TIMEOUT = 600.0
MIN_BG_TIMEOUT = 1.0
MAX_BG_TIMEOUT = 600.0
# 后台任务记录里保留的输出尾部字符数（/tasks show 展示用）。
BG_OUTPUT_TAIL_CHARS = 2000
# 桌面通知开关：环境变量 ``NOTIFY_DESKTOP``，默认开；0/false/off/no 关闭。
# 关闭后后台任务完成只插系统消息，不弹系统通知。
DEFAULT_NOTIFY_DESKTOP = True
NOTIFY_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "disable", "disabled"})
# 多会话：会话目录名与「当前会话」指针文件名（均在 DATA_DIR 下）。
#   DATA_DIR/sessions/<id>/history.json —— 非默认会话的历史
#   DATA_DIR/current_session.json       —— 当前会话 id（下次启动恢复用）
SESSIONS_DIRNAME = "sessions"
CURRENT_SESSION_FILENAME = "current_session.json"
# 历史文件覆盖：环境变量 ``HISTORY_FILE``（相对路径按当前工作目录解析）。
# 多会话切换时指向会话自己的 history.json；未设置时沿用
# ``DATA_DIR/history.json``，默认会话行为完全不变。
HISTORY_FILE_ENV = "HISTORY_FILE"

# ---------------------------------------------------------------------------
# 本地自动化（早报 / 监控巡检 / 网关巡检）：daemon 内定时执行，不调模型
# ---------------------------------------------------------------------------
# AUTOMATION_ENABLED：总开关，默认开；关闭写法与 NOTIFY_DESKTOP 同口径。
AUTOMATION_ENABLED_ENV = "AUTOMATION_ENABLED"
DEFAULT_AUTOMATION_ENABLED = True
# AUTOMATION_TICK_SECONDS：巡检循环间隔（秒），默认 60，cron 精度到分钟。
DEFAULT_AUTOMATION_TICK_SECONDS = 60
# 三条内置任务的 5 段 cron 表达式（本地时区）。
DEFAULT_BRIEFING_CRON = "0 8 * * *"
DEFAULT_WATCH_CHECK_CRON = "0 * * * *"
DEFAULT_GATEWAY_CHECK_CRON = "30 * * * *"
# M7：外部 ICS 日历订阅（逗号分隔 URL，默认空）与同步周期（每 30 分钟）。
CALENDAR_ICS_URLS_ENV = "CALENDAR_ICS_URLS"
DEFAULT_CALENDAR_SYNC_CRON = "*/30 * * * *"
# M10：跟进提醒——每 15 分钟检查一次，发出 N 天（默认 3）未回复的邮件跟进。
FOLLOWUP_DAYS_ENV = "FOLLOWUP_DAYS"
DEFAULT_FOLLOWUP_DAYS = 3
DEFAULT_FOLLOWUP_CRON = "*/15 * * * *"

# ---------------------------------------------------------------------------
# 阶段 D′ D1：邮箱接入（IMAP / SMTP）
# ---------------------------------------------------------------------------
# MAIL_ACCOUNTS：JSON 数组，每项形如
#   {"name": "qq", "imap_host": "imap.qq.com", "imap_port": 993,
#    "smtp_host": "smtp.qq.com", "smtp_port": 465,
#    "user": "x@qq.com", PASSWORD_KEY: "...", "ssl": true}
# 未设置 / 非法 JSON / 条目缺字段时返回空列表，工具层据此返回「邮箱未配置」；
# 若 mail_accounts.json 损坏且合并后无账号，则返回「邮箱配置文件无法解析」。
# 密码字段只用于建立连接，绝不写日志、绝不出现在工具返回值里。
MAIL_ACCOUNTS_ENV = "MAIL_ACCOUNTS"
# 邮箱配置向导保存的账号文件（DATA_DIR/mail_accounts.json），密码只写 secret:// 引用。
MAIL_ACCOUNTS_FILENAME = "mail_accounts.json"
# 规范字段名是 "password"（见 .env.example）；同时兼容常见别名，
# 便于用户把 QQ/163 的「授权码」等写法直接填进来。
MAIL_PASSWORD_KEY = "password"
MAIL_PASSWORD_KEYS: tuple[str, ...] = (
    MAIL_PASSWORD_KEY,
    "password",
    "pass",
    "passwd",
    "auth_code",
    "authorization_code",
)
DEFAULT_MAIL_TIMEOUT = 30.0
MIN_MAIL_TIMEOUT = 1.0
MAX_MAIL_TIMEOUT = 300.0
MAIL_IMAP_DEFAULT_PORT = 993
MAIL_SMTP_DEFAULT_PORT = 465
# F12：发信撤回窗口（秒）。0 = 审批后立即发送（原行为）；
# 大于 0 时审批通过后先进入 daemon 发送队列，窗口内可撤回。
MAIL_SEND_DELAY_SECONDS_ENV = "MAIL_SEND_DELAY_SECONDS"
DEFAULT_MAIL_SEND_DELAY_SECONDS = 0.0
# B4：偏好里的撤回窗口上限（秒）；超过由 /api/preferences 拒绝，读取时按未设置处理。
MAX_MAIL_SEND_DELAY_SECONDS = 600.0

# ---------------------------------------------------------------------------
# 阶段 E · F13：文件改动可撤销（DATA_DIR/file-history）
# ---------------------------------------------------------------------------
# 每次工具覆盖/修改已有文件前，把原文件复制到
# ``<DATA_DIR>/file-history/<turn_id>/<相对路径>``；新建文件只记路径。
FILE_HISTORY_DIRNAME = "file-history"
# 单文件超过 20 MB 不备份，并在工具结果里提示（无法 /undo 还原）。
FILE_HISTORY_MAX_FILE_BYTES_ENV = "FILE_HISTORY_MAX_FILE_BYTES"
FILE_HISTORY_MAX_FILE_BYTES = 20 * 1024 * 1024
# 配额：保留最近 50 轮或 1 GB，先到先清（更旧的一轮到阈值时整轮清理）。
FILE_HISTORY_MAX_TURNS_ENV = "FILE_HISTORY_MAX_TURNS"
FILE_HISTORY_MAX_TURNS = 50
FILE_HISTORY_MAX_BYTES_ENV = "FILE_HISTORY_MAX_BYTES"
FILE_HISTORY_MAX_BYTES = 1024 * 1024 * 1024
# 兼容别名：与 DEFAULT_* 命名风格保持一致。
DEFAULT_FILE_HISTORY_MAX_TURNS = FILE_HISTORY_MAX_TURNS
DEFAULT_FILE_HISTORY_MAX_BYTES = FILE_HISTORY_MAX_BYTES
DEFAULT_FILE_HISTORY_MAX_FILE_BYTES = FILE_HISTORY_MAX_FILE_BYTES

# ---------------------------------------------------------------------------
# 阶段 E · F6：受控浏览器办事（持久 profile）
# ---------------------------------------------------------------------------
# BROWSER_PERSISTENT_PROFILE 默认关：关闭时每次使用临时 profile 并在退出时删除；
# 开启后排他使用 ``<DATA_DIR>/browser-profile/``，保留登录态（ACL 仅当前用户），
# 可在设置页一键清除。
BROWSER_PERSISTENT_PROFILE_ENV = "BROWSER_PERSISTENT_PROFILE"
BROWSER_PROFILE_DIRNAME = "browser-profile"
_BROWSER_TRUTHY = frozenset({"1", "true", "yes", "on"})


# ---------------------------------------------------------------------------
# 显式出站代理（S5）
# ---------------------------------------------------------------------------
# OUTBOUND_PROXY：联网工具使用的显式 HTTP 代理；默认空字符串 = 直连。
# 只读这个变量，继续不读 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY 等系统变量。
OUTBOUND_PROXY_ENV = "OUTBOUND_PROXY"
DEFAULT_OUTBOUND_PROXY = ""



# ---------------------------------------------------------------------------
# H3：通知中心外部推送渠道与免打扰
# ---------------------------------------------------------------------------
PUSH_CHANNELS_ENV = "PUSH_CHANNELS"
QUIET_HOURS_ENV = "QUIET_HOURS"
BARK_KEY_ENV = "BARK_KEY"
NTFY_TOPIC_ENV = "NTFY_TOPIC"
FEISHU_WEBHOOK_URL_ENV = "FEISHU_WEBHOOK_URL"
DEFAULT_PUSH_TIMEOUT = 5.0


FALLBACK_MODELS_ENV = "FALLBACK_MODELS"
