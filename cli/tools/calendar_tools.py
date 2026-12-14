"""本地日历工具（阶段 D′ D2）：新增 / 查询 / 今日 / 删除 / 到期提醒。

不依赖任何在线服务：数据保存在 ``DATA_DIR/calendar.json``，结构为::

    {"events": [
        {"id": "evt_001", "title": "...", "start": "2026-12-15T09:00:00",
         "end": "2026-12-15T10:00:00", "all_day": false, "location": "...",
         "note": "...", "created_at": "...", "reminded": false}
    ]}

读写统一走 :mod:`agent.memory.paths` 的 ``read_json`` / ``write_json_atomic``，
写入是临时文件 + 原子替换。时间一律按本地时间、不带时区存储。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent.memory.paths import data_dir, now_iso, read_json, write_json_atomic

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

CALENDAR_FILENAME = "calendar.json"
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


# ---------------------------------------------------------------------------
# 工具 1：calendar_add（mutating，低风险写）
# ---------------------------------------------------------------------------
def calendar_add(params: dict) -> dict:
    """新增一条日程并持久化到 ``DATA_DIR/calendar.json``。

    参数：params = {
        "title": str（必填）, "start": "YYYY-MM-DD" | "YYYY-MM-DDTHH:MM"（必填）,
        "end": str（可选）, "all_day": bool（可选，默认 false）,
        "location": str（可选）, "note": str（可选）,
    }
    - start 只给日期时按全天事件处理（all_day=true）；
    - end 缺省：全天事件到当天 23:59:59，否则 start + 1 小时；
    - 只给日期的 end 按当天 23:59:59 处理。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    title = checked.get("title")
    if not isinstance(title, str) or not title.strip():
        return fail("title 必须是非空字符串")
    title = title.strip()

    start_value = checked.get("start")
    if not isinstance(start_value, str) or not start_value.strip():
        return fail("start 必须是非空字符串")
    try:
        start_dt, start_date_only = _parse_iso(start_value)
    except ValueError as exc:
        return fail(str(exc))

    all_day_value = checked.get("all_day", False)
    if not isinstance(all_day_value, bool):
        return fail("all_day 必须是布尔值")
    # 规格：start 只有日期时一律按全天事件处理。
    all_day = True if start_date_only else all_day_value

    end_dt: datetime
    end_value = checked.get("end")
    if end_value is None or (isinstance(end_value, str) and not end_value.strip()):
        end_dt = _day_end(start_dt) if all_day else start_dt + timedelta(hours=1)
    else:
        if not isinstance(end_value, str):
            return fail("end 必须是字符串")
        try:
            end_parsed, end_date_only = _parse_iso(end_value)
        except ValueError as exc:
            return fail(str(exc))
        end_dt = _day_end(end_parsed) if end_date_only else end_parsed

    if end_dt < start_dt:
        return fail(
            f"end（{_iso(end_dt)}）不能早于 start（{_iso(start_dt)}）"
        )

    location = checked.get("location", "")
    note = checked.get("note", "")
    if not isinstance(location, str):
        return fail("location 必须是字符串")
    if not isinstance(note, str):
        return fail("note 必须是字符串")

    events = _load_events()
    event: dict[str, Any] = {
        "id": _next_id(events),
        "title": title,
        "start": _iso(start_dt),
        "end": _iso(end_dt),
        "all_day": all_day,
        "location": location.strip(),
        "note": note.strip(),
        "created_at": now_iso(),
        "reminded": False,
    }
    events.append(event)
    _save_events(events)
    return ok(event, f"已添加日程：{title}（{event['start']}）")


