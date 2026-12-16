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

import email
import logging
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from agent import config as agent_config
from agent.memory.paths import data_dir, now_iso, read_json, write_json_atomic

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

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
    rrule_value = checked.get("rrule", "")
    if rrule_value is None:
        rrule_value = ""
    if not isinstance(rrule_value, str):
        return fail("rrule 必须是 RFC 5545 字符串")
    rrule = rrule_value.strip()

    events = _load_events()
    event: dict[str, Any] = {
        "id": _next_id(events),
        "title": title,
        "start": _iso(start_dt),
        "end": _iso(end_dt),
        "all_day": all_day,
        "location": location.strip(),
        "note": note.strip(),
        "rrule": rrule,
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

    for event in _load_external_events():
        start_dt = _event_time(event, "start")
        if start_dt is None:
            continue
        if start_dt < range_from or start_dt > range_to:
            continue
        brief = _event_brief(event)
        brief["source"] = "external"
        matches.append((start_dt, brief))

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


# ---------------------------------------------------------------------------
# M6：ICS 导入 / 导出（支持 RRULE 展开与 TZID / UTC 时间）
# ---------------------------------------------------------------------------
_TZID_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "ETC/UTC": 0,
    "ASIA/SHANGHAI": 8,
    "ASIA/CHONGQING": 8,
    "ASIA/HARBIN": 8,
    "ASIA/HONG_KONG": 8,
    "ASIA/TAIPEI": 8,
    "ASIA/SINGAPORE": 8,
    "ASIA/TOKYO": 9,
    "ASIA/SEOUL": 9,
    "EUROPE/LONDON": 0,
    "EUROPE/PARIS": 1,
    "EUROPE/BERLIN": 1,
    "AMERICA/NEW_YORK": -5,
    "AMERICA/LOS_ANGELES": -8,
}


def _resolve_tzid(tzid: str):
    """解析 TZID 为 tzinfo；zoneinfo 缺数据时回退常见时区偏移表。"""
    name = str(tzid or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - Windows 可能缺 tzdata，回退固定偏移
        pass
    match = re.match(
        r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$", name.upper()
    )
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3) or 0)
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    offset = _TZID_OFFSETS.get(name.upper())
    if offset is not None:
        return timezone(timedelta(hours=offset))
    return None


def _unfold_ics(text: str) -> list[str]:
    """展开 ICS 折行（CRLF/LF 后跟空格或 Tab 表示续行）。"""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def _split_ics_head(head: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in head:
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == ";" and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _parse_ics_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """解析单行 ICS 属性为 (NAME, params, value)。"""
    colon = -1
    in_quotes = False
    for index, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon = index
            break
    if colon < 0:
        return None
    head = line[:colon]
    value = line[colon + 1 :]
    parts = _split_ics_head(head)
    if not parts or not parts[0].strip():
        return None
    name = parts[0].strip().upper()
    if "." in name:
        name = name.rsplit(".", 1)[1]
    params: dict[str, str] = {}
    for token in parts[1:]:
        key, sep, val = token.partition("=")
        if sep:
            params[key.strip().upper()] = val.strip().strip('"')
    return name, params, value


def _unescape_ics_text(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token in ("n", "N"):
            return "\n"
        return token

    return re.sub(r"\\([\\,;nN])", replace, value)


def _escape_ics_text(value: str) -> str:
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _parse_ics_datetime(
    value: str, params: dict[str, str]
) -> tuple[datetime, bool] | None:
    """解析 ICS 时间，返回 (本地 naive datetime, 是否全天)。"""
    text = str(value or "").strip()
    if not text:
        return None
    is_date = params.get("VALUE", "").upper() == "DATE" or (
        len(text) == 8 and "T" not in text.upper()
    )
    if is_date:
        try:
            return datetime.strptime(text[:8], "%Y%m%d"), True
        except ValueError:
            return None
    is_utc = text.upper().endswith("Z")
    core = text[:-1] if is_utc else text
    try:
        if len(core) == 15:
            naive = datetime.strptime(core, "%Y%m%dT%H%M%S")
        elif len(core) == 13:
            naive = datetime.strptime(core, "%Y%m%dT%H%M")
        elif len(core) == 8:
            naive = datetime.strptime(core, "%Y%m%d")
        else:
            naive = datetime.fromisoformat(core)
    except ValueError:
        return None
    if is_utc:
        aware = naive.replace(tzinfo=timezone.utc)
        return aware.astimezone().replace(tzinfo=None), False
    tzid = params.get("TZID", "").strip()
    if tzid:
        tz = _resolve_tzid(tzid)
        if tz is not None:
            aware = naive.replace(tzinfo=tz)
            return aware.astimezone().replace(tzinfo=None), False
    return naive, False


def _parse_ics_events(text: str) -> list[dict[str, Any]]:
    """解析 ICS 文本中的所有 VEVENT 原始属性。"""
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in _unfold_ics(text):
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            current = {}
            continue
        if upper == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
            continue
        if current is None:
            continue
        prop = _parse_ics_property(stripped)
        if prop is None:
            continue
        name, params, value = prop
        if name in ("DTSTART", "DTEND", "SUMMARY", "LOCATION", "RRULE", "UID"):
            current[name] = (params, value)
    return events


def calendar_import_ics(path: Any) -> dict:
    """从 ICS 文件导入 VEVENT 到本地日历（按 UID 去重）。

    参数：path 为 ICS 文件路径（也接受 {"path": ...}）。
    返回：data = {"path", "imported", "skipped", "count"}。
    """
    if isinstance(path, dict):
        path = path.get("path")
    if isinstance(path, Path):
        path_text = str(path)
    elif isinstance(path, str) and path.strip():
        path_text = path.strip()
    else:
        return fail("path 必须是非空字符串")
    from .file_tools import _resolve_in_root

    target, error = _resolve_in_root(path_text)
    if target is None or error:
        return fail(error or "路径无效")
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return fail(f"读取 ICS 文件失败：{exc}")

    raw_events = _parse_ics_events(text)
    events = _load_events()
    existing_uids = {
        str(item.get("uid") or "").strip()
        for item in events
        if isinstance(item, dict) and str(item.get("uid") or "").strip()
    }
    imported = 0
    skipped = 0
    for item in raw_events:
        start_entry = item.get("DTSTART")
        if start_entry is None:
            skipped += 1
            continue
        parsed_start = _parse_ics_datetime(start_entry[1], start_entry[0])
        if parsed_start is None:
            skipped += 1
            continue
        start_dt, all_day = parsed_start
        uid_value = ""
        if "UID" in item:
            uid_value = _unescape_ics_text(item["UID"][1]).strip()
        if uid_value and uid_value in existing_uids:
            skipped += 1
            continue

        end_dt: datetime | None = None
        if "DTEND" in item:
            parsed_end = _parse_ics_datetime(item["DTEND"][1], item["DTEND"][0])
            if parsed_end is not None:
                end_dt, end_all_day = parsed_end
                if end_all_day:
                    end_dt = end_dt - timedelta(seconds=1)
                if not all_day and end_all_day:
                    end_dt = start_dt + timedelta(hours=1)
        if end_dt is None or end_dt < start_dt:
            if all_day:
                end_dt = start_dt.replace(hour=23, minute=59, second=59)
            else:
                end_dt = start_dt + timedelta(hours=1)

        title = "（无标题）"
        if "SUMMARY" in item:
            title = _unescape_ics_text(item["SUMMARY"][1]).strip() or title
        location = ""
        if "LOCATION" in item:
            location = _unescape_ics_text(item["LOCATION"][1]).strip()
        rrule = ""
        if "RRULE" in item:
            rrule = _unescape_ics_text(item["RRULE"][1]).strip()
            if rrule.upper().startswith("RRULE:"):
                rrule = rrule[6:].strip()

        event: dict[str, Any] = {
            "id": _next_id(events),
            "title": title,
            "start": _iso(start_dt),
            "end": _iso(end_dt),
            "all_day": all_day,
            "location": location,
            "note": "",
            "rrule": rrule,
            "uid": uid_value,
            "created_at": now_iso(),
            "reminded": False,
        }
        events.append(event)
        imported += 1
        if uid_value:
            existing_uids.add(uid_value)

    if imported:
        _save_events(events)
    return ok(
        {
            "path": path_text,
            "imported": imported,
            "skipped": skipped,
            "count": len(events),
        },
        f"已导入 {imported} 个事件（跳过 {skipped} 个）",
    )


def _format_ics_datetime(moment: datetime, all_day: bool) -> str:
    if all_day:
        return moment.strftime("%Y%m%d")
    return moment.strftime("%Y%m%dT%H%M%S")


def _format_ics_event(event: dict[str, Any], *, uid: str, start: datetime, end: datetime, all_day: bool) -> list[str]:
    lines = ["BEGIN:VEVENT", f"UID:{uid}"]
    if all_day:
        lines.append(f"DTSTART;VALUE=DATE:{_format_ics_datetime(start, True)}")
        end_date = (end + timedelta(seconds=1)).date()
        lines.append(f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}")
    else:
        lines.append(f"DTSTART:{_format_ics_datetime(start, False)}")
        lines.append(f"DTEND:{_format_ics_datetime(end, False)}")
    lines.append(f"SUMMARY:{_escape_ics_text(str(event.get('title') or ''))}")
    location = str(event.get("location") or "")
    if location:
        lines.append(f"LOCATION:{_escape_ics_text(location)}")
    lines.append("END:VEVENT")
    return lines


def calendar_export_ics(
    path: Any = None,
    from_: Any = None,
    to: Any = None,
    **kwargs: Any,
) -> dict:
    """把本地日程导出为 ICS 文件；带 rrule 的事件按 [from, to] 展开为多条 VEVENT。

    参数：path 为输出路径或参数字典（含 path / from / to）；from_/to 边界支持
          YYYY-MM-DD 或 ISO 时间（仅日期时含当天）。
    返回：data = {"path", "count", "text"}。
    """
    if isinstance(path, dict):
        params = path
        path = params.get("path")
        from_ = params.get("from", from_)
        to = params.get("to", to)
    if "from" in kwargs and from_ is None:
        from_ = kwargs["from"]
    if "to" in kwargs and to is None:
        to = kwargs["to"]
    if isinstance(path, Path):
        path_text = str(path)
    elif isinstance(path, str) and path.strip():
        path_text = path.strip()
    else:
        return fail("path 必须是非空字符串")
    from .file_tools import _resolve_in_root, _verify_write_parent
    from .path_safety import is_link_like

    target, error = _resolve_in_root(path_text)
    if target is None or error:
        return fail(error or "路径无效")

    from_dt: datetime | None = None
    to_dt: datetime | None = None
    try:
        if from_ is not None:
            from_dt = _parse_bound(from_, "from", upper=False)
        if to is not None:
            to_dt = _parse_bound(to, "to", upper=True)
    except ValueError as exc:
        return fail(str(exc))
    if from_dt is not None and to_dt is not None and to_dt < from_dt:
        return fail("to 不能早于 from")

    occurrences: list[tuple[dict[str, Any], datetime, datetime, bool, str]] = []
    for event in _load_events():
        start_dt = _event_time(event, "start")
        if start_dt is None:
            logger.warning("跳过无法解析 start 的日程：id=%s", event.get("id"))
            continue
        end_dt = _event_time(event, "end") or start_dt
        all_day = bool(event.get("all_day", False))
        base_uid = str(event.get("uid") or event.get("id") or "event")
        rrule_text = str(event.get("rrule") or "").strip()
        if rrule_text:
            try:
                from dateutil.rrule import rrulestr

                rule = rrulestr(rrule_text, dtstart=start_dt)
                window_from = from_dt if from_dt is not None else start_dt
                window_to = (
                    to_dt
                    if to_dt is not None
                    else window_from + timedelta(days=366)
                )
                times = rule.between(window_from, window_to, inc=True)
            except Exception as exc:  # noqa: BLE001 - 非法 RRULE 跳过该事件
                logger.warning("展开 RRULE 失败（id=%s）：%s", event.get("id"), exc)
                continue
            duration = end_dt - start_dt
            for index, occurrence in enumerate(times):
                if not isinstance(occurrence, datetime):
                    continue
                if occurrence.tzinfo is not None:
                    occurrence = occurrence.astimezone().replace(tzinfo=None)
                occurrences.append(
                    (
                        event,
                        occurrence,
                        occurrence + duration,
                        all_day,
                        f"{base_uid}-{index + 1}",
                    )
                )
            continue
        if from_dt is not None and start_dt < from_dt:
            continue
        if to_dt is not None and start_dt > to_dt:
            continue
        occurrences.append((event, start_dt, end_dt, all_day, base_uid))

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Personal Agent//Calendar//EN",
    ]
    for event, start, end, all_day, uid in occurrences:
        lines.extend(
            _format_ics_event(
                event, uid=uid, start=start, end=end, all_day=all_day
            )
        )
    lines.append("END:VCALENDAR")
    ics_text = "\r\n".join(lines) + "\r\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        parent_error = _verify_write_parent(target)
        if parent_error:
            return fail(parent_error)
        if is_link_like(target.parent):
            return fail("父目录在写入前被替换为符号链接或联接点（symlink/junction），拒绝写入")
        target.write_text(ics_text, encoding="utf-8")
    except OSError as exc:
        return fail(f"写入 ICS 文件失败：{exc}")
    return ok(
        {"path": path_text, "count": len(occurrences), "text": ics_text},
        f"已导出 {len(occurrences)} 个事件到 {path_text}",
    )


# ---------------------------------------------------------------------------
# M7：外部 ICS 日历同步 / 接受邮件邀请
# ---------------------------------------------------------------------------
EXTERNAL_FETCH_TIMEOUT = 10.0


def _fetch_ics_url(url: str, timeout: float = EXTERNAL_FETCH_TIMEOUT) -> str:
    """拉取一个 ICS 订阅地址的文本（测试可替换本函数）。

    出站走 httpx 并复用 ``web_tools._client_options``（``trust_env=False``，
    仅显式 ``OUTBOUND_PROXY`` 生效）；请求前逐跳经 ``outbound_policy`` 校验，
    拒绝本机/回环/私网地址。
    """
    from . import web_tools

    _status, body = web_tools._validated_get_bytes(
        url, timeout, headers={"User-Agent": "personal-agent/1.0"}
    )
    return body.decode("utf-8-sig", errors="replace")


def _ics_item_to_event(item: dict[str, Any]) -> dict[str, Any] | None:
    """把一个 ICS VEVENT 原始属性转成日历事件字段（不含 id）。"""
    start_entry = item.get("DTSTART")
    if start_entry is None:
        return None
    parsed_start = _parse_ics_datetime(start_entry[1], start_entry[0])
    if parsed_start is None:
        return None
    start_dt, all_day = parsed_start
    uid_value = ""
    if "UID" in item:
        uid_value = _unescape_ics_text(item["UID"][1]).strip()

    end_dt: datetime | None = None
    if "DTEND" in item:
        parsed_end = _parse_ics_datetime(item["DTEND"][1], item["DTEND"][0])
        if parsed_end is not None:
            end_dt, end_all_day = parsed_end
            if end_all_day:
                end_dt = end_dt - timedelta(seconds=1)
            if not all_day and end_all_day:
                end_dt = start_dt + timedelta(hours=1)
    if end_dt is None or end_dt < start_dt:
        if all_day:
            end_dt = start_dt.replace(hour=23, minute=59, second=59)
        else:
            end_dt = start_dt + timedelta(hours=1)

    title = "（无标题）"
    if "SUMMARY" in item:
        title = _unescape_ics_text(item["SUMMARY"][1]).strip() or title
    location = ""
    if "LOCATION" in item:
        location = _unescape_ics_text(item["LOCATION"][1]).strip()
    rrule = ""
    if "RRULE" in item:
        rrule = _unescape_ics_text(item["RRULE"][1]).strip()
        if rrule.upper().startswith("RRULE:"):
            rrule = rrule[6:].strip()
    return {
        "title": title,
        "start": _iso(start_dt),
        "end": _iso(end_dt),
        "all_day": all_day,
        "location": location,
        "note": "",
        "rrule": rrule,
        "uid": uid_value,
        "created_at": now_iso(),
        "reminded": False,
    }


def _parse_ics_to_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in _parse_ics_events(text):
        converted = _ics_item_to_event(item)
        if converted is not None:
            events.append(converted)
    return events


def calendar_sync_external(
    urls: list[str] | tuple[str, ...] | None = None,
    *,
    data_dir: str | Path | None = None,
) -> dict:
    """拉取外部 ICS URL，按 UID 去重写入 ``external_events.json``（只读视图）。"""
    if urls is None:
        urls = list(agent_config.get_calendar_ics_urls())
    cleaned = [str(url).strip() for url in urls if str(url).strip()]
    if not cleaned:
        return ok(
            {"urls": [], "count": 0, "skipped": 0, "errors": []},
            "未配置外部日历 ICS 地址",
        )

    merged: list[dict[str, Any]] = []
    seen_uids: set[str] = set()
    skipped = 0
    errors: list[str] = []
    fetched = 0
    for url in cleaned:
        try:
            text = _fetch_ics_url(url)
        except Exception as exc:  # noqa: BLE001 - 单个订阅失败不影响其它订阅
            logger.warning("拉取外部日历失败（%s）：%s", url, exc)
            errors.append(f"{url}: {exc}")
            continue
        fetched += 1
        for event in _parse_ics_to_events(text):
            uid_value = str(event.get("uid") or "").strip()
            if uid_value:
                if uid_value in seen_uids:
                    skipped += 1
                    continue
                seen_uids.add(uid_value)
            stored = dict(event)
            stored["id"] = f"ext_{len(merged) + 1:03d}"
            stored["source"] = "external"
            stored["ics_url"] = url
            merged.append(stored)

    if fetched == 0:
        return fail("外部日历同步失败：" + "；".join(errors))

    _save_external_events(merged, cleaned, root=data_dir)
    return ok(
        {
            "urls": cleaned,
            "count": len(merged),
            "skipped": skipped,
            "errors": errors,
        },
        f"已同步 {len(merged)} 个外部事件（跳过重复 {skipped} 个）",
    )


def _extract_ics_attachment_text(message: email.message.Message) -> str | None:
    """从邮件中找出 text/calendar（或 .ics）附件并解码为文本。"""
    for part in message.walk():
        if part.is_multipart():
            continue
        content_type = (part.get_content_type() or "").lower()
        filename = str(part.get_filename() or "").lower()
        if content_type != "text/calendar" and not filename.endswith(".ics"):
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            charset = part.get_content_charset() or "utf-8"
            try:
                return bytes(payload).decode(charset, errors="replace")
            except LookupError:
                return bytes(payload).decode("utf-8", errors="replace")
        raw = part.get_payload()
        if isinstance(raw, str):
            return raw
    return None


def calendar_accept_invite(params: dict) -> dict:
    """接受邮件中的日历邀请：取 text/calendar 附件解析后写入 calendar.json。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    uid = _coerce_int(checked.get("uid"), -1)
    if uid <= 0:
        return fail("uid 必须是正整数")

    from . import mail_tools

    account, account_error = mail_tools._resolve_account(checked)
    if account_error is not None or account is None:
        return account_error or fail("邮箱账号无效")
    folder, folder_error = mail_tools._normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")

    conn = None
    try:
        conn = mail_tools._open_imap(account)
        mail_tools._imap_login(conn, account)
        mail_tools._open_inbox(conn, folder)
        raw, _flags = mail_tools._fetch_raw(conn, uid)
        if not raw:
            return fail(f"未找到 uid={uid} 的邮件")
        message = email.message_from_bytes(raw)
        ics_text = _extract_ics_attachment_text(message)
        if ics_text is None:
            return fail("邮件中没有 text/calendar 邀请附件")
        parsed = _parse_ics_to_events(ics_text)
        if not parsed:
            return fail("ICS 邀请中没有可导入的日程")

        events = _load_events()
        existing_uids = {
            str(item.get("uid") or "").strip()
            for item in events
            if isinstance(item, dict) and str(item.get("uid") or "").strip()
        }
        imported: list[dict[str, Any]] = []
        skipped = 0
        for event in parsed:
            uid_value = str(event.get("uid") or "").strip()
            if uid_value and uid_value in existing_uids:
                skipped += 1
                continue
            stored = dict(event)
            stored["id"] = _next_id(events)
            events.append(stored)
            imported.append(stored)
            if uid_value:
                existing_uids.add(uid_value)
        if imported:
            _save_events(events)
        return ok(
            {
                "uid": uid,
                "imported": len(imported),
                "skipped": skipped,
                "count": len(imported),
                "events": [_event_brief(item) for item in imported],
            },
            f"已接受邀请：导入 {len(imported)} 个日程"
            + (f"（跳过 {skipped} 个重复）" if skipped else ""),
        )
    except Exception as exc:  # noqa: BLE001
        reason = mail_tools._sanitize_error(exc, account)
        return fail(f"接受日历邀请失败：{reason}")
    finally:
        if conn is not None:
            mail_tools._close_imap(conn)


__all__ = [
    "CALENDAR_FILENAME",
    "EXTERNAL_EVENTS_FILENAME",
    "calendar_accept_invite",
    "calendar_add",
    "calendar_export_ics",
    "calendar_import_ics",
    "calendar_list",
    "calendar_remove",
    "calendar_remind_due",
    "calendar_sync_external",
    "calendar_today",
]
