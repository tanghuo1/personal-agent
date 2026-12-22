"""F2：每日早报预置任务（设置页开关 + 时间）。

开启时在 ``schedules`` 表创建一条 ``source='preset:briefing'``、
``created_by='user'`` 的定时任务；提示词固定为调用 ``daily_briefing`` 并按
「有事才说」（今日无事）输出。关闭即删除该任务；重复开启 / 调整时间都只
更新同一条记录（幂等）。关闭后保留用户选择的时间（``briefing-preset.json``）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from .schedule import CREATED_BY_USER, ScheduleStore

logger = logging.getLogger(__name__)

PRESET_SOURCE = "preset:briefing"
PRESET_NAME = "每日早报"
PRESET_SESSION_ID = "daily-briefing"
DEFAULT_TIME = "08:00"
#: C2 之前的预置提示词（迁移时用于识别老任务，用户自己改过的提示词不动）。
_LEGACY_PRESET_PROMPTS = (
    (
        "请调用 daily_briefing 工具生成今天的早报，并按「有事才说」的规则回复：\n"
        "- 如果今天没有任何待办、日程或未读邮件，只回复：今日无事\n"
        "- 否则用简洁的中文说明今天需要关注的事（待办、日程、未读邮件）。\n"
        "不要编造信息。"
    ),
)
PRESET_PROMPT = (
    "请调用 daily_briefing 工具生成今天的早报，并按「有事才说」的规则回复：\n"
    "- 如果早报里有「等你批准的」待批准操作，不得回复今日无事，要提醒用户去批准；\n"
    "- 如果今天没有任何待办、日程、未读邮件，且没有待批准操作，只回复：今日无事\n"
    "- 否则用简洁的中文说明今天需要关注的事（待办、日程、未读邮件、待批准操作、昨天 agent 做了什么）。\n"
    "不要编造信息。"
)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# 判定「今日无事」：忽略空白与常见标点/ Markdown 装饰后以「今日无事」开头。
_CLEAN_RE = re.compile(r"[\s`*_#>\-。.!！?？:：,，\"'“”‘’]+")
_LOCK = threading.RLock()


def normalize_time(value: object) -> str:
    """把 ``HH:MM`` 规范成两位数小时/分钟；非法抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("time 必须是 HH:MM 格式")
    match = _TIME_RE.fullmatch(value.strip())
    if not match:
        raise ValueError("time 必须是 HH:MM 格式")
    return f"{match.group(1)}:{match.group(2)}"


def time_to_cron(time_text: str) -> str:
    """``HH:MM`` → 每天该时刻的 5 段 cron 表达式。"""
    normalized = normalize_time(time_text)
    hour, minute = normalized.split(":", 1)
    return f"{int(minute)} {int(hour)} * * *"


def cron_to_time(cron: str) -> str | None:
    """从固定时刻的每日 cron 反推 ``HH:MM``；无法表示为单一时刻返回 None。"""
    parts = str(cron or "").split()
    if len(parts) != 5:
        return None
    if parts[2:] != ["*", "*", "*"]:
        return None
    try:
        minute = int(parts[0])
        hour = int(parts[1])
    except ValueError:
        return None
    if not (0 <= minute <= 59 and 0 <= hour <= 23):
        return None
    return f"{hour:02d}:{minute:02d}"


def is_briefing_quiet(text: object) -> bool:
    """早报回复是否判定为「今日无事」。"""
    cleaned = _CLEAN_RE.sub("", str(text or ""))
    return cleaned.startswith("今日无事") or cleaned.startswith("今天无事")


def _state_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "briefing-preset.json"


