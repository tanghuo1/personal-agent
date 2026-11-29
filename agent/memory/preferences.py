"""用户偏好读写（规格 3.2.3）。"""

from __future__ import annotations

import copy
import logging
from typing import Any

from .paths import preferences_path, read_json, write_json_atomic

logger = logging.getLogger(__name__)

DEFAULT_PREFERENCES: dict[str, Any] = {
    "name": "老大",
    "tone": "简洁直接，像私人助理一样回应",
    "extra": {},
}


def load_preferences() -> dict:
    """加载偏好；文件不存在或损坏时返回默认偏好，并与默认值做浅合并。"""
    raw = read_json(preferences_path(), DEFAULT_PREFERENCES)
    if not isinstance(raw, dict):
        logger.warning("偏好文件结构异常，使用默认偏好")
        return copy.deepcopy(DEFAULT_PREFERENCES)
    merged = copy.deepcopy(DEFAULT_PREFERENCES)
    merged.update(raw)
    if not isinstance(merged.get("extra"), dict):
        merged["extra"] = {}
    logger.info("读取偏好：name=%s", merged.get("name"))
    return merged


def save_preferences(prefs: dict) -> None:
    """原子保存偏好。"""
    if not isinstance(prefs, dict):
        logger.warning("偏好必须为 dict，已忽略本次保存")
        return
    write_json_atomic(preferences_path(), prefs)
    logger.info("保存偏好：name=%s", prefs.get("name"))