"""配置模块的环境变量读取小工具（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger("agent.config")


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
