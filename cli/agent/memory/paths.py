"""数据路径派生与底层 JSON 读写（规格 3.2.3）。

路径全部由 ``agent.config`` 的 ``DATA_DIR`` 派生，文件名保持不变：
``preferences.json`` / ``todos.json`` / ``history.json``。

底层 JSON 读写工具集中在这里，供各子模块复用，避免重复实现；
所有失败只记录日志并降级，不向调用方抛出未捕获异常。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config

logger = logging.getLogger(__name__)


def data_dir() -> Path:
    """数据目录。"""
    return config.get_settings().data_dir


def preferences_path() -> Path:
    """偏好文件路径。"""
    return config.get_settings().preferences_file


def todos_path() -> Path:
    """待办文件路径。"""
    return config.get_settings().todos_file


def history_path() -> Path:
    """对话历史文件路径。"""
    return config.get_settings().history_file


def log_path() -> Path:
    """日志文件路径。"""
    return config.get_settings().log_file


def now_iso() -> str:
    """本地时间的 ISO8601 字符串（秒级精度）。"""
    return datetime.now().isoformat(timespec="seconds")


def read_json(path: Path, default: Any) -> Any:
    """读取 JSON；文件缺失或损坏时返回 ``default`` 的深拷贝。"""
    try:
        if not path.exists():
            return copy.deepcopy(default)
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError:
        logger.warning("记忆文件 JSON 损坏，按默认值处理：%s", path)
        return copy.deepcopy(default)
    except OSError as exc:
        logger.warning("读取记忆文件失败（%s），按默认值处理：%s", exc, path)
        return copy.deepcopy(default)


def write_json_atomic(path: Path, data: Any) -> None:
    """原子写入：先写同目录临时文件，再替换目标文件。失败只记录日志。"""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        return
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("写入记忆文件失败（%s）：%s", path, exc)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass