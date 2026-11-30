"""集中配置模块（规格 3.1.1 / 3.4.1）。

所有可调项均可通过环境变量覆盖，默认值统一在本模块维护；
其他模块只从本模块读取配置，不直接散落读取 ``os.environ``。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# 项目根目录：本文件位于 <root>/agent/config.py
PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 兼容常量：AGENT_MODEL 的历史缺省值（不是 CLI v2 的 DEFAULT_MODEL 环境变量）。
DEFAULT_MODEL = "gpt-4o-mini"

# Magpie 本地网关缺省配置（CLI v2 4.2）。
DEFAULT_MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_MAGPIE_API_KEY = "magpie-local-placeholder"
DEFAULT_HISTORY_LIMIT = 10
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_TEMPERATURE = 0.7
DEFAULT_MAX_TOKENS = 1024
DEFAULT_TOOL_CALL_LIMIT = 3
DEFAULT_LOG_LEVEL = "INFO"

# 缺少 Key 时入口打印的配置说明，集中在此避免多处硬编码。
CONFIG_HELP = """\
未检测到 OPENAI_API_KEY，程序无法调用模型。
请按以下步骤配置后重试：
  1. 在项目根目录复制 .env.example 为 .env；
  2. 在 .env 中填入 OPENAI_API_KEY（必填）；
  3. 如使用 OpenAI 兼容网关，可同时设置 OPENAI_BASE_URL；
  4. 可选：AGENT_MODEL、AGENT_TEMPERATURE、AGENT_MAX_TOKENS、
     DATA_DIR、HISTORY_LIMIT、TOOL_CALL_LIMIT、REQUEST_TIMEOUT、LOG_LEVEL。
程序已安全退出，不会发起任何模型请求。
"""


def _load_dotenv_safe() -> None:
    """尽量加载项目根目录的 .env。

    未安装 python-dotenv（例如仅做语法/干跑检查）时静默跳过，
    保证无第三方依赖时配置模块仍可导入。
    """
    try:
        from dotenv import load_dotenv  # pyright: ignore[reportMissingImports]
    except ImportError:  # 依赖尚未安装时不影响导入
        logger.warning("未安装 python-dotenv，已跳过 .env 加载")
        return
    try:
        load_dotenv(PROJECT_ROOT / ".env")
    except Exception as exc:  # .env 损坏或读取失败不应影响启动
        logger.warning("加载 .env 失败，已忽略：%s", exc)


_load_dotenv_safe()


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


def _resolve_data_dir(raw: str) -> Path:
    """解析数据目录：绝对路径原样使用，相对路径按当前工作目录解析。"""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else path.resolve()


# 模块级配置快照（导入时计算一次），便于按 ``config.OPENAI_BASE_URL`` 读取；
# 运行期需要最新值（例如测试中动态修改 DATA_DIR）时请使用 get_settings()。
OPENAI_API_KEY = _env_str("OPENAI_API_KEY", "")
OPENAI_BASE_URL = _env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL)
AGENT_MODEL = _env_str("AGENT_MODEL", DEFAULT_MODEL)
AGENT_TEMPERATURE = _env_float("AGENT_TEMPERATURE", DEFAULT_TEMPERATURE)
AGENT_MAX_TOKENS = _env_int("AGENT_MAX_TOKENS", DEFAULT_MAX_TOKENS)
HISTORY_LIMIT = _env_int("HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT)
TOOL_CALL_LIMIT = _env_int("TOOL_CALL_LIMIT", DEFAULT_TOOL_CALL_LIMIT)
REQUEST_TIMEOUT = _env_float("REQUEST_TIMEOUT", DEFAULT_REQUEST_TIMEOUT)
LOG_LEVEL = _env_str("LOG_LEVEL", DEFAULT_LOG_LEVEL)
DATA_DIR = _resolve_data_dir(_env_str("DATA_DIR", str(PROJECT_ROOT / "data")))

# Magpie 网关配置。DEFAULT_MODEL 环境变量暴露为 MAGPIE_DEFAULT_MODEL /
# Settings.default_model，避免覆盖上面的兼容常量 DEFAULT_MODEL。
MAGPIE_BASE_URL = _env_str("MAGPIE_BASE_URL", DEFAULT_MAGPIE_BASE_URL)
MAGPIE_API_KEY = _env_str("MAGPIE_API_KEY", DEFAULT_MAGPIE_API_KEY)
MAGPIE_DEFAULT_MODEL = _env_str("DEFAULT_MODEL", "")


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
        """对话历史文件路径。"""
        return self.data_dir / "history.json"

    @property
    def log_file(self) -> Path:
        """日志文件路径。"""
        return self.data_dir / "agent.log"

    @property
    def is_configured(self) -> bool:
        """是否已配置 API Key。"""
        return bool(self.api_key)


def get_settings() -> Settings:
    """读取当前环境变量并返回配置快照。

    每次调用都重新读取环境变量，便于测试时通过 ``DATA_DIR`` 等变量切换目录。
    """
    data_dir = _resolve_data_dir(_env_str("DATA_DIR", str(PROJECT_ROOT / "data")))
    return Settings(
        api_key=_env_str("OPENAI_API_KEY", ""),
        base_url=_env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL),
        model=_env_str("AGENT_MODEL", DEFAULT_MODEL),
        temperature=_env_float("AGENT_TEMPERATURE", DEFAULT_TEMPERATURE),
        max_tokens=_env_int("AGENT_MAX_TOKENS", DEFAULT_MAX_TOKENS),
        history_limit=_env_int("HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT),
        tool_call_limit=_env_int("TOOL_CALL_LIMIT", DEFAULT_TOOL_CALL_LIMIT),
        request_timeout=_env_float("REQUEST_TIMEOUT", DEFAULT_REQUEST_TIMEOUT),
        log_level=_env_str("LOG_LEVEL", DEFAULT_LOG_LEVEL),
        data_dir=data_dir,
        magpie_base_url=_env_str("MAGPIE_BASE_URL", DEFAULT_MAGPIE_BASE_URL),
        magpie_api_key=_env_str("MAGPIE_API_KEY", DEFAULT_MAGPIE_API_KEY),
        default_model=_env_str("DEFAULT_MODEL", ""),
    )