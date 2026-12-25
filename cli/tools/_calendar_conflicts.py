"""C2：日程冲突查询（只读，不写盘、不联网）；A2 起支持 UNTIL 对齐与截断状态。"""
from __future__ import annotations

import bisect
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Iterable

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
from ._rrule_window import expand_rrule

NEW_EVENT_HORIZON_DAYS = 90
NEW_EVENT_MAX_OCCURRENCES = 200
CONFLICT_TOTAL_BUDGET_S = 0.300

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


def _excluded_event(
    event: dict[str, Any],
    source: str,
    excluded_ids: set[str],
    excluded_uids: set[str],
) -> bool:
    event_id = str(event.get("id") or "")
    if event_id and event_id in excluded_ids:
        return True
    uid_value = str(event.get("uid") or "").strip()
    return source == "local" and bool(uid_value) and uid_value in excluded_uids


def _existing_descriptor(
    event: dict[str, Any], source: str, occurrence_start: datetime, occurrence_end: datetime
) -> dict[str, Any]:
    return {
        "id": str(event.get("id") or ""),
        "uid": str(event.get("uid") or "").strip(),
        "title": str(event.get("title") or ""),
        "start": _iso(occurrence_start),
        "end": _iso(occurrence_end),
        "all_day": bool(event.get("all_day", False)),
        "source": source,
    }


class _EventIntervalIndex:
    """单个已有日程在查询窗口内的实例区间索引（按开始排序，二分查重叠）。"""

    __slots__ = ("event", "source", "starts", "items", "duration")

    def __init__(
        self,
        event: dict[str, Any],
        source: str,
        duration: timedelta,
        pairs: list[tuple[datetime, datetime]],
    ):
        self.event = event
        self.source = source
        self.duration = duration
        ordered = sorted(pairs, key=lambda item: item[0])
        self.starts = [item[0] for item in ordered]
        self.items = [
            _existing_descriptor(event, source, item[0], item[1])
            for item in ordered
        ]

    def overlapping(self, new_start: datetime, new_end: datetime) -> list[dict[str, Any]]:
        # 实例时长固定为 duration：occ_start < new_end 且 new_start < occ_start + duration
        # ⇔ new_start - duration < occ_start < new_end
        lo = bisect.bisect_right(self.starts, new_start - self.duration)
        hi = bisect.bisect_left(self.starts, new_end)
        return self.items[lo:hi]


def _build_index(
    event: dict[str, Any],
    source: str,
    interval: tuple[datetime, datetime],
    pairs: list[tuple[datetime, datetime]],
) -> _EventIntervalIndex:
    return _EventIntervalIndex(event, source, interval[1] - interval[0], pairs)


def _expand_existing_once(
    sources: list[tuple[str, list[dict[str, Any]]]],
    new_occurrences: list[tuple[datetime, datetime]],
    *,
    excluded_ids: set[str],
    excluded_uids: set[str],
    deadline: float,
) -> tuple[list[_EventIntervalIndex], bool]:
    """把每个已有日程在并集窗口内展开一次并建索引。

    并集窗口沿用 ``[最早新实例开始 − (该已有日程时长 + 1 天), 最晚新实例结束]``
    的含义；``invite_conflicts`` 多个新事件的实例合并传入，共享这批展开区间。
    """
    truncated = False
    if not new_occurrences:
        return [], truncated
    min_new_start = min(pair[0] for pair in new_occurrences)
    max_new_end = max(pair[1] for pair in new_occurrences)

    candidates: list[tuple[str, dict[str, Any], tuple[datetime, datetime]]] = []
    for source, events in sources:
        for event in events:
            if _excluded_event(event, source, excluded_ids, excluded_uids):
                continue
            interval = _event_interval(event)
            if interval is None:
                if source == "local":
                    logger.warning("跳过无法解析 start 的日程：id=%s", event.get("id"))
                continue
            candidates.append((source, event, interval))

    indexes: list[_EventIntervalIndex] = []
    for source, event, (interval_start, interval_end) in candidates:
        if time.monotonic() >= deadline:
            truncated = True
            break
        duration = interval_end - interval_start
        window_from = min_new_start - duration - timedelta(days=1)
        window_to = max_new_end
        rrule_text = str(event.get("rrule") or "").strip()
        if rrule_text:
            remaining = max(0.0, deadline - time.monotonic())
            pairs, was_truncated = expand_rrule(
                rrule_text,
                interval_start,
                interval_end,
                window_from,
                window_to,
                max_occurrences=None,
                deadline=min(
                    deadline, time.monotonic() + remaining
                ),
                first_on_fallback=True,
            )
            if was_truncated:
                truncated = True
            # 只保留真正与并集窗口相交的实例
            pairs = [
                (s, e) for s, e in pairs
                if s < window_to and e > window_from
            ]
        else:
            if interval_start < window_to and interval_end > window_from:
                pairs = [(interval_start, interval_end)]
            else:
                pairs = []
        indexes.append(_build_index(event, source, (interval_start, interval_end), pairs))
    return indexes, truncated


