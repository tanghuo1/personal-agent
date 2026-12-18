"""集中配置模块（规格 3.1.1 / 3.4.1）。

所有可调项均可通过环境变量覆盖，默认值统一在本模块维护；
其他模块只从本模块读取配置，不直接散落读取 ``os.environ``。
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .secrets import resolve_secret

logger = logging.getLogger(__name__)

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
# 未设置 / 非法 JSON / 条目缺字段时返回空列表，工具层据此返回「邮箱未配置」。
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


def browser_persistent_profile_enabled() -> bool:
    """是否启用浏览器持久 profile（默认关；只认显式真值）。"""
    raw = os.getenv(BROWSER_PERSISTENT_PROFILE_ENV, "")
    return raw.strip().lower() in _BROWSER_TRUTHY


def browser_profile_dir(data_dir: Path | None = None) -> Path:
    """返回浏览器持久 profile 目录：``<DATA_DIR>/browser-profile/``。"""
    base = data_dir if data_dir is not None else get_settings().data_dir
    return Path(base) / BROWSER_PROFILE_DIRNAME


# ---------------------------------------------------------------------------
# 显式出站代理（S5）
# ---------------------------------------------------------------------------
# OUTBOUND_PROXY：联网工具使用的显式 HTTP 代理；默认空字符串 = 直连。
# 只读这个变量，继续不读 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY 等系统变量。
OUTBOUND_PROXY_ENV = "OUTBOUND_PROXY"
DEFAULT_OUTBOUND_PROXY = ""


# ---------------------------------------------------------------------------
# 运行期路径（打包态与开发态分离）
# ---------------------------------------------------------------------------
def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包产物中。

    参数：无。
    返回：``sys.frozen`` 为真（打包态）时返回 True。
    """
    return bool(getattr(sys, "frozen", False))


def app_data_dir() -> Path:
    """返回应用数据目录：Windows 为 ``%APPDATA%\\personal-agent``。

    参数：无。
    返回：应用数据目录路径（非 Windows 回退到 ``~/.local/share/personal-agent``；
          连用户目录都拿不到时退到当前工作目录下的同名目录，保证不抛异常）。
    """
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / APP_NAME
    try:
        home = Path.home()
    except RuntimeError:
        # 环境变量被清空（测试里常见）时 Path.home() 会抛错；退化到工作目录。
        return Path.cwd() / APP_NAME
    return home / ".local" / "share" / APP_NAME


def install_root() -> Path:
    """返回打包态的安装根目录：exe 所在目录。

    onedir 布局下即 ``dist/personal-agent/``；仓库的 ``skills/`` 与 ``prompts/``
    由 ``scripts/build_exe.py`` 复制到这里随包分发，项目根因而回到安装目录，
    项目技能根与用户技能根不再重合。

    参数：无。
    返回：安装目录路径；拿不到 ``sys.executable`` 或解析失败时退回应用数据目录
          （只读资源于是落在用户目录，行为与旧版一致，不抛异常）。
    """
    executable = str(getattr(sys, "executable", "") or "").strip()
    if not executable:
        return app_data_dir()
    try:
        return Path(executable).resolve().parent
    except (OSError, RuntimeError):  # pragma: no cover - 异常路径兜底
        return app_data_dir()


def default_data_dir() -> Path:
    """返回默认数据目录：打包态为应用数据目录，开发态为仓库内 ``data/``。

    参数：无。
    返回：数据目录路径。
    """
    if is_frozen():
        return app_data_dir()
    return PROJECT_ROOT / "data"


def env_file_path() -> Path:
    """返回 .env 路径：打包态在应用数据目录，开发态在项目根目录。

    参数：无。
    返回：.env 文件路径。
    """
    if is_frozen():
        return app_data_dir() / ".env"
    return PROJECT_ROOT / ".env"


def default_env_content() -> str:
    """返回首启生成的默认 .env 内容（取值来自本模块常量，不硬编码版本）。

    G3：``DEFAULT_MODEL`` 故意留空——Magpie Agents 页会把选中的模型写入
    ``data/config.json``，若这里写死就会盖住插件的写入结果。模型解析顺序为
    ``DEFAULT_MODEL``（.env / 环境变量）→ ``data/config.json`` 的
    ``default_model`` → ``AGENT_MODEL``；开箱可用由 ``AGENT_MODEL`` 兜底。

    返回：.env 文本内容。
    """
    return "\n".join(
        [
            "# personal-agent 自动生成的默认配置，可直接修改后重启生效。",
            "# Magpie 本机网关地址（HTTP 明文）。",
            f"MAGPIE_BASE_URL={DEFAULT_MAGPIE_BASE_URL}",
            "# 本机网关占位密钥（本机网关不校验）。",
            f"MAGPIE_API_KEY={DEFAULT_MAGPIE_API_KEY}",
            "# 调用方标识，Magpie 用量页按它归类统计。",
            f"MAGPIE_CALLER_ID={DEFAULT_MAGPIE_CALLER_ID}",
            "# 默认模型（网关模型 id）：由 Magpie Agents 页或手动填写；",
            "# 留空时回退 data/config.json（Magpie 写入）→ AGENT_MODEL。",
            "DEFAULT_MODEL=",
            "# 兜底模型（网关模型 id）：DEFAULT_MODEL 与 config.json 都没有时使用。",
            f"AGENT_MODEL={DEFAULT_GATEWAY_MODEL}",
            "# 备用模型链（逗号分隔的网关模型 id）：主模型超时/5xx/429/404/空响应时依次尝试。",
            "# 留空表示不启用 fallback；401/403 与 400 参数错误不会换模型。",
            "MODEL_FALLBACKS=",
            "# 发信撤回窗口（秒）：0 = 立即发送；桌面端推荐 30（窗口内可在通知/操作记录撤回）。",
            "MAIL_SEND_DELAY_SECONDS=0",
            "",
        ]
    )


def ensure_app_files() -> bool:
    """打包态首启准备：建数据目录并生成默认 .env（已存在则不覆盖）。

    开发态不做任何事（保持开发行为不变）。

    参数：无。
    返回：数据目录与 .env 已就绪时返回 True，否则返回 False。
    """
    if not is_frozen():
        return False
    data_dir = default_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("创建数据目录失败：%s", exc)
        return False
    env_path = env_file_path()
    if env_path.exists():
        return True
    try:
        env_path.write_text(default_env_content(), encoding="utf-8")
    except OSError as exc:
        logger.warning("生成默认 .env 失败：%s", exc)
        return False
    logger.info("已生成默认配置：%s", env_path)
    return True


# 项目根目录：开发态为源码仓库根；打包态为 exe 所在目录（onedir 安装目录）。
# 只读资源（skills/、prompts/）从这里读取，随 dist 一起分发；
PROJECT_ROOT = (
    Path(__file__).resolve().parent.parent if not is_frozen() else install_root()
)

# 沙箱根环境变量：打包态下文件/shell 工具可访问的范围。
# 为空时用进程当前工作目录（用户从哪个目录启动 exe 就在哪操作）。
WORKSPACE_ENV = "AGENT_WORKSPACE"

# 全盘模式的显式取值（环境变量或 config.json 的 ``workspace`` 字段）。
# 设为该值表示「不限制在单一工作区内」，允许访问整机文件；
# symlink/junction 防护与权限模式闸门仍然生效。
WORKSPACE_UNRESTRICTED_VALUES = frozenset({"*", "unrestricted", "any", "all"})
PERSISTED_WORKSPACE_KEY = "workspace"


