"""持久化配置文件读取（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .config_constants import *  # noqa: F401,F403
from .config_env import _env_str
from .config_getters import persisted_config_file, persisted_config_files

logger = logging.getLogger("agent.config")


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
