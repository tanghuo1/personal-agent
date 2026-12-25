"""A2：共用 RRULE 窗口展开（UNTIL 对齐、高频重锚、BY* fail-closed、限时迭代）。"""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("tools.calendar_tools")

# 单条规则逐个迭代的时间预算；每 1000 个实例检查一次耗时。
PER_RULE_TIME_BUDGET_S = 0.05
CHECK_INTERVAL = 1000
HIGH_FREQ_FREQS = frozenset({"SECONDLY", "MINUTELY", "HOURLY"})
_FREQ_SECONDS = {
    "SECONDLY": 1,
    "MINUTELY": 60,
    "HOURLY": 3600,
}
_FREQ_ORDER = {
    "SECONDLY": 0,
    "MINUTELY": 1,
    "HOURLY": 2,
    "DAILY": 3,
    "WEEKLY": 4,
    "MONTHLY": 5,
    "YEARLY": 6,
}
MAX_MONTH_DAYS = {
    1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30,
    7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31,
}
BY_KEYS = (
    "BYSECOND", "BYMINUTE", "BYHOUR", "BYDAY", "BYWEEKDAY",
    "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO", "BYMONTH", "BYSETPOS",
)


class RruleWindowError(ValueError):
    """RRULE 文本无法安全解析。"""


def _strip_rule_lines(rrule_text: str) -> str:
    """剥离 DTSTART/TZID 行、取 RRULE: 后的规则文本；支持分号或换行连接。"""
    text = str(rrule_text or "").replace("\r\n", "\n").replace("\r", "\n")
    segments: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        for piece in re.split(
            r";(?=\s*(?:RRULE|DTSTART)\s*[:;])", line, flags=re.I
        ):
            segments.append(piece.strip())
    parts: list[str] = []
    for segment in segments:
        upper = segment.upper()
        if upper.startswith("DTSTART") or upper.startswith("TZID"):
            continue
        if upper.startswith("RRULE:"):
            segment = segment.split(":", 1)[1].strip()
        parts.append(segment)
    joined = ";".join(part for part in parts if part).lstrip(";")
    return joined


def _parse_dtstart_line(rrule_text: str) -> datetime | None:
    """提取规则文本内嵌 DTSTART 行的时间（仅作 tzinfo 参考，起点以调用方为准）。"""
    for raw_line in re.split(r"[\r\n]+", str(rrule_text or "")):
        line = raw_line.strip()
        if not line.upper().startswith("DTSTART") or ":" not in line:
            continue
        head, value = line.split(":", 1)
        value = value.strip()
        tzid = None
        for param in head.split(";")[1:]:
            if param.upper().startswith("TZID="):
                tzid = param.split("=", 1)[1].strip().strip('"')
        try:
            if "T" not in value.upper():
                dt = datetime.strptime(value[:8], "%Y%m%d")
            else:
                core = value[:-1] if value.upper().endswith("Z") else value
                fmt = "%Y%m%dT%H%M%S" if len(core) == 15 else "%Y%m%dT%H%M"
                dt = datetime.strptime(core, fmt)
            if value.upper().endswith("Z"):
                return dt.replace(tzinfo=timezone.utc)
            if tzid:
                from ._calendar_ics import _resolve_tzid

                tz = _resolve_tzid(tzid)
                if tz is not None:
                    return dt.replace(tzinfo=tz)
            return dt
        except ValueError:
            continue
    return None


def _until_parts(rule_text: str) -> tuple[str | None, str]:
    match = re.search(r"(?:^|;)UNTIL=([^;]+)", rule_text, flags=re.I)
    if not match:
        return None, rule_text
    value = match.group(1).strip()
    rest = (rule_text[: match.start()] + ";" + rule_text[match.end():]).strip(";")
    rest = re.sub(r";;+", ";", rest)
    return value, rest