def _workspace_unrestricted_from_env() -> bool:
    """环境变量或（仅打包态）config.json 是否要求全盘模式。

    环境变量在任何形态下都生效；``config.json`` 只在打包态读取，且只读
    当前数据目录下的那一份——不回落到 ``%APPDATA%``，否则开发态/测试会被
    用户机器上的真实配置污染。
    """
    raw = os.environ.get(WORKSPACE_ENV, "").strip().lower()
    if raw in WORKSPACE_UNRESTRICTED_VALUES:
        return True
    if raw:
        # 环境变量显式给出了具体目录：它就是最终工作区，config.json 不得覆盖。
        return False
    if not is_frozen():
        return False
    value = _load_persisted_config(
        persisted_config_file(get_settings().data_dir)
    ).get(PERSISTED_WORKSPACE_KEY)
    if isinstance(value, str) and value.strip().lower() in WORKSPACE_UNRESTRICTED_VALUES:
        return True
    return False


def workspace_unrestricted() -> bool:
    """文件/shell 工具是否处于「全盘模式」（不限制在单一工作区内）。"""
    return _workspace_unrestricted_from_env()


def _filesystem_root(anchor: Path) -> Path:
    """返回 anchor 所在盘的根目录；取不到时退回 anchor。"""
    try:
        return Path(anchor.anchor) if anchor.anchor else anchor
    except (OSError, RuntimeError, ValueError):
        return anchor


def workspace_base() -> Path:
    """返回「真实」工作目录（shell cwd、界面显示、git 探测用它）。

    与 :func:`workspace_root` 的区别：全盘模式下 root 会放大到盘符根（仅供
    containment 检查），但 shell 的工作目录与界面显示必须仍是真实目录。

    判定顺序：开发态 ``PROJECT_ROOT``；打包态
    ``AGENT_WORKSPACE``（非通配值）→ 当前目录 → ``install_root()``。

    参数：无。
    返回：绝对路径形式的工作目录；任何异常都退回一个可用目录，不抛错。
    """
    if not _workspace_unrestricted_from_env():
        # 受限模式：与 workspace_root 完全一致，保持既有调用方/测试语义。
        return workspace_root()
    if not is_frozen():
        return PROJECT_ROOT
    return _configured_or_cwd_root()


def workspace_root() -> Path:
    """返回文件/shell 工具的沙箱根（可读写范围）。

    判定顺序：
    - 开发态：固定为 ``PROJECT_ROOT``（源码仓库根），不随 cwd 漂移；
    - 打包态：环境变量 ``AGENT_WORKSPACE`` > 当前工作目录 > ``install_root()``。
      即默认「用户从哪个目录启动 exe 就在哪操作」，安装目录只读也不影响使用。
    - 全盘模式（``AGENT_WORKSPACE=*`` 或 ``config.json`` 的 ``workspace: "*"``）：
      返回工作区所在的盘符根，使 containment 检查覆盖整机。

    参数：无。
    返回：绝对路径形式的沙箱根；任何异常都退回一个可用目录，不抛错。
    """
    if _workspace_unrestricted_from_env():
        base = _configured_or_cwd_root()
        return _filesystem_root(base)
    if not is_frozen():
        return PROJECT_ROOT
    configured = _configured_or_cwd_root()
    return configured


def _configured_or_cwd_root() -> Path:
    """解析环境变量/当前目录给出的基础目录（不含全盘模式处理）。

    通配值（``*`` 等）表示全盘模式，不是一个目录，必须跳过。
    """
    configured = os.environ.get(WORKSPACE_ENV, "").strip()
    if configured and configured.lower() not in WORKSPACE_UNRESTRICTED_VALUES:
        try:
            return Path(configured).expanduser().resolve()
        except (OSError, RuntimeError):
            try:
                return Path(configured).expanduser().absolute()
            except (OSError, RuntimeError):  # pragma: no cover - 极度异常路径
                logger.warning("环境变量 %s 无法解析，改用当前目录", WORKSPACE_ENV)
    try:
        return Path.cwd().resolve()
    except (OSError, RuntimeError):
        # cwd 被删除/无权限时退回安装目录，保证工具仍有一个绝对根。
        return install_root()

# 缺少可用网关配置时入口打印的配置说明，集中在此避免多处硬编码。
# P3-11：改为 Magpie 网关口径——本机 Magpie 网关免 Key，OPENAI_API_KEY 不再是必填项。
CONFIG_HELP = """\
未检测到可用的模型网关配置，程序无法调用模型。
本 CLI 默认接入本机 Magpie 网关（免 Key），请按以下步骤检查后重试：
  1. 先启动 Magpie 网关（默认地址 http://127.0.0.1:3425/v1）；
  2. 网关地址不同时，在项目根目录 .env 中设置 MAGPIE_BASE_URL；
  3. 可选：MAGPIE_API_KEY（占位 Key，本机网关不校验）、
     MAGPIE_CALLER_ID（调用方标识，默认 personal-agent，用于用量归类）；
  4. 可选：DEFAULT_MODEL（网关模型 id，省略时首轮对话自动解析）、
     AGENT_TEMPERATURE、AGENT_MAX_TOKENS、DATA_DIR、HISTORY_LIMIT、
     TOOL_CALL_LIMIT、REQUEST_TIMEOUT、LOG_LEVEL。
OPENAI_API_KEY 仅在直连 OpenAI 兼容服务时需要，不是必填项。
程序已安全退出，不会发起任何模型请求。
"""


def _load_dotenv_safe() -> None:
    """尽量加载配置文件目录下的 .env。

    开发态加载项目根目录的 .env；打包态加载应用数据目录的 .env
    （首启时自动生成，见 :func:`ensure_app_files`）。

    未安装 python-dotenv（例如仅做语法/干跑检查）时静默跳过，
    保证无第三方依赖时配置模块仍可导入。
    """
    try:
        from dotenv import load_dotenv  # pyright: ignore[reportMissingImports]
    except ImportError:  # 依赖尚未安装时不影响导入
        logger.warning("未安装 python-dotenv，已跳过 .env 加载")
        return
    try:
        load_dotenv(env_file_path())
    except Exception as exc:  # .env 损坏或读取失败不应影响启动
        logger.warning("加载 .env 失败，已忽略：%s", exc)


def _bootstrap_env() -> None:
    """启动准备：打包态先生成默认 .env，再加载配置。"""
    ensure_app_files()
    _load_dotenv_safe()


_bootstrap_env()


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_csv(name: str) -> tuple[str, ...]:
    """读取逗号分隔的环境变量：去空白、去空项、去重（保留首次出现顺序）。"""
    seen: set[str] = set()
    values: list[str] = []
    for part in (os.getenv(name) or "").split(","):
        item = part.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        values.append(item)
    return tuple(values)


