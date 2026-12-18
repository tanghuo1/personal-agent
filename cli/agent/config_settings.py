"""配置快照 dataclass（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config_constants import *  # noqa: F401,F403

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