def _format_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _align_until(until_value: str, tzinfo: Any) -> str:
    """按 DTSTART 时区形式把 UNTIL 对齐；tzinfo 为 None 表示 naive DTSTART。"""
    raw = until_value.strip().strip('"')
    upper = raw.upper()
    has_z = upper.endswith("Z")
    core = raw[:-1] if has_z else raw
    is_date_only = "T" not in upper and len(core) == 8

    def parse_core(fmt_list: list[str]) -> datetime:
        for fmt in fmt_list:
            try:
                return datetime.strptime(core, fmt)
            except ValueError:
                continue
        return datetime.fromisoformat(core)

    if is_date_only:
        day = parse_core(["%Y%m%d"]).replace(hour=23, minute=59, second=59)
        if tzinfo is None:
            return day.strftime("%Y%m%dT%H%M%S")
        return _format_utc(day.replace(tzinfo=tzinfo))

    moment = parse_core(["%Y%m%dT%H%M%S", "%Y%m%dT%H%M"])
    if tzinfo is None:
        if has_z:
            local = (
                moment.replace(tzinfo=timezone.utc)
                .astimezone()
                .replace(tzinfo=None)
            )
            return local.strftime("%Y%m%dT%H%M%S")
        return moment.strftime("%Y%m%dT%H%M%S")
    # aware DTSTART：不带 Z 的 UNTIL 视为 DTSTART 当地墙钟时间 → UTC 加 Z
    return _format_utc(moment.replace(tzinfo=tzinfo))