def _collect_new_conflicts(
    new_occurrences: list[tuple[datetime, datetime]],
    indexes: list[_EventIntervalIndex],
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """新日程各实例与已展开区间二分查重叠；按 (来源, id/uid) 去重留首个重叠。"""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for occ_start, occ_end in sorted(new_occurrences, key=lambda item: item[0]):
        batch: list[dict[str, Any]] = []
        for idx in indexes:
            batch.extend(idx.overlapping(occ_start, occ_end))
        batch.sort(key=lambda item: (item["start"], item["id"]))
        for conflict in batch:
            key = _conflict_identity(conflict)
            if key in found:
                continue
            found[key] = conflict
    return sorted(found.values(), key=lambda item: (item["start"], item["id"]))


def _overlapping_events(
    start: Any,
    end: Any,
    exclude_ids: Iterable[str] = (),
    exclude_uids: Iterable[str] = (),
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
) -> list[dict[str, Any]]:
    """返回与 ``[start, end)`` 时间重叠的已有日程（本地 + 外部订阅），只读。

    按 ``a.start < b.end and b.start < a.end`` 判断；重复日程按查询窗口
    （向前放宽「时长 + 1 天」）展开；``exclude_uids`` 排除本地日历里同 uid 的
    已有日程。``sources`` 可传入预先加载好的列表，避免重读日历文件。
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
    deadline = time.monotonic() + CONFLICT_TOTAL_BUDGET_S
    indexes, _ = _expand_existing_once(
        sources,
        [(start_dt, end_dt)],
        excluded_ids=excluded_ids,
        excluded_uids=excluded_uids,
        deadline=deadline,
    )
    found: list[dict[str, Any]] = []
    for idx in indexes:
        found.extend(idx.overlapping(start_dt, end_dt))
    found.sort(key=lambda item: (item["start"], item["id"]))
    return found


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


def _new_event_occurrences_with_status(
    start_dt: datetime,
    end_dt: datetime,
    rrule_text: str,
    now: datetime,
    *,
    deadline: float | None = None,
) -> tuple[list[tuple[datetime, datetime]], bool]:
    """展开新日程自身的 RRULE：``[max(起点, 现在), 那一刻 + 90 天]``，最多 200 个。

    返回 ``(实例列表, truncated)``。无 rrule 时返回 ``([(start_dt, end_dt)], False)``。
    """
    text = str(rrule_text or "").strip()
    if not text:
        return [(start_dt, end_dt)], False
    window_start = max(start_dt, now)
    window_end = window_start + timedelta(days=NEW_EVENT_HORIZON_DAYS)
    return expand_rrule(
        text,
        start_dt,
        end_dt,
        window_start,
        window_end,
        max_occurrences=NEW_EVENT_MAX_OCCURRENCES,
        deadline=deadline,
        first_on_fallback=True,
    )


def _new_event_occurrences(
    start_dt: datetime,
    end_dt: datetime,
    rrule_text: str,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """保持返回 list 的兼容接口。"""
    occurrences, _ = _new_event_occurrences_with_status(
        start_dt, end_dt, rrule_text, now
    )
    return occurrences


def _conflict_identity(conflict: dict[str, Any]) -> tuple[str, str]:
    """已有日程的去重键：(来源, id 或 uid)；两者皆空时退回标题与时间。"""
    source = str(conflict.get("source") or "")
    ident = str(conflict.get("id") or "") or str(conflict.get("uid") or "")
    if not ident:
        ident = f"{conflict.get('title') or ''}|{conflict.get('start') or ''}"
    return source, ident


def _normalize_new_moments(
    start: datetime, end: datetime, now: datetime | None
) -> tuple[datetime, datetime, datetime]:
    start_dt = start.replace(tzinfo=None) if start.tzinfo is not None else start
    end_dt = end.replace(tzinfo=None) if end.tzinfo is not None else end
    current = now if now is not None else _now()
    if current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    return start_dt, end_dt, current


def new_event_conflicts_with_status(
    start: datetime,
    end: datetime,
    rrule: str = "",
    *,
    exclude_ids: Iterable[str] = (),
    exclude_uids: Iterable[str] = (),
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """新日程（含自身 RRULE 展开）与已有日程的重叠列表，附 ``truncated`` 状态。"""
    t0 = time.monotonic()
    hard_deadline = t0 + CONFLICT_TOTAL_BUDGET_S
    if deadline is not None:
        hard_deadline = min(hard_deadline, deadline)
    if sources is None:
        sources = _conflict_sources()
    start_dt, end_dt, current = _normalize_new_moments(start, end, now)
    new_occurrences, new_truncated = _new_event_occurrences_with_status(
        start_dt, end_dt, rrule, current, deadline=hard_deadline
    )
    excluded_ids = {str(item) for item in exclude_ids if str(item)}
    excluded_uids = {
        str(item).strip() for item in exclude_uids if str(item).strip()
    }
    indexes, existing_truncated = _expand_existing_once(
        sources,
        new_occurrences,
        excluded_ids=excluded_ids,
        excluded_uids=excluded_uids,
        deadline=hard_deadline,
    )
    found = _collect_new_conflicts(new_occurrences, indexes)
    return found, (new_truncated or existing_truncated)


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
    """新日程（含自身 RRULE 展开）与已有日程的重叠列表（保持返回 list）。"""
    conflicts, _ = new_event_conflicts_with_status(
        start,
        end,
        rrule,
        exclude_ids=exclude_ids,
        exclude_uids=exclude_uids,
        sources=sources,
        now=now,
    )
    return conflicts


def calendar_add_conflicts_with_status(
    params: dict[str, Any],
    *,
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """calendar_add 新日程冲突查询，返回 ``(list, truncated)``。"""
    interval = calendar_add_interval(params)
    if interval is None:
        return [], False
    rrule_text = ""
    if isinstance(params, dict):
        raw_rrule = params.get("rrule")
        if isinstance(raw_rrule, str):
            rrule_text = raw_rrule.strip()
    return new_event_conflicts_with_status(
        interval[0],
        interval[1],
        rrule_text,
        sources=sources,
        deadline=deadline,
    )


def calendar_add_conflicts(params: dict[str, Any]) -> list[dict[str, Any]]:
    """calendar_add 新日程冲突列表（保持返回 list）。"""
    conflicts, _ = calendar_add_conflicts_with_status(params)
    return conflicts


def invite_conflicts_with_status(
    events: Any,
    *,
    sources: list[tuple[str, list[dict[str, Any]]]] | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """接受邀请多个事件的冲突查询：共用同一批已展开已有区间，返回 ``(list, truncated)``。"""
    t0 = time.monotonic()
    hard_deadline = t0 + CONFLICT_TOTAL_BUDGET_S
    if deadline is not None:
        hard_deadline = min(hard_deadline, deadline)
    raw_events = events if isinstance(events, list) else []
    exclude_uids = {
        str(item.get("uid") or "").strip()
        for item in raw_events
        if isinstance(item, dict) and str(item.get("uid") or "").strip()
    }
    if sources is None:
        sources = _conflict_sources()
    current = _now()
    if current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    all_new: list[tuple[datetime, datetime]] = []
    truncated = False
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        interval = _event_interval(item)
        if interval is None:
            continue
        rrule_text = str(item.get("rrule") or "").strip()
        occurrences, item_truncated = _new_event_occurrences_with_status(
            interval[0], interval[1], rrule_text, current, deadline=hard_deadline
        )
        if item_truncated:
            truncated = True
        all_new.extend(occurrences)
        if time.monotonic() >= hard_deadline and len(all_new) > 0:
            truncated = True
            break
    indexes, existing_truncated = _expand_existing_once(
        sources,
        all_new,
        excluded_ids=set(),
        excluded_uids=exclude_uids,
        deadline=hard_deadline,
    )
    found = _collect_new_conflicts(all_new, indexes)
    return found, (truncated or existing_truncated)


def invite_conflicts(events: Any) -> list[dict[str, Any]]:
    """接受邀请的多个事件的重叠列表（保持返回 list）。"""
    conflicts, _ = invite_conflicts_with_status(events)
    return conflicts
