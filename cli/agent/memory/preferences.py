"""用户偏好读写（规格 3.2.3 / CLI v2 5.4）。"""

from __future__ import annotations

import copy
import logging
from typing import Any

from .paths import preferences_path, read_json, write_json_atomic

logger = logging.getLogger(__name__)

# 默认偏好：CLI v2 5.4 的随和陪伴人设。
# ``persona`` 固定标识 companion；tone / reply_length / structure 注入系统提示；
# extra 保留自定义扩展字段。
DEFAULT_PREFERENCES: dict[str, Any] = {
    "name": "老大",
    "persona": "companion",
    "tone": "简洁直接，像私人助理一样回应",
    "reply_length": "concise",
    "structure": "conclusion-first",
    "extra": {},
    "parkUnconfirmedActions": True,
}


def load_preferences() -> dict:
    """加载偏好；文件不存在或损坏时返回默认偏好，并与默认值做浅合并。

    旧版偏好文件缺少 persona / reply_length / structure 时按默认值补齐，
    已有取值一律保留，不被默认值覆盖。
    """
    raw = read_json(preferences_path(), DEFAULT_PREFERENCES)
    if not isinstance(raw, dict):
        logger.warning("偏好文件结构异常，使用默认偏好")
        return copy.deepcopy(DEFAULT_PREFERENCES)
    merged = copy.deepcopy(DEFAULT_PREFERENCES)
    merged.update(raw)
    # 显式写成 null 的字段按缺省处理，其余已有取值保持不变。
    for key, default in DEFAULT_PREFERENCES.items():
        if merged.get(key) is None and default is not None:
            merged[key] = copy.deepcopy(default)
    if not isinstance(merged.get("extra"), dict):
        merged["extra"] = {}
    logger.info(
        "读取偏好：name=%s persona=%s reply_length=%s structure=%s",
        merged.get("name"),
        merged.get("persona"),
        merged.get("reply_length"),
        merged.get("structure"),
    )
    return merged


def save_preferences(prefs: dict) -> None:
    """原子保存偏好。

    只保存调用方给出的字段（``extra`` 非字典时按空字典处理）：
    缺省字段由 :func:`load_preferences` 在读取时补齐，
    不把默认值写回用户文件，避免默认值变化时污染已有偏好。
    """
    if not isinstance(prefs, dict):
        logger.warning("偏好必须为 dict，已忽略本次保存")
        return
    payload = dict(prefs)
    if not isinstance(payload.get("extra"), dict):
        payload["extra"] = {}
    write_json_atomic(preferences_path(), payload)
    logger.info("保存偏好：name=%s", payload.get("name"))
