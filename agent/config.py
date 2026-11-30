"""集中配置模块（规格 3.1.1 / 3.4.1）。

所有可调项均可通过环境变量覆盖，默认值统一在本模块维护；
其他模块只从本模块读取配置，不直接散落读取 ``os.environ``。
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

APP_NAME = "personal-agent"

DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 兼容常量：AGENT_MODEL 的历史缺省值。
# 注意它与环境变量 DEFAULT_MODEL 同名但含义不同：
#   - 本常量 = AGENT_MODEL 的默认模型名；
#   - 环境变量 DEFAULT_MODEL = 网关模型 id（写入 Settings.default_model）。
# P3-9：配置命名统一为 DEFAULT_MODEL，不再保留 MAGPIE_DEFAULT_MODEL 别名。
DEFAULT_MODEL = "gpt-4o-mini"

# Magpie 本地网关缺省配置（CLI v2 4.2）。
DEFAULT_MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_MAGPIE_API_KEY = "magpie-local-placeholder"
# G1：调用方标识。Magpie 用量页按该标识归类本 Agent 的请求。
DEFAULT_MAGPIE_CALLER_ID = "personal-agent"
# 打包态首启生成的默认模型：Magpie 自带的 "永不卡住" 分组模型，
# 始终可用；用户可在 .env 里改成别的模型 id，或用 /model 临时切换。
DEFAULT_GATEWAY_MODEL = "group/never-stuck"
DEFAULT_HISTORY_LIMIT = 10
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_TEMPERATURE = 0.7
DEFAULT_MAX_TOKENS = 1024
DEFAULT_TOOL_CALL_LIMIT = 3
DEFAULT_LOG_LEVEL = "INFO"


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
    返回：应用数据目录路径（非 Windows 回退到 ``~/.local/share/personal-agent``）。
    """
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / APP_NAME
    return Path.home() / ".local" / "share" / APP_NAME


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
    """返回首启生成的默认 .env 内容（取值来自本模块常量，不硬编码版本）。"""
    return "\n".join(
        [
            "# personal-agent 自动生成的默认配置，可直接修改后重启生效。",
            "# Magpie 本机网关地址（HTTP 明文）。",
            f"MAGPIE_BASE_URL={DEFAULT_MAGPIE_BASE_URL}",
            "# 本机网关占位密钥（本机网关不校验）。",
            f"MAGPIE_API_KEY={DEFAULT_MAGPIE_API_KEY}",
            "# 调用方标识，Magpie 用量页按它归类统计。",
            f"MAGPIE_CALLER_ID={DEFAULT_MAGPIE_CALLER_ID}",
            "# 默认模型（网关模型 id），可用 /model 临时切换。",
            f"DEFAULT_MODEL={DEFAULT_GATEWAY_MODEL}",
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


# 项目根目录：开发态为源码仓库根；打包态为应用数据目录，
# 这样首启提示、.env 位置与数据目录都落在可写位置。
PROJECT_ROOT = (
    Path(__file__).resolve().parent.parent
    if not is_frozen()
    else app_data_dir()
)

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


def _resolve_data_dir(raw: str) -> Path:
    """解析数据目录：绝对路径原样使用，相对路径按当前工作目录解析。"""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else path.resolve()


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
    """
    ensure_app_files()
    data_dir = _resolve_data_dir(_env_str("DATA_DIR", str(default_data_dir())))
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
        magpie_caller_id=_env_str("MAGPIE_CALLER_ID", DEFAULT_MAGPIE_CALLER_ID),
    )


def is_configured() -> bool:
    """入口判断的模块级便捷封装（P2-4），供 CLI 直接调用。

    参数：无。
    返回：当前配置快照的 :attr:`Settings.is_configured`。
    """
    return get_settings().is_configured