def _env_optional_positive_int(name: str) -> int | None:
    """读取可选的正整数环境变量；未设置 / 非法 / 非正数时返回 ``None``。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("环境变量 %s 不是合法整数，已忽略：%s", name, raw)
        return None
    if value <= 0:
        logger.warning("环境变量 %s 必须为正整数，已忽略：%s", name, raw)
        return None
    return value


def _resolve_data_dir(raw: str) -> Path:
    """解析数据目录：绝对路径原样使用，相对路径按当前工作目录解析。"""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else path.resolve()


# ---------------------------------------------------------------------------
# 阶段 I-B：权限模式与受控 shell 的运行期读取函数
# ---------------------------------------------------------------------------
_PERMISSION_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "pa_permission_override", default=None
)


def set_permission_override(mode: str | None) -> contextvars.Token:
    """为当前线程/上下文设置显式权限模式，返回可用于恢复的 token。

    daemon 的每个 turn 用 ``TurnContext.permission_mode`` 调用它，使工具
    handler 内部的 ``get_permission_mode()`` 也看到本轮模式，而不是进程默认值。
    """
    if mode is not None and mode not in PERMISSION_MODES:
        raise ValueError(f"非法权限模式：{mode!r}")
    return _PERMISSION_OVERRIDE.set(mode)


def reset_permission_override(token: contextvars.Token) -> None:
    """恢复 :func:`set_permission_override` 之前的权限模式。"""
    _PERMISSION_OVERRIDE.reset(token)


def get_permission_mode() -> str:
    """返回当前权限模式：``readonly`` / ``ask`` / ``auto``。

    显式覆盖（daemon 的 per-turn context）优先；否则取环境变量
    ``PERMISSION_MODE``（或 .env），默认 ``ask``；非法取值回退默认模式。
    """
    override = _PERMISSION_OVERRIDE.get()
    if override in PERMISSION_MODES:
        return str(override)
    mode = _env_str("PERMISSION_MODE", DEFAULT_PERMISSION_MODE).lower()
    if mode in PERMISSION_MODES:
        return mode
    logger.warning("PERMISSION_MODE 取值非法（%s），回退默认 %s", mode, DEFAULT_PERMISSION_MODE)
    return DEFAULT_PERMISSION_MODE


def get_shell_timeout() -> float:
    """返回受控 shell 的默认超时秒数。

    取值来自环境变量 ``SHELL_TIMEOUT``，默认 30 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("SHELL_TIMEOUT", DEFAULT_SHELL_TIMEOUT)
    if value < MIN_SHELL_TIMEOUT:
        return DEFAULT_SHELL_TIMEOUT
    if value > MAX_SHELL_TIMEOUT:
        return MAX_SHELL_TIMEOUT
    return value


def get_shell_max_output_chars() -> int:
    """返回受控 shell 单次输出的字符上限。

    取值来自环境变量 ``SHELL_MAX_OUTPUT_CHARS``，默认 8000；
    非数字或非正数时回退默认值。

    参数：无。
    返回：字符上限（int）。
    """
    value = _env_int("SHELL_MAX_OUTPUT_CHARS", DEFAULT_SHELL_MAX_OUTPUT_CHARS)
    if value <= 0:
        return DEFAULT_SHELL_MAX_OUTPUT_CHARS
    return value


def get_bg_max_tasks() -> int:
    """返回后台任务并发上限（默认 3）。

    取值来自环境变量 ``BG_MAX_TASKS``；非数字或超出 1–10 时收敛到区间内。

    参数：无。
    返回：并发上限（int，1–10）。
    """
    value = _env_int("BG_MAX_TASKS", DEFAULT_BG_MAX_TASKS)
    if value < MIN_BG_MAX_TASKS:
        return MIN_BG_MAX_TASKS
    if value > MAX_BG_MAX_TASKS:
        return MAX_BG_MAX_TASKS
    return value


def get_bg_timeout() -> float:
    """返回后台任务的单任务超时秒数（默认 600）。

    取值来自环境变量 ``BG_TIMEOUT``；非数字或超出 1–600 时收敛到区间内。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("BG_TIMEOUT", DEFAULT_BG_TIMEOUT)
    if value < MIN_BG_TIMEOUT:
        return MIN_BG_TIMEOUT
    if value > MAX_BG_TIMEOUT:
        return MAX_BG_TIMEOUT
    return value


def get_notify_desktop() -> bool:
    """返回是否启用桌面通知（``NOTIFY_DESKTOP``，默认开）。

    关闭写法与 MCP 开关同口径：``0/false/off/no/disable/disabled``。
    未设置或取值无法识别时按默认（开）处理。

    参数：无。
    返回：启用返回 True，显式关闭返回 False。
    """
    raw = _env_str("NOTIFY_DESKTOP", "1" if DEFAULT_NOTIFY_DESKTOP else "0").strip().lower()
    if not raw:
        return DEFAULT_NOTIFY_DESKTOP
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


# ---------------------------------------------------------------------------
# H3：通知中心外部推送渠道与免打扰
# ---------------------------------------------------------------------------
PUSH_CHANNELS_ENV = "PUSH_CHANNELS"
QUIET_HOURS_ENV = "QUIET_HOURS"
BARK_KEY_ENV = "BARK_KEY"
NTFY_TOPIC_ENV = "NTFY_TOPIC"
FEISHU_WEBHOOK_URL_ENV = "FEISHU_WEBHOOK_URL"
DEFAULT_PUSH_TIMEOUT = 5.0


def get_push_channels() -> tuple[str, ...]:
    """返回启用的外部推送渠道列表（``PUSH_CHANNELS``，逗号分隔，默认空）。

    参数：无。
    返回：小写渠道名元组，去空白、去重并保持原顺序；未配置时为空元组。
    """
    raw = _env_str(PUSH_CHANNELS_ENV, "")
    channels: list[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if name and name not in channels:
            channels.append(name)
    return tuple(channels)


def get_quiet_hours() -> str:
    """返回免打扰时段配置（``QUIET_HOURS``，形如 ``23:00-08:00``，默认空）。

    参数：无。
    返回：原始配置字符串；未配置时为空字符串（表示不启用）。
    """
    return _env_str(QUIET_HOURS_ENV, "")


def get_bark_key() -> str:
    """返回 Bark 推送 key（``BARK_KEY``，默认空）。"""
    return _env_str(BARK_KEY_ENV, "")


def get_ntfy_topic() -> str:
    """返回 ntfy 推送 topic（``NTFY_TOPIC``，默认空）。"""
    return _env_str(NTFY_TOPIC_ENV, "")


def get_feishu_webhook_url() -> str:
    """返回飞书机器人 Webhook 地址（``FEISHU_WEBHOOK_URL``，默认空）。"""
    return _env_str(FEISHU_WEBHOOK_URL_ENV, "")


def get_push_timeout() -> float:
    """返回外部推送单次 HTTP 请求超时秒数（``PUSH_TIMEOUT``，默认 5）。"""
    value = _env_float("PUSH_TIMEOUT", DEFAULT_PUSH_TIMEOUT)
    if value <= 0 or value > 60:
        return DEFAULT_PUSH_TIMEOUT
    return value


def get_memory_autoextract_enabled() -> bool:
    """返回是否启用每轮结束后的自动事实提炼（``MEMORY_AUTOEXTRACT_ENABLED``，默认开）。

    关闭写法与 ``NOTIFY_DESKTOP`` 同口径：``0/false/off/no/disable/disabled``。

    参数：无。
    返回：启用返回 True，显式关闭返回 False。
    """
    default = "1" if DEFAULT_MEMORY_AUTOEXTRACT_ENABLED else "0"
    raw = _env_str("MEMORY_AUTOEXTRACT_ENABLED", default).strip().lower()
    if not raw:
        return DEFAULT_MEMORY_AUTOEXTRACT_ENABLED
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


def get_memory_autoextract_min_turns() -> int:
    """返回触发事实提炼所需的本轮新增消息数（``MEMORY_AUTOEXTRACT_MIN_TURNS``）。

    默认 4；非正整数回退默认值。

    参数：无。
    返回：消息数阈值（>= 1）。
    """
    value = _env_int(
        "MEMORY_AUTOEXTRACT_MIN_TURNS", DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS
    )
    if value <= 0:
        return DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS
    return value


def get_memory_autoextract_max_facts() -> int:
    """返回单次提炼最多写入的事实条数（``MEMORY_AUTOEXTRACT_MAX_FACTS``）。

    默认 5；非正整数回退默认值。

    参数：无。
    返回：条数上限（>= 1）。
    """
    value = _env_int(
        "MEMORY_AUTOEXTRACT_MAX_FACTS", DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS
    )
    if value <= 0:
        return DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS
    return value


def _mail_bool(value: object, default: bool = True) -> bool:
    """把 JSON 里的 ssl 取值归一化为 bool（字符串 "false" 不能按真值处理）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in NOTIFY_DISABLED_VALUES:
            return False
        if raw in {"1", "true", "yes", "on", "enable", "enabled"}:
            return True
    return default


