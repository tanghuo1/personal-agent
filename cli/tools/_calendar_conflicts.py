"""C2：日程冲突查询（只读，不写盘、不联网）。"""
from __future__ import annotations

import itertools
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
    _now,
    _parse_iso,
)

NEW_EVENT_HORIZON_DAYS = 90
NEW_EVENT_MAX_OCCURRENCES = 200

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


def _conflict_sources() -> list[tuple[str, list[dict[str, Any]]]]:
    """一次性加载本地与外部订阅日程，供多次重叠查询复用。"""
    return [
        ("local", _load_events()),
        ("external", _load_external_events()),
    ]


def _overlapping_events(
    start: Any,
    end: Any,
    exclude_ids: Iterable[str] = (),
    exclude_uids: Iterable[str] = (),
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
) -> list[dict[str, Any]]:
    """返回与 ``[start, end)`` 时间重叠的已有日程（本地 + 外部订阅），只读。

    按 ``a.start < b.end and b.start < a.end`` 判断；重复日程按查询窗口
    （向前放宽「时长 + 1 天」）展开，只统计窗口内的实例；``exclude_uids``
    排除本地日历里同 uid 的已有日程（重复导入会被跳过）。``sources`` 可传入
    预先加载好的 ``[(来源, 事件列表), ...]``，避免每个实例都重读日历文件。
    """
    start_dt = _coerce_moment(start)
    end_dt = _coerce_moment(end)
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return []
    excluded_ids = {str(item) for item in exclude_ids if str(item)}
    excluded_uids = {
        str(item).strip() for item in exclude_uids if str(item).strip()
    }

    if sources is None:
        sources = _conflict_sources()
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


def _new_event_occurrences(
    start_dt: datetime,
    end_dt: datetime,
    rrule_text: str,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """展开新日程自身的 RRULE：``[max(起点, 现在), 那一刻 + 90 天]``。

    逐个迭代取前 200 个实例（``islice(rule.xafter(...), 200)``），不先用
    ``between`` 全量计算；非法 RRULE 记日志并回退到首次时间段。
    """
    text = str(rrule_text or "").strip()
    if not text:
        return [(start_dt, end_dt)]
    window_start = max(start_dt, now)
    window_end = window_start + timedelta(days=NEW_EVENT_HORIZON_DAYS)
    try:
        from dateutil.rrule import rrulestr

        rule = rrulestr(text, dtstart=start_dt)
    except Exception as exc:  # noqa: BLE001 - 非法 RRULE 回退到首次时间段
        logger.warning("展开新日程 RRULE 失败：%s", exc)
        return [(start_dt, end_dt)]
    duration = end_dt - start_dt
    occurrences: list[tuple[datetime, datetime]] = []
    try:
        iterator = rule.xafter(window_start, inc=True)
        for occurrence in itertools.islice(iterator, NEW_EVENT_MAX_OCCURRENCES):
            if not isinstance(occurrence, datetime):
                continue
            if occurrence.tzinfo is not None:
                occurrence = occurrence.astimezone().replace(tzinfo=None)
            if occurrence > window_end:
                break
            occurrences.append((occurrence, occurrence + duration))
    except Exception as exc:  # noqa: BLE001 - 展开失败按已取到的实例处理
        logger.warning("展开新日程 RRULE 失败：%s", exc)
        if not occurrences:
            return [(start_dt, end_dt)]
    return occurrences


def _conflict_identity(conflict: dict[str, Any]) -> tuple[str, str]:
    """已有日程的去重键：(来源, id 或 uid)；两者皆空时退回标题与时间。"""
    source = str(conflict.get("source") or "")
    ident = str(conflict.get("id") or "") or str(conflict.get("uid") or "")
    if not ident:
        ident = f"{conflict.get('title') or ''}|{conflict.get('start') or ''}"
    return source, ident


def new_event_conflicts(
    start: datetime,
    end: datetime,
    rrule: str = "",
    *,
    exclude_ids: Iterable[str] = (),
    exclude_uids: Iterable[str] = (),
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """新日程（含自身 RRULE 展开）与已有日程的重叠列表。

    结果按已有日程 ``(来源, id 或 uid)`` 去重，保留第一次重叠的那个实例；
    已有日程只加载一次。
    """
    if sources is None:
        sources = _conflict_sources()
    current = now if now is not None else _now()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for occ_start, occ_end in _new_event_occurrences(
        start, end, rrule, current
    ):
        for conflict in _overlapping_events(
            occ_start,
            occ_end,
            exclude_ids=exclude_ids,
            exclude_uids=exclude_uids,
            sources=sources,
        ):
            key = _conflict_identity(conflict)
            if key in found:
                continue
            found[key] = conflict
    return sorted(found.values(), key=lambda item: (item["start"], item["id"]))


def calendar_add_conflicts(params: dict[str, Any]) -> list[dict[str, Any]]:
    """calendar_add 新日程（含 rrule 展开）与当前日历的重叠列表。"""
    interval = calendar_add_interval(params)
    if interval is None:
        return []
    rrule_text = ""
    if isinstance(params, dict):
        raw_rrule = params.get("rrule")
        if isinstance(raw_rrule, str):
            rrule_text = raw_rrule.strip()
    return new_event_conflicts(interval[0], interval[1], rrule_text)


def invite_conflicts(events: Any) -> list[dict[str, Any]]:
    """接受邀请的多个事件（含各自 rrule 展开）与当前日历的重叠列表。"""
    raw_events = events if isinstance(events, list) else []
    exclude_uids = {
        str(item.get("uid") or "").strip()
        for item in raw_events
        if isinstance(item, dict) and str(item.get("uid") or "").strip()
    }
    sources = _conflict_sources()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        interval = _event_interval(item)
        if interval is None:
            continue
        rrule_text = str(item.get("rrule") or "").strip()
        for conflict in new_event_conflicts(
            interval[0],
            interval[1],
            rrule_text,
            exclude_uids=exclude_uids,
            sources=sources,
        ):
            key = _conflict_identity(conflict)
            if key in found:
                continue
            found[key] = conflict
    return sorted(found.values(), key=lambda item: (item["start"], item["id"]))