def _parse_parts(rule_text: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for token in rule_text.split(";"):
        token = token.strip()
        if not token:
            continue
        if "=" not in token:
            raise RruleWindowError(f"非法 RRULE 片段：{token}")
        key, value = token.split("=", 1)
        parts[key.strip().upper()] = value.strip()
    return parts


def _int_list(value: str) -> list[int]:
    out: list[int] = []
    for item in value.split(","):
        item = item.strip()
        if item:
            out.append(int(item))
    return out


def classify_rule(rule_text: str) -> str:
    """BY* 组合静态分类：``ok`` / ``impossible`` / ``unknown``。

    - impossible：可静态证明永不命中（返回空并标 truncated）。
    - unknown：判不了的组合或高频带 BY*/COUNT（只查首次并标 truncated）。
    - ok：交给 dateutil 逐个迭代。
    """
    try:
        parts = _parse_parts(rule_text)
    except Exception:  # noqa: BLE001
        return "unknown"
    freq = parts.get("FREQ", "").upper()
    if freq not in _FREQ_ORDER:
        return "unknown"

    if freq in HIGH_FREQ_FREQS:
        if "COUNT" in parts or any(k in parts for k in BY_KEYS):
            return "unknown"
        return "ok"

    bymonthday = parts.get("BYMONTHDAY")
    bymonth = parts.get("BYMONTH")
    months: list[int] | None = None
    if bymonth is not None:
        try:
            months = _int_list(bymonth)
        except ValueError:
            return "unknown"
        if not months or any(m < 1 or m > 12 for m in months):
            return "impossible"

    if bymonthday is not None:
        try:
            days = _int_list(bymonthday)
        except ValueError:
            return "unknown"
        if not days or any(d == 0 or d < -31 or d > 31 for d in days):
            return "impossible"
        if months is not None:
            possible = False
            for m in months:
                max_d = MAX_MONTH_DAYS[m]
                for d in days:
                    resolved = d if d > 0 else max_d + 1 + d
                    if 1 <= resolved <= max_d:
                        possible = True
            if not possible:
                return "impossible"

    byyearday = parts.get("BYYEARDAY")
    if byyearday is not None:
        try:
            ydays = _int_list(byyearday)
        except ValueError:
            return "unknown"
        if not ydays or any(d == 0 or d < -366 or d > 366 for d in ydays):
            return "impossible"
        if months is not None:
            # 只有 2 月的闰年 366 日永不可能命中
            if all(m == 2 for m in months) and all(abs(d) == 366 for d in ydays):
                return "impossible"
        if freq != "YEARLY":
            # 非 YEARLY 上的 BYYEARDAY 组合 dateutil 逐日过滤成本高，判不了
            return "unknown"

    if "BYWEEKNO" in parts:
        if freq != "YEARLY":
            # 任务书：用在非 YEARLY 上的 BYWEEKNO 属于判不了/不合法组合，fail closed
            return "impossible"
        if months is not None:
            return "unknown"

    bysetpos = parts.get("BYSETPOS")
    if bysetpos is not None:
        try:
            positions = _int_list(bysetpos)
        except ValueError:
            return "unknown"
        if not positions or any(p == 0 or abs(p) > 366 for p in positions):
            return "impossible"
        other_bys = [k for k in parts if k.startswith("BY") and k != "BYSETPOS"]
        if other_bys:
            # BYSETPOS 配其他 BY*：只有 DAILY 及以下 + 单候选可判
            if _FREQ_ORDER[freq] <= _FREQ_ORDER["DAILY"] and set(positions) <= {1, -1}:
                pass
            else:
                return "unknown"
        if _FREQ_ORDER[freq] <= _FREQ_ORDER["DAILY"]:
            # DAILY 及以下每天只有单一候选：位置只能是 ±1
            if any(p not in (1, -1) for p in positions):
                return "impossible"
        else:
            return "unknown"

    return "ok"


def _reanchor_dtstart(
    dtstart: datetime, rule_text: str, window_from: datetime
) -> datetime:
    """对无 BY*/COUNT 的 SECONDLY/MINUTELY/HOURLY 规则前移 DTSTART 到窗口附近。"""
    try:
        parts = _parse_parts(rule_text)
    except RruleWindowError:
        return dtstart
    freq = parts.get("FREQ", "").upper()
    if freq not in _FREQ_SECONDS:
        return dtstart
    if "COUNT" in parts or any(k in parts for k in BY_KEYS):
        return dtstart
    try:
        interval = int(parts.get("INTERVAL", "1"))
    except ValueError:
        return dtstart
    if interval <= 0:
        interval = 1
    step = _FREQ_SECONDS[freq] * interval
    window_naive = (
        window_from.astimezone().replace(tzinfo=None)
        if window_from.tzinfo is not None
        else window_from
    )
    start_naive = (
        dtstart.astimezone().replace(tzinfo=None)
        if dtstart.tzinfo is not None
        else dtstart
    )
    delta_s = (window_naive - start_naive).total_seconds()
    if delta_s <= step:
        return dtstart
    k = max(0, math.floor(delta_s / step) - 2)
    return dtstart + timedelta(seconds=k * step)


def _to_naive(moment: datetime) -> datetime:
    return (
        moment.astimezone().replace(tzinfo=None)
        if moment.tzinfo is not None
        else moment
    )


def expand_rrule(
    rrule_text: str,
    start_dt: datetime,
    end_dt: datetime,
    window_from: datetime,
    window_to: datetime,
    *,
    max_occurrences: int | None = None,
    deadline: float | None = None,
    per_rule_budget: float = PER_RULE_TIME_BUDGET_S,
    first_on_fallback: bool = True,
    window_right_inc: bool = True,
) -> tuple[list[tuple[datetime, datetime]], bool]:
    """把 RRULE 展开为窗口内 ``[(开始, 结束), ...]``，返回 ``(列表, truncated)``。

    - 收集与 ``[window_from, window_to]`` 相交且起点不超过 ``window_to`` 的实例
      （包含起点早于窗口、但持续时间跨进窗口的长日程实例）。``window_right_inc=False``
      时起点上界改为开区间 ``< window_to``（ICS 导出默认 start+366 天窗口恰 366 条）。
    - ``max_occurrences`` 非 None 时最多收集这么多个窗口内实例，取满即标
      ``truncated=True``；``None``（ICS 导出）不套数量上限。
    - 高频带 BY*/COUNT 或判不了的 BY* 组合：``first_on_fallback=True`` 时返回
      首次 ``(start_dt, end_dt)`` 并标 ``truncated=True``；否则只返回落在窗口内的
      首次实例（首次不在窗口内则空列表）并标 ``truncated=True``。
    - 「不可能满足」的 BY* 组合返回 ``([], True)``；正常迭代完为空返回 ``([], False)``。
    """
    duration = end_dt - start_dt
    t_start = time.monotonic()
    raw_text = str(rrule_text or "").strip()
    caller_aware = start_dt.tzinfo is not None
    if caller_aware:
        wf_naive = (
            window_from.astimezone(start_dt.tzinfo).replace(tzinfo=None)
            if window_from.tzinfo is not None
            else window_from
        )
        wt_naive = (
            window_to.astimezone(start_dt.tzinfo).replace(tzinfo=None)
            if window_to.tzinfo is not None
            else window_to
        )
        cmp_start = start_dt.replace(tzinfo=None)
        cmp_end = end_dt.replace(tzinfo=None)
    else:
        wf_naive = _to_naive(window_from)
        wt_naive = _to_naive(window_to)
        cmp_start = _to_naive(start_dt)
        cmp_end = _to_naive(end_dt)
    first_pair = [(start_dt, end_dt)] if first_on_fallback else []
    if cmp_start <= wt_naive and cmp_end > wf_naive and not first_on_fallback:
        fallback_pairs = [(start_dt, end_dt)]
    else:
        fallback_pairs = first_pair

    def time_budget_exceeded() -> bool:
        now = time.monotonic()
        if now - t_start >= per_rule_budget:
            return True
        return deadline is not None and now >= deadline

    if not raw_text:
        return ([(start_dt, end_dt)] if start_dt <= window_to else []), False

    rule_text = _strip_rule_lines(raw_text)
    verdict = classify_rule(rule_text)
    if verdict == "impossible":
        return [], True
    if verdict == "unknown":
        return list(fallback_pairs), True

    try:
        parts = _parse_parts(rule_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("RRULE 解析失败：%s", exc)
        return list(fallback_pairs), True

    until_value, rule_wo_until = _until_parts(rule_text)
    # 规则文本自带 TZID DTSTART 且调用方 dtstart 为 naive 时，UNTIL 若带 Z 先按内嵌
    # 时区折算成本地 naive 再对齐；任务书指定以调用方 DTSTART 为准，故仅借用 tzinfo。
    tzinfo = start_dt.tzinfo
    clean_rule = rule_wo_until
    if until_value:
        try:
            aligned = _align_until(until_value, tzinfo)
        except Exception as exc:  # noqa: BLE001
            logger.warning("UNTIL 对齐失败（%s）：%s", until_value, exc)
            return list(fallback_pairs), True
        clean_rule = (
            f"{clean_rule};UNTIL={aligned}"
            if clean_rule
            else f"UNTIL={aligned}"
        )

    eff_start = _reanchor_dtstart(start_dt, clean_rule, window_from)

    try:
        from dateutil.rrule import rrulestr

        rule = rrulestr(clean_rule, dtstart=eff_start)
    except Exception as exc:  # noqa: BLE001
        logger.warning("展开 RRULE 失败：%s", exc)
        return list(fallback_pairs), True

    out: list[tuple[datetime, datetime]] = []
    budget = per_rule_budget
    if deadline is not None:
        budget = min(budget, max(0.0, deadline - time.monotonic()))
    if budget <= 0:
        return list(fallback_pairs), True

    truncated = False
    try:
        iterator = iter(rule)
        index = 0
        while True:
            try:
                occurrence = next(iterator)
            except StopIteration:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("RRULE 迭代中断：%s", exc)
                truncated = True
                break
            index += 1
            if not isinstance(occurrence, datetime):
                continue
            occ_cmp = (
                _to_naive(occurrence) if caller_aware else _to_naive(occurrence)
            )
            if occ_cmp > wt_naive or (
                not window_right_inc and occ_cmp == wt_naive
            ):
                break
            occ_end_cmp = occ_cmp + duration
            in_right = (
                occ_cmp <= wt_naive
                if window_right_inc
                else occ_cmp < wt_naive
            )
            if occ_end_cmp > wf_naive and in_right:
                occ_store = (
                    occurrence.astimezone(start_dt.tzinfo)
                    if caller_aware and occurrence.tzinfo is not None
                    else _to_naive(occurrence)
                )
                out.append((occ_store, occ_store + duration))
                if max_occurrences is not None and len(out) >= max_occurrences:
                    truncated = True
                    break
            if index % CHECK_INTERVAL == 0:
                if time.monotonic() - t_start >= budget:
                    truncated = True
                    break

    except Exception as exc:  # noqa: BLE001
        logger.warning("RRULE 展开异常：%s", exc)
        truncated = True

    return out, truncated


__all__ = [
    "PER_RULE_TIME_BUDGET_S",
    "classify_rule",
    "expand_rrule",
]