# ---------------------------------------------------------------------------
# 工具 2：calendar_list（只读）
# ---------------------------------------------------------------------------
def calendar_list(params: dict) -> dict:
    """按时间范围列出日程（按 start 升序）。

    参数：params = {
        "from": str（可选，默认今天 00:00）,
        "to": str（可选，默认 7 天后 00:00；仅日期时含当天）,
        "limit": int（可选，默认 50，最大 500）,
    }
    返回：data = {"from", "to", "count", "events": [{id,title,start,end,
          all_day,location}, ...]}；无法解析 start 的条目跳过并记日志。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    now = _now()
    default_from = _day_start(now)
    default_to = default_from + timedelta(days=DEFAULT_LIST_DAYS)
    from_value = checked.get("from")
    to_value = checked.get("to")
    try:
        range_from = (
            _parse_bound(from_value, "from", upper=False)
            if from_value is not None
            else default_from
        )
        range_to = (
            _parse_bound(to_value, "to", upper=True)
            if to_value is not None
            else default_to
        )
    except ValueError as exc:
        return fail(str(exc))
    if range_to < range_from:
        return fail("to 不能早于 from")

    limit = _coerce_int(checked.get("limit"), DEFAULT_LIST_LIMIT)
    limit = max(1, min(limit, MAX_LIST_LIMIT))

    matches: list[tuple[datetime, dict[str, Any]]] = []
    for event in _load_events():
        start_dt = _event_time(event, "start")
        if start_dt is None:
            logger.warning(
                "跳过无法解析 start 的日程：id=%s", event.get("id")
            )
            continue
        if start_dt < range_from or start_dt > range_to:
            continue
        matches.append((start_dt, _event_brief(event)))

    matches.sort(key=lambda item: (item[0], item[1]["id"]))
    events = [brief for _, brief in matches[:limit]]
    return ok(
        {
            "from": _iso(range_from),
            "to": _iso(range_to),
            "count": len(events),
            "events": events,
        },
        f"共找到 {len(events)} 条日程",
    )


# ---------------------------------------------------------------------------
# 工具 3：calendar_today（只读）
# ---------------------------------------------------------------------------
def calendar_today(params: dict) -> dict:
    """返回今天的日程与摘要（今天 00:00 至明天 00:00）。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"date", "count", "remaining", "summary", "events"}；
          summary 形如「现在是 HH:MM，今天还有 N 件」。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    now = _now()
    day_start = _day_start(now)
    day_end = day_start + timedelta(days=1)

    today_events: list[tuple[datetime, dict[str, Any], datetime]] = []
    for event in _load_events():
        start_dt = _event_time(event, "start")
        if start_dt is None:
            logger.warning("跳过无法解析 start 的日程：id=%s", event.get("id"))
            continue
        if not (day_start <= start_dt < day_end):
            continue
        end_dt = _event_time(event, "end") or start_dt
        today_events.append((start_dt, _event_brief(event), end_dt))

    today_events.sort(key=lambda item: (item[0], item[1]["id"]))
    remaining = sum(1 for _, _, end_dt in today_events if end_dt >= now)
    summary = f"现在是 {now.strftime('%H:%M')}，今天还有 {remaining} 件"
    return ok(
        {
            "date": day_start.strftime("%Y-%m-%d"),
            "count": len(today_events),
            "remaining": remaining,
            "summary": summary,
            "events": [brief for _, brief, _ in today_events],
        },
        summary,
    )


# ---------------------------------------------------------------------------
# 工具 4：calendar_remove（mutating，需确认）
# ---------------------------------------------------------------------------
def calendar_remove(params: dict) -> dict:
    """按 id 删除一条日程；id 不存在时返回可读错误。

    参数：params = {"id": str}。
    返回：成功时 data = {"id", "removed"}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    event_id = checked.get("id")
    if not isinstance(event_id, str) or not event_id.strip():
        return fail("id 必须是非空字符串")
    event_id = event_id.strip()

    events = _load_events()
    remaining: list[dict[str, Any]] = []
    removed: dict[str, Any] | None = None
    for event in events:
        if removed is None and str(event.get("id") or "") == event_id:
            removed = event
            continue
        remaining.append(event)
    if removed is None:
        return fail(f"未找到 id 为 {event_id} 的日程")

    _save_events(remaining)
    return ok(
        {"id": event_id, "removed": removed},
        f"已删除日程：{removed.get('title') or event_id}",
    )


# ---------------------------------------------------------------------------
# 工具 5：calendar_remind_due（只读）
# ---------------------------------------------------------------------------
def calendar_remind_due(params: dict) -> dict:
    """返回 ``now`` 起一个时间窗口内、尚未提醒的日程（供早报 / 定时任务）。

    参数：params = {
        "now": str（可选，默认当前时间，ISO 格式）,
        "window_minutes": int（可选，默认 30，最大 10080）,
    }
    返回：data = {"now", "window_minutes", "count", "events": [...]}。
    只读：不会修改 ``reminded`` 字段。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    now_value = checked.get("now")
    if now_value is None or (isinstance(now_value, str) and not now_value.strip()):
        now = _now()
    else:
        if not isinstance(now_value, str):
            return fail("now 必须是 ISO 格式的字符串")
        try:
            now = _parse_iso(now_value)[0]
        except ValueError as exc:
            return fail(str(exc))

    window_value = checked.get("window_minutes", DEFAULT_WINDOW_MINUTES)
    window_minutes = _coerce_int(window_value, -1)
    if window_minutes <= 0:
        return fail("window_minutes 必须是正整数")
    window_minutes = min(window_minutes, MAX_WINDOW_MINUTES)
    window_end = now + timedelta(minutes=window_minutes)

    due: list[tuple[datetime, dict[str, Any]]] = []
    for event in _load_events():
        if event.get("reminded") is True:
            continue
        start_dt = _event_time(event, "start")
        if start_dt is None:
            logger.warning("跳过无法解析 start 的日程：id=%s", event.get("id"))
            continue
        if start_dt < now or start_dt > window_end:
            continue
        due.append((start_dt, event))

    due.sort(key=lambda item: (item[0], str(item[1].get("id") or "")))
    events = [
        {
            **_event_brief(event),
            "note": str(event.get("note") or ""),
            "reminded": bool(event.get("reminded")),
        }
        for _, event in due
    ]
    return ok(
        {
            "now": _iso(now),
            "window_minutes": window_minutes,
            "count": len(events),
            "events": events,
        },
        f"{window_minutes} 分钟内有 {len(events)} 条日程待提醒",
    )


__all__ = [
    "CALENDAR_FILENAME",
    "calendar_add",
    "calendar_list",
    "calendar_remove",
    "calendar_remind_due",
    "calendar_today",
]
