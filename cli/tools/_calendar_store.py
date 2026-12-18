"""日历存储与时间辅助（calendar_tools 拆分）。"""
from __future__ import annotations

import email
import logging
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from agent import config as agent_config
from agent.memory.paths import data_dir, now_iso, read_json, write_json_atomic

from . import fail, ok, validate_params

logger = logging.getLogger("tools.calendar_tools")

CALENDAR_FILENAME = "calendar.json"
EXTERNAL_EVENTS_FILENAME = "external_events.json"
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 500
DEFAULT_WINDOW_MINUTES = 30
MAX_WINDOW_MINUTES = 10080  # 7 天
DEFAULT_LIST_DAYS = 7

_ID_PATTERN = re.compile(r"^evt_(\d+)$")


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------
def _calendar_path() -> Path:
    """返回日历数据文件路径：``DATA_DIR/calendar.json``。"""
    return data_dir() / CALENDAR_FILENAME


def _load_events() -> list[dict[str, Any]]:
    """读取事件列表；文件缺失 / 结构异常时返回空列表。"""
    raw = read_json(_calendar_path(), {"events": []})
    if isinstance(raw, dict):
        events = raw.get("events")
    elif isinstance(raw, list):
        # 兼容旧格式（顶层直接是数组）。
        events = raw
    else:
        events = None
    if not isinstance(events, list):
        return []
    return [item for item in events if isinstance(item, dict)]


def _save_events(events: list[dict[str, Any]]) -> None:
    """整体原子写回 ``{"events": [...]}``（失败只记日志，不抛异常）。"""
    write_json_atomic(_calendar_path(), {"events": events})


def _external_events_path(root: str | Path | None = None) -> Path:
    """外部日历事件文件：``DATA_DIR/external_events.json``（不写 calendar.json）。"""
    base = Path(root) if root is not None else data_dir()
    return base / EXTERNAL_EVENTS_FILENAME


def _load_external_events(root: str | Path | None = None) -> list[dict[str, Any]]:
    """读取外部只读日历事件（来源标记为 external）。"""
    raw = read_json(_external_events_path(root), {"events": []})
    if isinstance(raw, dict):
        events = raw.get("events")
    elif isinstance(raw, list):
        events = raw
    else:
        events = None
    if not isinstance(events, list):
        return []
    result: list[dict[str, Any]] = []
    for item in events:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        entry["source"] = "external"
        result.append(entry)
    return result


def _save_external_events(
    events: list[dict[str, Any]],
    urls: list[str],
    root: str | Path | None = None,
) -> None:
    write_json_atomic(
        _external_events_path(root),
        {"events": events, "urls": urls, "synced_at": now_iso()},
    )


def _next_id(events: list[dict[str, Any]]) -> str:
    """生成下一个 ``evt_NNN`` id：取已有数字 id 的最大值 + 1。"""
    largest = 0
    for event in events:
        match = _ID_PATTERN.match(str(event.get("id") or ""))
        if match:
            largest = max(largest, int(match.group(1)))
    return f"evt_{largest + 1:03d}"


# ---------------------------------------------------------------------------
# 时间解析
# ---------------------------------------------------------------------------
def _now() -> datetime:
    """当前本地时间；单独抽出便于测试替换。"""
    return datetime.now()


def _parse_iso(value: str) -> tuple[datetime, bool]:
    """解析 ``YYYY-MM-DD`` 或 ISO 日期时间，返回 (本地 naive datetime, 是否仅日期)。

    带时区偏移的输入会换算成本地时间再去掉时区；格式非法抛 ``ValueError``。
    """
    text = value.strip()
    date_only = len(text) == 10 and text[4] == "-" and text[7] == "-"
    try:
        if date_only:
            return datetime.strptime(text, "%Y-%m-%d"), True
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"无法解析时间 {value!r}（应为 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM）") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed, False


def _iso(moment: datetime) -> str:
    """统一存成秒级 ISO 字符串（不带时区）。"""
    return moment.isoformat(timespec="seconds")


def _day_start(moment: datetime) -> datetime:
    """当天 00:00:00。"""
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _day_end(moment: datetime) -> datetime:
    """当天 23:59:59。"""
    return moment.replace(hour=23, minute=59, second=59, microsecond=0)


def _event_time(event: dict[str, Any], key: str = "start") -> datetime | None:
    """解析事件里的时间字段；缺失或非法返回 ``None``。"""
    raw = event.get(key)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _parse_iso(raw)[0]
    except ValueError:
        return None


def _coerce_int(value: Any, default: int) -> int:
    """把参数里的整数（或纯数字字符串）转成 int；其它类型回退默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("+").isdigit():
        return int(value.strip())
    return default


def _event_brief(event: dict[str, Any]) -> dict[str, Any]:
    """calendar_list 的返回字段（严格按规格，不带 note / created_at）。"""
    return {
        "id": str(event.get("id") or ""),
        "title": str(event.get("title") or ""),
        "start": str(event.get("start") or ""),
        "end": str(event.get("end") or ""),
        "all_day": bool(event.get("all_day", False)),
        "location": str(event.get("location") or ""),
    }


def _parse_bound(value: Any, key: str, *, upper: bool) -> datetime:
    """解析 list 的 from / to 边界；仅日期的 to 扩到当天 23:59:59。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空字符串")
    parsed, date_only = _parse_iso(value)
    if date_only and upper:
        parsed = _day_end(parsed)
    return parsed
