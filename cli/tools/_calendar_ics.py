"""M6：ICS 导入 / 导出实现（calendar_tools 拆分）。"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agent.memory.paths import now_iso

from . import fail, ok, validate_params
from ._calendar_store import (
    _coerce_int,
    _event_brief,
    _event_time,
    _iso,
    _load_events,
    _next_id,
    _parse_bound,
    _parse_iso,
    _save_events,
)

logger = logging.getLogger("tools.calendar_tools")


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
        if name in (
            "DTSTART",
            "DTEND",
            "SUMMARY",
            "LOCATION",
            "RRULE",
            "UID",
            "ORGANIZER",
        ):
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


def _expand_rrule_occurrences(
    event: dict[str, Any],
    start_dt: datetime,
    end_dt: datetime,
    window_from: datetime,
    window_to: datetime,
) -> list[tuple[datetime, datetime]]:
    """按 ``[window_from, window_to]`` 展开事件的 RRULE 为 (开始, 结束) 列表。

    非法 RRULE 记日志并返回空列表（与导出跳过该事件一致）。
    """
    rrule_text = str(event.get("rrule") or "").strip()
    try:
        from dateutil.rrule import rrulestr

        rule = rrulestr(rrule_text, dtstart=start_dt)
        times = rule.between(window_from, window_to, inc=True)
    except Exception as exc:  # noqa: BLE001 - 非法 RRULE 跳过该事件
        logger.warning("展开 RRULE 失败（id=%s）：%s", event.get("id"), exc)
        return []
    duration = end_dt - start_dt
    occurrences: list[tuple[datetime, datetime]] = []
    for occurrence in times:
        if not isinstance(occurrence, datetime):
            continue
        if occurrence.tzinfo is not None:
            occurrence = occurrence.astimezone().replace(tzinfo=None)
        occurrences.append((occurrence, occurrence + duration))
    return occurrences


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
            window_from = from_dt if from_dt is not None else start_dt
            window_to = (
                to_dt
                if to_dt is not None
                else window_from + timedelta(days=366)
            )
            expanded = _expand_rrule_occurrences(
                event, start_dt, end_dt, window_from, window_to
            )
            if not expanded:
                continue
            for index, (occurrence, occurrence_end) in enumerate(expanded):
                occurrences.append(
                    (
                        event,
                        occurrence,
                        occurrence_end,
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