def _mail_port(value: object, default: int) -> int:
    """解析端口：非法 / 越界时回退默认端口。"""
    port: int | None = None
    if isinstance(value, bool):
        port = None
    elif isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    if port is None or not (1 <= port <= 65535):
        return default
    return port


def _normalize_mail_account(item: object, index: int) -> dict[str, object] | None:
    """校验并补全单个邮箱账号配置；缺关键字段时返回 None（跳过该条目）。

    只记录「第几项、缺什么」，不输出任何配置内容，避免密码进入日志。
    """
    if not isinstance(item, dict):
        logger.warning("MAIL_ACCOUNTS 第 %d 项不是 JSON 对象，已跳过", index + 1)
        return None

    def _text(key: str) -> str:
        value = item.get(key)
        return value.strip() if isinstance(value, str) else ""

    user = _text("user")
    imap_host = _text("imap_host")
    smtp_host = _text("smtp_host")
    if not user or not imap_host or not smtp_host:
        logger.warning(
            "MAIL_ACCOUNTS 第 %d 项缺少 user / imap_host / smtp_host，已跳过",
            index + 1,
        )
        return None

    password = ""
    for key in MAIL_PASSWORD_KEYS:
        candidate = item.get(key)
        if isinstance(candidate, str):
            password = candidate
            break

    return {
        "name": _text("name") or user,
        "imap_host": imap_host,
        "imap_port": _mail_port(item.get("imap_port"), MAIL_IMAP_DEFAULT_PORT),
        "smtp_host": smtp_host,
        "smtp_port": _mail_port(item.get("smtp_port"), MAIL_SMTP_DEFAULT_PORT),
        "user": user,
        MAIL_PASSWORD_KEY: password,
        "ssl": _mail_bool(item.get("ssl"), True),
    }


def _normalize_mail_items(payload: object, source: str) -> list[dict[str, object]]:
    """把 JSON 负载（数组或单个对象）归一化成账号列表。"""
    if isinstance(payload, dict):
        items: list[object] = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        logger.warning("%s 应为 JSON 数组，邮箱工具暂不可用", source)
        return []

    accounts: list[dict[str, object]] = []
    for index, item in enumerate(items):
        account = _normalize_mail_account(item, index)
        if account is not None:
            accounts.append(account)
    return accounts


def mail_accounts_file(data_dir: Path | None = None) -> Path:
    """返回邮箱账号配置文件路径：``<data_dir>/mail_accounts.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在）。
    """
    base = data_dir if data_dir is not None else get_settings().data_dir
    return Path(base) / MAIL_ACCOUNTS_FILENAME


def _load_env_mail_accounts() -> list[dict[str, object]]:
    """读取环境变量 ``MAIL_ACCOUNTS``（JSON 数组或单个对象）。"""
    raw = (os.getenv(MAIL_ACCOUNTS_ENV) or "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        logger.warning(
            "MAIL_ACCOUNTS 不是合法 JSON，邮箱工具暂不可用（不输出配置内容）"
        )
        return []
    return _normalize_mail_items(payload, "MAIL_ACCOUNTS")


def _load_file_mail_accounts() -> list[dict[str, object]]:
    """读取 ``DATA_DIR/mail_accounts.json``（配置向导保存的账号）。"""
    path = mail_accounts_file()
    try:
        if not path.is_file():
            return []
        raw = path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("读取 %s 失败，已忽略文件配置", MAIL_ACCOUNTS_FILENAME)
        return []
    if not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        logger.warning(
            "%s 不是合法 JSON，已忽略文件配置（不输出配置内容）",
            MAIL_ACCOUNTS_FILENAME,
        )
        return []
    return _normalize_mail_items(payload, MAIL_ACCOUNTS_FILENAME)


def get_mail_accounts() -> list[dict[str, object]]:
    """读取邮箱账号：合并环境变量 ``MAIL_ACCOUNTS`` 与 ``DATA_DIR/mail_accounts.json``。

    配置形状见模块常量区的说明：JSON 数组（也容忍单个对象）。未设置、
    JSON 非法或条目缺 ``user`` / ``imap_host`` / ``smtp_host`` 时跳过该来源/条目；
    工具层据空列表返回「邮箱未配置」，不抛异常。

    合并顺序：先读环境变量，再读文件；同名账号以文件（配置向导保存）为准，
    环境变量里的其余账号仍然生效。

    返回的字典包含 ``PASSWORD`` 字段，仅供 :mod:`tools.mail_tools` 建立连接；
    日志与工具返回值都不得输出它。

    参数：无。
    返回：账号字典列表（每次调用重新读取，便于测试切换）。
    """
    accounts = _load_env_mail_accounts()
    positions = {
        str(account.get("name")): index for index, account in enumerate(accounts)
    }
    for account in _load_file_mail_accounts():
        name = str(account.get("name"))
        if name in positions:
            accounts[positions[name]] = account
        else:
            positions[name] = len(accounts)
            accounts.append(account)
    return accounts


def get_mail_timeout() -> float:
    """返回邮箱 IMAP / SMTP 连接超时秒数（``MAIL_TIMEOUT``，默认 30）。

    取值非数字或超出 1–300 时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MAIL_TIMEOUT", DEFAULT_MAIL_TIMEOUT)
    if value < MIN_MAIL_TIMEOUT:
        return DEFAULT_MAIL_TIMEOUT
    if value > MAX_MAIL_TIMEOUT:
        return MAX_MAIL_TIMEOUT
    return value


def get_mail_send_delay_seconds() -> float:
    """返回发信撤回窗口秒数（``MAIL_SEND_DELAY_SECONDS``，默认 0）。

    0 表示审批通过后立即发送（保持原行为）；大于 0 时延迟发送并可撤回。
    非法、非有限数或负数一律回退 0。
    """
    try:
        raw = os.getenv(MAIL_SEND_DELAY_SECONDS_ENV)
        if raw is None or not raw.strip():
            return DEFAULT_MAIL_SEND_DELAY_SECONDS
        value = float(raw.strip())
    except (TypeError, ValueError):
        return DEFAULT_MAIL_SEND_DELAY_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_MAIL_SEND_DELAY_SECONDS
    return value


def _positive_env_int(name: str, default: int) -> int:
    """读取正整数环境变量；缺失、非法或 <=0 时回退 ``default``。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def get_file_history_max_turns() -> int:
    """返回文件历史保留轮数上限（``FILE_HISTORY_MAX_TURNS``，默认 50）。"""
    return _positive_env_int(FILE_HISTORY_MAX_TURNS_ENV, FILE_HISTORY_MAX_TURNS)


