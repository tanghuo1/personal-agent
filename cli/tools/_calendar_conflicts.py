"""C2：日程冲突查询（只读，不写盘、不联网）。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Iterable

from ._calendar_ics import _expand_rrule_occurrences
from ._calendar_store import (
    _day_end,
    _day_start,
    _event_time,
    _iso,
    _load_events,
    _load_external_events,
    _parse_iso,
)

logger = logging.getLogger("tools.calendar_tools")


def _coerce_moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, str) and value.strip():
        try:
            return _parse_iso(value)[0]
        except ValueError:
            return None
    return None


def _event_interval(event: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """把日程换算成比较区间：全天按当天 00:00–24:00，缺 end 按默认时长。"""
    start_dt = _event_time(event, "start")
    if start_dt is None:
        return None
    all_day = bool(event.get("all_day", False))
    end_dt = _event_time(event, "end")
    if all_day:
        interval_start = _day_start(start_dt)
        if end_dt is None:
            interval_end = interval_start + timedelta(days=1)
        else:
            end_day = _day_start(end_dt)
            if end_dt == end_day and end_day > interval_start:
                interval_end = end_day
            else:
                interval_end = end_day + timedelta(days=1)
        return interval_start, interval_end
    if end_dt is None:
        end_dt = start_dt + timedelta(hours=1)
    if end_dt < start_dt:
        end_dt = start_dt
    return start_dt, end_dt


def _overlapping_events(
    start: Any,
    end: Any,
    exclude_ids: Iterable[str] = (),
    exclude_uids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """返回与 ``[start, end)`` 时间重叠的已有日程（本地 + 外部订阅），只读。

    按 ``a.start < b.end and b.start < a.end`` 判断；重复日程按查询窗口
    （向前放宽「时长 + 1 天」）展开，只统计窗口内的实例；``exclude_uids``
    排除本地日历里同 uid 的已有日程（重复导入会被跳过）。
    """
    start_dt = _coerce_moment(start)
    end_dt = _coerce_moment(end)
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return []
    excluded_ids = {str(item) for item in exclude_ids if str(item)}
    excluded_uids = {
        str(item).strip() for item in exclude_uids if str(item).strip()
    }

    sources: list[tuple[str, list[dict[str, Any]]]] = [
        ("local", _load_events()),
        ("external", _load_external_events()),
    ]
    matches: list[dict[str, Any]] = []
    for source, events in sources:
        for event in events:
            event_id = str(event.get("id") or "")
            if event_id and event_id in excluded_ids:
                continue
            uid_value = str(event.get("uid") or "").strip()
            if source == "local" and uid_value and uid_value in excluded_uids:
                continue
            interval = _event_interval(event)
            if interval is None:
                if source == "local":
                    logger.warning(
                        "跳过无法解析 start 的日程：id=%s", event.get("id")
                    )
                continue
            interval_start, interval_end = interval
            all_day = bool(event.get("all_day", False))
            title = str(event.get("title") or "")
            rrule_text = str(event.get("rrule") or "").strip()
            if rrule_text:
                duration = interval_end - interval_start
                window_from = start_dt - duration - timedelta(days=1)
                expanded = _expand_rrule_occurrences(
                    event,
                    interval_start,
                    interval_end,
                    window_from,
                    end_dt,
                )
                for occurrence_start, occurrence_end in expanded:
                    if occurrence_start < end_dt and start_dt < occurrence_end:
                        matches.append(
                            {
                                "id": event_id,
                                "uid": uid_value,
                                "title": title,
                                "start": _iso(occurrence_start),
                                "end": _iso(occurrence_end),
                                "all_day": all_day,
                                "source": source,
                            }
                        )
                continue
            if interval_start < end_dt and start_dt < interval_end:
                matches.append(
                    {
                        "id": event_id,
                        "uid": uid_value,
                        "title": title,
                        "start": _iso(interval_start),
                        "end": _iso(interval_end),
                        "all_day": all_day,
                        "source": source,
                    }
                )
    matches.sort(key=lambda item: (item["start"], item["id"]))
    return matches


def calendar_add_interval(
    params: dict[str, Any],
) -> tuple[datetime, datetime] | None:
    """按 calendar_add 规则解析新日程的起止时间；非法参数返回 None。"""
    if not isinstance(params, dict):
        return None
    start_value = params.get("start")
    if not isinstance(start_value, str) or not start_value.strip():
        return None
    try:
        start_dt, start_date_only = _parse_iso(start_value)
    except ValueError:
        return None
    all_day = start_date_only or bool(params.get("all_day", False))
    end_value = params.get("end")
    if not isinstance(end_value, str) or not end_value.strip():
        end_dt = _day_end(start_dt) if all_day else start_dt + timedelta(hours=1)
    else:
        try:
            end_parsed, end_date_only = _parse_iso(end_value)
        except ValueError:
            return None
        end_dt = _day_end(end_parsed) if end_date_only else end_parsed
    if end_dt < start_dt:
        return None
    return start_dt, end_dt


def calendar_add_conflicts(params: dict[str, Any]) -> list[dict[str, Any]]:
    """calendar_add 新日程与当前日历的重叠列表。"""
    interval = calendar_add_interval(params)
    if interval is None:
        return []
    return _overlapping_events(interval[0], interval[1])


def invite_conflicts(events: Any) -> list[dict[str, Any]]:
    """接受邀请的多个事件与当前日历的重叠列表（排除同 uid 已有日程）。"""
    raw_events = events if isinstance(events, list) else []
    exclude_uids = {
        str(item.get("uid") or "").strip()
        for item in raw_events
        if isinstance(item, dict) and str(item.get("uid") or "").strip()
    }
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        interval = _event_interval(item)
        if interval is None:
            continue
        for conflict in _overlapping_events(
            interval[0], interval[1], exclude_uids=exclude_uids
        ):
            key = (
                str(conflict.get("id") or ""),
                str(conflict.get("start") or ""),
                str(conflict.get("end") or ""),
                str(conflict.get("title") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            found.append(conflict)
    found.sort(key=lambda item: (item["start"], item["id"]))
    return found