def _load_stored_time(data_dir: str | Path) -> str:
    try:
        raw = json.loads(_state_path(data_dir).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return normalize_time(raw.get("time"))
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_TIME


def _save_stored_time(data_dir: str | Path, time_text: str) -> None:
    path = _state_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps({"time": time_text}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError as exc:  # 状态文件失败不应阻断任务创建/删除
        logger.warning("保存每日早报设置失败（已忽略）：%s", exc)


def get_briefing_preset(
    data_dir: str | Path, schedules: ScheduleStore
) -> dict[str, Any]:
    """读取当前设置：以预置任务是否存在/启用为准，时间优先取任务 cron。"""
    with _LOCK:
        rows = schedules.list_by_source(PRESET_SOURCE)
        existing = rows[0] if rows else None
        stored_time = _load_stored_time(data_dir)
        if existing is not None:
            time_text = cron_to_time(existing["cron"]) or stored_time
            enabled = bool(existing["enabled"])
        else:
            time_text = stored_time
            enabled = False
        return {
            "enabled": enabled,
            "time": time_text,
            "schedule": existing,
        }


def set_briefing_preset(
    data_dir: str | Path,
    schedules: ScheduleStore,
    *,
    enabled: bool,
    time: str | None = None,
) -> dict[str, Any]:
    """开启/关闭早报预置任务；开启与修改时间幂等，关闭即删任务。"""
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    with _LOCK:
        rows = schedules.list_by_source(PRESET_SOURCE)
        existing = rows[0] if rows else None
        if time is not None:
            chosen_time = normalize_time(time)
        elif existing is not None:
            chosen_time = cron_to_time(existing["cron"]) or _load_stored_time(data_dir)
        else:
            chosen_time = _load_stored_time(data_dir)
        _save_stored_time(data_dir, chosen_time)

        # 清理历史重复行，保证 source 唯一。
        for extra in rows[1:]:
            try:
                schedules.delete(extra["id"])
            except Exception:  # noqa: BLE001 - 清理失败不阻断主流程
                logger.warning("清理重复早报任务失败：%s", extra.get("id"))

        if not enabled:
            for row in rows:
                try:
                    schedules.delete(row["id"])
                except Exception:  # noqa: BLE001
                    logger.warning("删除早报任务失败：%s", row.get("id"))
            return {"enabled": False, "time": chosen_time, "schedule": None}

        cron = time_to_cron(chosen_time)
        if existing is None:
            row = schedules.create(
                PRESET_SESSION_ID,
                PRESET_PROMPT,
                cron,
                name=PRESET_NAME,
                created_by=CREATED_BY_USER,
                source=PRESET_SOURCE,
            )
        elif (
            not existing["enabled"]
            or existing["prompt"] != PRESET_PROMPT
            or existing["cron"] != cron
        ):
            row = schedules.update(
                existing["id"],
                enabled=True,
                prompt=PRESET_PROMPT,
                cron=cron,
            ) or existing
        else:
            row = existing
        return {"enabled": True, "time": chosen_time, "schedule": row}


def migrate_preset_prompts(schedules: ScheduleStore) -> int:
    """把仍是历史版本提示词的预置早报任务改成当前提示词（幂等）。

    只改 prompt，不动 enabled / cron / next_run_at；用户自己改过的提示词不动。
    返回更新的行数。
    """
    updated = 0
    with _LOCK:
        for row in schedules.list_by_source(PRESET_SOURCE):
            prompt = row.get("prompt")
            if prompt == PRESET_PROMPT or prompt not in _LEGACY_PRESET_PROMPTS:
                continue
            try:
                schedules.update(row["id"], prompt=PRESET_PROMPT)
                updated += 1
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余任务
                logger.warning("更新早报提示词失败（id=%s）：%s", row.get("id"), exc)
    return updated


__all__ = [
    "DEFAULT_TIME",
    "PRESET_NAME",
    "PRESET_PROMPT",
    "PRESET_SESSION_ID",
    "PRESET_SOURCE",
    "cron_to_time",
    "get_briefing_preset",
    "is_briefing_quiet",
    "migrate_preset_prompts",
    "normalize_time",
    "set_briefing_preset",
    "time_to_cron",
]