def get_file_history_max_bytes() -> int:
    """返回文件历史总字节上限（``FILE_HISTORY_MAX_BYTES``，默认 1 GB）。"""
    return _positive_env_int(FILE_HISTORY_MAX_BYTES_ENV, FILE_HISTORY_MAX_BYTES)


def get_file_history_max_file_bytes() -> int:
    """返回单文件备份上限（``FILE_HISTORY_MAX_FILE_BYTES``，默认 20 MB）。"""
    return _positive_env_int(
        FILE_HISTORY_MAX_FILE_BYTES_ENV, FILE_HISTORY_MAX_FILE_BYTES
    )


def get_outbound_proxy() -> str:
    """返回联网工具显式出站代理（``OUTBOUND_PROXY``）；留空表示直连。

    只读 ``OUTBOUND_PROXY``，不读取 ``HTTP_PROXY`` 等系统代理环境变量。
    每次调用重新读环境变量，便于测试切换。

    参数：无。
    返回：去掉首尾空白的代理 URL；未设置或为空时返回空字符串。
    """
    return _env_str(OUTBOUND_PROXY_ENV, DEFAULT_OUTBOUND_PROXY)


def get_automation_enabled() -> bool:
    """返回是否启用本地自动化循环（``AUTOMATION_ENABLED``，默认开）。

    关闭写法与 ``NOTIFY_DESKTOP`` 同口径：``0/false/off/no/disable/disabled``。
    未设置或无法识别时按默认（开）处理。
    """
    default = "1" if DEFAULT_AUTOMATION_ENABLED else "0"
    raw = _env_str(AUTOMATION_ENABLED_ENV, default).strip().lower()
    if not raw:
        return DEFAULT_AUTOMATION_ENABLED
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


def get_automation_tick_seconds() -> float:
    """返回自动化循环 tick 间隔（``AUTOMATION_TICK_SECONDS``，默认 60 秒）。

    非数字或非正数时回退默认值。
    """
    value = _env_float(
        "AUTOMATION_TICK_SECONDS", float(DEFAULT_AUTOMATION_TICK_SECONDS)
    )
    if value <= 0:
        return float(DEFAULT_AUTOMATION_TICK_SECONDS)
    return value


def get_briefing_cron() -> str:
    """早报定时表达式（``BRIEFING_CRON``，默认 ``0 8 * * *``）。"""
    return _env_str("BRIEFING_CRON", DEFAULT_BRIEFING_CRON)


def get_watch_check_cron() -> str:
    """监控巡检定时表达式（``WATCH_CHECK_CRON``，默认 ``0 * * * *``）。"""
    return _env_str("WATCH_CHECK_CRON", DEFAULT_WATCH_CHECK_CRON)


FALLBACK_MODELS_ENV = "FALLBACK_MODELS"


def get_fallback_models() -> tuple[str, ...]:
    """返回自愈切备用模型列表（``FALLBACK_MODELS``，逗号分隔，默认空）。

    参数：无。
    返回：去空白、去重并按原顺序排列的模型 id 元组；未配置时为空元组（不切）。
    """
    raw = _env_str(FALLBACK_MODELS_ENV, "")
    models: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name not in models:
            models.append(name)
    return tuple(models)


def get_gateway_check_cron() -> str:
    """网关巡检定时表达式（``GATEWAY_CHECK_CRON``，默认 ``30 * * * *``）。"""
    return _env_str("GATEWAY_CHECK_CRON", DEFAULT_GATEWAY_CHECK_CRON)


def get_calendar_ics_urls() -> tuple[str, ...]:
    """外部日历 ICS 订阅地址（``CALENDAR_ICS_URLS``，逗号分隔，默认空）。"""
    return _env_csv(CALENDAR_ICS_URLS_ENV)


def get_calendar_sync_cron() -> str:
    """外部日历同步定时表达式（``CALENDAR_SYNC_CRON``，默认每 30 分钟）。"""
    return _env_str("CALENDAR_SYNC_CRON", DEFAULT_CALENDAR_SYNC_CRON)


def get_followup_days() -> int:
    """邮件跟进天数阈值（``FOLLOWUP_DAYS``，默认 3）；非正数回退默认。"""
    value = _env_int(FOLLOWUP_DAYS_ENV, DEFAULT_FOLLOWUP_DAYS)
    return value if value > 0 else DEFAULT_FOLLOWUP_DAYS


def get_followup_cron() -> str:
    """跟进提醒定时表达式（``FOLLOWUP_CRON``，默认 ``*/15 * * * *``）。"""
    return _env_str("FOLLOWUP_CRON", DEFAULT_FOLLOWUP_CRON)


def get_session_history_file() -> Path | None:
    """返回历史文件覆盖路径（``HISTORY_FILE``）；未设置时返回 ``None``。

    多会话切换时由 ``cli.sessions`` 写入该变量，把内核读写的历史固定到会话
    自己的 ``history.json``；默认会话会清掉该变量，回到 ``DATA_DIR/history.json``。

    参数：无。
    返回：绝对路径；未设置或为空串时返回 ``None``（沿用默认历史文件）。
    """
    raw = _env_str(HISTORY_FILE_ENV, "").strip()
    if not raw:
        return None
    return _resolve_data_dir(raw)


def get_context_window() -> int | None:
    """返回上下文窗口上限（token）；未配置时返回 ``None``。

    来源：环境变量 ``CONTEXT_WINDOW``（或 .env 中同名变量）。规格 UI-replica-v3
    9.3 的取值优先级是「模型元数据 → 显式配置 → 可配置默认值」；本仓库当前没有
    可用的模型元数据来源，因此只有显式配置这一档。未设置时返回 ``None``，
    调用方据此只展示已用 token，不展示百分比与 ``used/limit``。

    参数：无。
    返回：正整数上限；未设置或非法时为 ``None``。
    """
    value = _env_optional_positive_int(CONTEXT_WINDOW_ENV)
    if value is not None:
        return value
    return DEFAULT_CONTEXT_WINDOW


def get_usage_daily_limit() -> int | None:
    """L7 每日 token 用量上限（``USAGE_DAILY_LIMIT``）；空/非法 = 不限。"""
    return _env_optional_positive_int("USAGE_DAILY_LIMIT")


def get_usage_monthly_limit() -> int | None:
    """L7 每月 token 用量上限（``USAGE_MONTHLY_LIMIT``）；空/非法 = 不限。"""
    return _env_optional_positive_int("USAGE_MONTHLY_LIMIT")


def get_thinking_level() -> str:
    """返回当前推理档位（thinking level）。

    取值来自环境变量 ``THINKING_LEVEL``（或 .env 中同名变量）：
    ``off`` / ``minimal`` / ``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max``；
    未设置时返回空串（未知），非法取值也回退为空串（不猜、不报错）。

    参数：无。
    返回：合法档位或空串（未知）。
    """
    level = _env_str(THINKING_LEVEL_ENV, DEFAULT_THINKING_LEVEL).lower()
    if not level:
        return DEFAULT_THINKING_LEVEL
    if level in THINKING_LEVELS:
        return level
    logger.warning(
        "THINKING_LEVEL 取值非法（%s），回退为未知（空串）", level
    )
    return DEFAULT_THINKING_LEVEL


def get_show_thinking() -> bool:
    """返回是否展示推理内容（thinking）。

    取值来自环境变量 ``SHOW_THINKING``（或 .env 中同名变量），默认 0（不展示）；
    ``1`` / ``true`` / ``on`` / ``yes`` 视为开，其余（含未设置）视为关。

    参数：无。
    返回：是否展示推理内容。
    """
    raw = _env_str(SHOW_THINKING_ENV, "1" if DEFAULT_SHOW_THINKING else "0").lower()
    return raw in SHOW_THINKING_ON_VALUES


def get_subagent_timeout() -> float:
    """返回子代理一次对话的最长等待秒数。

    取值来自环境变量 ``SUBAGENT_TIMEOUT``，默认 60 秒；非数字或低于下限时
    回退默认值，超过上限时截断到 300 秒。

    参数：无。
    返回：超时秒数（float，1–300）。
    """
    value = _env_float("SUBAGENT_TIMEOUT", DEFAULT_SUBAGENT_TIMEOUT)
    if value < MIN_SUBAGENT_TIMEOUT:
        return DEFAULT_SUBAGENT_TIMEOUT
    return min(value, MAX_SUBAGENT_TIMEOUT)


def get_subagent_max_depth() -> int:
    """返回子代理最大嵌套深度。

    取值来自环境变量 ``SUBAGENT_MAX_DEPTH``，默认 1；非法或超出区间（0–1）时
    回退默认值。0 表示禁止派生（子代理工具直接返回可读拒绝），1 表示允许一层。

    参数：无。
    返回：嵌泳深度（int）。
    """
    value = _env_int("SUBAGENT_MAX_DEPTH", DEFAULT_SUBAGENT_MAX_DEPTH)
    if value < MIN_SUBAGENT_MAX_DEPTH or value > MAX_SUBAGENT_MAX_DEPTH:
        return DEFAULT_SUBAGENT_MAX_DEPTH
    return value


def persisted_config_file(data_dir: Path | None = None) -> Path:
    """返回持久化配置文件路径：``<data_dir>/config.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在）。
    """
    base = data_dir if data_dir is not None else get_settings().data_dir
    return Path(base) / PERSISTED_CONFIG_FILENAME


# ---------------------------------------------------------------------------
# 阶段 II：MCP 配置（MASTER-PLAN 4.3 / P0 #8）
# ---------------------------------------------------------------------------
def mcp_config_file(data_dir: Path | None = None) -> Path:
    """返回 MCP server 声明文件路径：``<data_dir>/mcp.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在；不存在即代表不启用 MCP）。
    """
    base = data_dir if data_dir is not None else get_settings().data_dir
    return Path(base) / MCP_CONFIG_FILENAME


def mcp_enabled(data_dir: Path | None = None) -> bool:
    """返回当前是否启用 MCP 客户端。

    判定规则：
    - 环境变量 ``MCP_ENABLED`` 显式关闭（``0``/``false``/``off``/``no``）→ 关闭；
    - 显式开启（``1``/``true``/``on``/``yes``）→ 开启；
    - 未设置 → 仅当 ``<data_dir>/mcp.json`` 存在时开启（文件不存在 = 不启用）。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：是否启用 MCP。
    """
    raw = _env_str("MCP_ENABLED", "").lower()
    if raw:
        if raw in MCP_DISABLED_VALUES:
            return False
        if raw in {"1", "true", "on", "yes", "enable", "enabled"}:
            return True
        logger.warning("MCP_ENABLED 取值无法识别（%s），按配置文件是否存在判断", raw)
    return mcp_config_file(data_dir).is_file()


def get_mcp_connect_timeout() -> float:
    """返回单个 MCP server 的连接超时秒数。

    取值来自环境变量 ``MCP_CONNECT_TIMEOUT``，默认 20 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MCP_CONNECT_TIMEOUT", DEFAULT_MCP_CONNECT_TIMEOUT)
    if value < MIN_MCP_CONNECT_TIMEOUT:
        return DEFAULT_MCP_CONNECT_TIMEOUT
    if value > MAX_MCP_CONNECT_TIMEOUT:
        return DEFAULT_MCP_CONNECT_TIMEOUT
    return value


def get_mcp_call_timeout() -> float:
    """返回单次 MCP 工具调用的超时秒数。

    取值来自环境变量 ``MCP_CALL_TIMEOUT``，默认 60 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MCP_CALL_TIMEOUT", DEFAULT_MCP_CALL_TIMEOUT)
    if value < MIN_MCP_CALL_TIMEOUT:
        return DEFAULT_MCP_CALL_TIMEOUT
    if value > MAX_MCP_CALL_TIMEOUT:
        return DEFAULT_MCP_CALL_TIMEOUT
    return value


def persisted_config_files(data_dir: Path | None = None) -> list[Path]:
    """返回持久化配置候选路径（按优先级）。

    顺序：``<DATA_DIR>/config.json`` → ``%APPDATA%\\personal-agent\\config.json``。

    - 开发态 ``DATA_DIR`` 是仓库的 ``data/``，打包态是 ``%APPDATA%\\personal-agent``；
    - 兜底项让 Magpie 插件统一写应用数据目录时，开发态与 exe 都能读到；
    - 两者指向同一文件时只返回一个，避免重复读取。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：候选路径列表（第一个为最高优先级）。
    """
    primary = persisted_config_file(data_dir)
    fallback = app_data_dir() / PERSISTED_CONFIG_FILENAME
    if fallback == primary:
        return [primary]
    return [primary, fallback]


def _load_persisted_config(path: Path) -> dict[str, object]:
    """读取并解析一个持久化配置文件。

    参数：path 为配置文件路径。
    返回：解析后的 dict；文件不存在、不是合法 JSON 对象或读失败时返回空 dict
          （只记警告，不抛异常——配置文件损坏不应阻止 CLI 启动）。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.warning("读取持久化配置失败（%s）：%s", path, exc)
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        logger.warning("持久化配置不是合法 JSON（%s）：%s", path, exc)
        return {}
    if not isinstance(payload, dict):
        logger.warning("持久化配置结构异常（应为 JSON 对象）：%s", path)
        return {}
    return payload


def read_persisted_config(data_dir: Path | None = None) -> dict[str, object]:
    """读取 ``DATA_DIR/config.json``（Magpie 插件写入的持久化配置）。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：解析后的 dict；文件不存在或内容异常时返回空 dict。
    """
    return _load_persisted_config(persisted_config_file(data_dir))


def _persisted_model_of(path: Path) -> str:
    """从一个持久化配置文件里取 ``default_model``；没有或无效时返回空字符串。"""
    value = _load_persisted_config(path).get(PERSISTED_MODEL_KEY)
    if isinstance(value, str):
        return value.strip()
    return ""


def read_persisted_model(data_dir: Path | None = None) -> str:
    """返回 Magpie 插件写入的默认模型 id；没有或无效时返回空字符串。

    按 :func:`persisted_config_files` 的顺序读：``<DATA_DIR>/config.json``
    → ``%APPDATA%\\personal-agent\\config.json``。**不看**环境变量：
    优先级（``DEFAULT_MODEL`` 优先）由 :func:`_resolve_persisted_model` 处理。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：去掉首尾空白的模型 id；都取不到时为 ``""``。
    """
    for path in persisted_config_files(data_dir):
        model = _persisted_model_of(path)
        if model:
            return model
    return ""


def _resolve_persisted_model(data_dir: Path) -> tuple[str, str]:
    """按规格 CLI v3 5.3 解析持久化默认模型及其来源。

    顺序：``DEFAULT_MODEL``（.env / 环境变量）→ ``<DATA_DIR>/config.json`` 的
    ``default_model``（Magpie 插件写入）→ ``%APPDATA%\\personal-agent\\config.json``
    （兜底，同样是插件写入的）→ 空字符串（调用方回退 ``AGENT_MODEL``）。

    参数：data_dir 为已解析的数据目录。
    返回：(模型 id, 来源)，来源为 ``env`` / ``config`` / ``config-appdata`` / ``""``。
    """
    env_model = _env_str("DEFAULT_MODEL", "")
    if env_model:
        return env_model, "env"
    candidates = persisted_config_files(data_dir)
    for index, path in enumerate(candidates):
        model = _persisted_model_of(path)
        if not model:
            continue
        source = "config" if index == 0 else "config-appdata"
        logger.info(
            "使用持久化默认模型（来自 %s，来源 %s）：%s", path, source, model
        )
        logger.debug(
            "持久化默认模型候选顺序：%s", " → ".join(str(item) for item in candidates)
        )
        return model, source
    return "", ""


# P2-5：不再保留模块级环境快照，运行期配置统一通过 get_settings() 读取，
# 避免导入时刻快照与后续环境变量变化不一致。上方 DEFAULT_* 仅作为默认值常量保留。


@dataclass(frozen=True)
class Settings:
    """一次配置读取的不可变快照。"""

    api_key: str
    base_url: str
    model: str
    temperature: float
    max_tokens: int
    history_limit: int
    tool_call_limit: int
    request_timeout: float
    log_level: str
    data_dir: Path
    # Magpie 网关配置；放在末尾并给出默认值，兼容既有位置构造调用。
    magpie_base_url: str = DEFAULT_MAGPIE_BASE_URL
    magpie_api_key: str = DEFAULT_MAGPIE_API_KEY
    default_model: str = ""
    magpie_caller_id: str = DEFAULT_MAGPIE_CALLER_ID
    # G3：持久化默认模型的来源（``env`` = .env/环境变量，``config`` = data/config.json，
    # 空字符串 = 没有持久化模型）。仅供展示与排查，不影响解析结果。
    default_model_source: str = ""
    # 阶段 I-B：权限模式与受控 shell 默认值（readonly / ask / auto）。
    permission_mode: str = DEFAULT_PERMISSION_MODE
    shell_timeout: float = DEFAULT_SHELL_TIMEOUT
    shell_max_output_chars: int = DEFAULT_SHELL_MAX_OUTPUT_CHARS
    # 阶段 II：MCP 客户端开关（配置文件路径见 :attr:`mcp_config_file`）。
    mcp_enabled: bool = False
    # 上下文窗口上限（token）：``None`` 表示未知上限（规格 UI-replica-v3 9.3）。
    context_window: int | None = DEFAULT_CONTEXT_WINDOW
    # W2-B：推理档位（空串 = 未知）与是否展示推理内容。
    thinking_level: str = DEFAULT_THINKING_LEVEL
    show_thinking: bool = DEFAULT_SHOW_THINKING
    # W4 阶段 V：后台任务并发上限 / 超时、桌面通知开关。
    bg_max_tasks: int = DEFAULT_BG_MAX_TASKS
    bg_timeout: float = DEFAULT_BG_TIMEOUT
    notify_desktop: bool = DEFAULT_NOTIFY_DESKTOP
    # W4 阶段 V：历史文件覆盖（多会话）。``None`` = DATA_DIR/history.json。
    session_history_file: Path | None = None
    # 任务级预算：单任务跨轮自动续跑允许的总工具调用量与总时长（秒）。
    # task_tool_budget 是「TASK_TOOL_BUDGET 与 TASK_TOOL_ROUNDS × TOOL_CALL_LIMIT
    # 取小」后的生效值（runtime 直接读它，无需再感知轮数）。
    task_tool_budget: int = DEFAULT_TASK_TOOL_BUDGET
    task_tool_rounds: int = DEFAULT_TASK_TOOL_ROUNDS
    task_timeout: float = DEFAULT_TASK_TIMEOUT
    # P3-3：候选模型链（MODEL_FALLBACKS，逗号分隔，去空去重；可为空）。
    model_fallbacks: tuple[str, ...] = ()
    # H6：自愈备用模型（FALLBACK_MODELS，逗号分隔；空 = 不自动切换）。
    fallback_models: tuple[str, ...] = ()
    # P4-1：历史压缩预算（估算 token；<=0 关闭）与保留最近原文条数。
    history_token_budget: int = DEFAULT_HISTORY_TOKEN_BUDGET
    history_keep_recent: int = DEFAULT_HISTORY_KEEP_RECENT
    # P4-5：语音转写配置（OpenAI 兼容 /v1/audio/transcriptions 上游）。
    transcribe_base_url: str = ""
    transcribe_api_key: str = ""
    transcribe_model: str = DEFAULT_TRANSCRIBE_MODEL
    transcribe_timeout: float = DEFAULT_TRANSCRIBE_TIMEOUT
    transcribe_max_bytes: int = DEFAULT_TRANSCRIBE_MAX_BYTES
    # 阶段 C′ M1：每轮结束后的自动事实提炼配置。
    memory_autoextract_enabled: bool = DEFAULT_MEMORY_AUTOEXTRACT_ENABLED
    memory_autoextract_min_turns: int = DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS
    memory_autoextract_max_facts: int = DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS
    # 本地自动化（早报 / 监控巡检 / 网关巡检）配置。
    automation_enabled: bool = DEFAULT_AUTOMATION_ENABLED
    automation_tick_seconds: float = float(DEFAULT_AUTOMATION_TICK_SECONDS)
    briefing_cron: str = DEFAULT_BRIEFING_CRON
    watch_check_cron: str = DEFAULT_WATCH_CHECK_CRON
    gateway_check_cron: str = DEFAULT_GATEWAY_CHECK_CRON
    # M7：外部日历 ICS 订阅与同步周期。
    calendar_ics_urls: tuple[str, ...] = ()
    calendar_sync_cron: str = DEFAULT_CALENDAR_SYNC_CRON
    # M10：跟进提醒窗口（N 天）与周期。
    followup_days: int = DEFAULT_FOLLOWUP_DAYS
    followup_cron: str = DEFAULT_FOLLOWUP_CRON
    # S5：显式出站代理（空字符串 = 直连；不读系统代理变量）。
    outbound_proxy: str = DEFAULT_OUTBOUND_PROXY
    # F12：发信撤回窗口（秒）；0 = 立即发送。
    mail_send_delay_seconds: float = DEFAULT_MAIL_SEND_DELAY_SECONDS
    # F13：文件历史配额（保留轮数 / 总字节 / 单文件备份上限）。
    file_history_max_turns: int = FILE_HISTORY_MAX_TURNS
    file_history_max_bytes: int = FILE_HISTORY_MAX_BYTES
    file_history_max_file_bytes: int = FILE_HISTORY_MAX_FILE_BYTES
    # L7：本地用量上限（token）；None 表示不限。
    usage_daily_limit: int | None = None
    usage_monthly_limit: int | None = None

    @property
    def persisted_config_file(self) -> Path:
        """Magpie 插件写入的持久化配置文件（``data/config.json``）。"""
        return self.data_dir / PERSISTED_CONFIG_FILENAME

    @property
    def mcp_config_file(self) -> Path:
        """MCP server 声明文件（``<data_dir>/mcp.json``）。"""
        return self.data_dir / MCP_CONFIG_FILENAME

    @property
    def preferences_file(self) -> Path:
        """偏好文件路径。"""
        return self.data_dir / "preferences.json"

    @property
    def todos_file(self) -> Path:
        """待办文件路径。"""
        return self.data_dir / "todos.json"

    @property
    def history_file(self) -> Path:
        """对话历史文件路径。

        多会话（W4 阶段 V）切换时由 ``HISTORY_FILE`` 覆盖为
        ``DATA_DIR/sessions/<id>/history.json``；未设置时仍是
        ``DATA_DIR/history.json``（默认会话行为不变）。
        """
        if self.session_history_file is not None:
            return self.session_history_file
        return self.data_dir / "history.json"

    @property
    def log_file(self) -> Path:
        """日志文件路径。"""
        return self.data_dir / "agent.log"

    @property
    def daemon_log_file(self) -> Path:
        """daemon 进程日志路径（与 CLI 的 agent.log 分开，避免多进程轮转冲突）。"""
        return self.data_dir / "daemon.log"

    @property
    def is_configured(self) -> bool:
        """是否具备可发起请求的网关配置（P2-4）。

        判定规则：``base_url`` 与 ``api_key`` 齐备即可，不再要求模型名——
        模型解析推迟到首轮对话（参见 :func:`agent.provider.resolve_model`）。

        参数：无。
        返回：Magpie 网关就绪、或 OpenAI 兼容连接就绪时返回 True。
        """
        if self.magpie_base_url and self.magpie_api_key:
            return True
        return bool(self.base_url and self.api_key)


def get_settings() -> Settings:
    """读取当前环境变量并返回配置快照。

    每次调用都重新读取环境变量，便于测试时通过 ``DATA_DIR`` 等变量切换目录。

    持久化默认模型的优先级（规格 CLI v3 5.3）：``DEFAULT_MODEL``（.env 或环境变量）
    → ``data/config.json`` 的 ``default_model``（Magpie 插件写入）→ 空字符串，
    由调用方回退到 ``AGENT_MODEL``。
    """
    ensure_app_files()
    data_dir = _resolve_data_dir(_env_str("DATA_DIR", str(default_data_dir())))
    default_model, model_source = _resolve_persisted_model(data_dir)
    history_keep_recent = _env_int(
        "HISTORY_KEEP_RECENT", DEFAULT_HISTORY_KEEP_RECENT
    )
    if history_keep_recent < 0:
        history_keep_recent = DEFAULT_HISTORY_KEEP_RECENT
    transcribe_max_bytes = _env_int(
        "TRANSCRIBE_MAX_BYTES", DEFAULT_TRANSCRIBE_MAX_BYTES
    )
    if transcribe_max_bytes <= 0:
        transcribe_max_bytes = DEFAULT_TRANSCRIBE_MAX_BYTES
    transcribe_timeout = _env_float(
        "TRANSCRIBE_TIMEOUT", DEFAULT_TRANSCRIBE_TIMEOUT
    )
    if transcribe_timeout <= 0:
        transcribe_timeout = DEFAULT_TRANSCRIBE_TIMEOUT
    return Settings(
        api_key=resolve_secret(_env_str("OPENAI_API_KEY", "")),
        base_url=_env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL),
        model=_env_str("AGENT_MODEL", DEFAULT_MODEL),
        temperature=_env_float("AGENT_TEMPERATURE", DEFAULT_TEMPERATURE),
        max_tokens=_env_int("AGENT_MAX_TOKENS", DEFAULT_MAX_TOKENS),
        history_limit=_env_int("HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT),
        history_token_budget=_env_int(
            "HISTORY_TOKEN_BUDGET", DEFAULT_HISTORY_TOKEN_BUDGET
        ),
        history_keep_recent=history_keep_recent,
        tool_call_limit=_env_int("TOOL_CALL_LIMIT", DEFAULT_TOOL_CALL_LIMIT),
        request_timeout=_env_float("REQUEST_TIMEOUT", DEFAULT_REQUEST_TIMEOUT),
        log_level=_env_str("LOG_LEVEL", DEFAULT_LOG_LEVEL),
        data_dir=data_dir,
        magpie_base_url=_env_str("MAGPIE_BASE_URL", DEFAULT_MAGPIE_BASE_URL),
        magpie_api_key=resolve_secret(
            _env_str("MAGPIE_API_KEY", DEFAULT_MAGPIE_API_KEY)
        ),
        default_model=default_model,
        magpie_caller_id=_env_str("MAGPIE_CALLER_ID", DEFAULT_MAGPIE_CALLER_ID),
        default_model_source=model_source,
        permission_mode=get_permission_mode(),
        shell_timeout=get_shell_timeout(),
        shell_max_output_chars=get_shell_max_output_chars(),
        mcp_enabled=mcp_enabled(data_dir),
        context_window=get_context_window(),
        thinking_level=get_thinking_level(),
        show_thinking=get_show_thinking(),
        bg_max_tasks=get_bg_max_tasks(),
        bg_timeout=get_bg_timeout(),
        notify_desktop=get_notify_desktop(),
        session_history_file=get_session_history_file(),
        task_tool_budget=_env_int("TASK_TOOL_BUDGET", DEFAULT_TASK_TOOL_BUDGET),
        task_timeout=_env_float("TASK_TIMEOUT", DEFAULT_TASK_TIMEOUT),
        model_fallbacks=_env_csv("MODEL_FALLBACKS"),
        fallback_models=_env_csv("FALLBACK_MODELS"),
        transcribe_base_url=_env_str("TRANSCRIBE_BASE_URL", ""),
        transcribe_api_key=resolve_secret(_env_str("TRANSCRIBE_API_KEY", "")),
        transcribe_model=_env_str(
            "TRANSCRIBE_MODEL", DEFAULT_TRANSCRIBE_MODEL
        )
        or DEFAULT_TRANSCRIBE_MODEL,
        transcribe_timeout=transcribe_timeout,
        transcribe_max_bytes=transcribe_max_bytes,
        memory_autoextract_enabled=get_memory_autoextract_enabled(),
        memory_autoextract_min_turns=get_memory_autoextract_min_turns(),
        memory_autoextract_max_facts=get_memory_autoextract_max_facts(),
        automation_enabled=get_automation_enabled(),
        automation_tick_seconds=get_automation_tick_seconds(),
        briefing_cron=get_briefing_cron(),
        watch_check_cron=get_watch_check_cron(),
        gateway_check_cron=get_gateway_check_cron(),
        calendar_ics_urls=get_calendar_ics_urls(),
        calendar_sync_cron=get_calendar_sync_cron(),
        followup_days=get_followup_days(),
        followup_cron=get_followup_cron(),
        outbound_proxy=get_outbound_proxy(),
        mail_send_delay_seconds=get_mail_send_delay_seconds(),
        file_history_max_turns=get_file_history_max_turns(),
        file_history_max_bytes=get_file_history_max_bytes(),
        file_history_max_file_bytes=get_file_history_max_file_bytes(),
        usage_daily_limit=get_usage_daily_limit(),
        usage_monthly_limit=get_usage_monthly_limit(),
    )


def is_configured() -> bool:
    """入口判断的模块级便捷封装（P2-4），供 CLI 直接调用。

    参数：无。
    返回：当前配置快照的 :attr:`Settings.is_configured`。
    """
    return get_settings().is_configured
