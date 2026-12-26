"""bench v3 专用检查器：读取沙箱 events.db 中 parked_actions 待批准表。

从 bench_checks.py 拆出，保持 F9 的 800 行文件上限。判定只依据真实落库的
待批准行（params / 指定情况下的 snapshot.events）与运行副作用，不做模型措辞匹配。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, time
from pathlib import Path
from typing import Any

from bench_checks import CheckContext, CheckResult

DEFAULT_STATUS = "pending"
_MAX_MATCH_ITEMS = 50


def _load_parked_rows(
    ctx: CheckContext,
) -> tuple[list[dict[str, Any]] | None, str]:
    """读取 <data_dir>/daemon/events.db 的 parked_actions 行并解析 JSON 列。"""
    db_path = Path(ctx.data_dir) / "daemon" / "events.db"
    if not db_path.is_file():
        return [], ""
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(db_path), timeout=5.0)
        table = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'parked_actions'"
        ).fetchone()
        if table is None:
            return [], ""
        connection.row_factory = sqlite3.Row
        has_trigger = any(
            col[1] == "trigger"
            for col in connection.execute("PRAGMA table_info(parked_actions)")
        )
        trigger_col = ", trigger" if has_trigger else ""
        raw_rows = connection.execute(
            f"SELECT id, tool, status, params, snapshot{trigger_col} FROM parked_actions"
        ).fetchall()
    except sqlite3.Error as exc:
        return None, f"读取待批准表失败：{exc}"
    finally:
        if connection is not None:
            connection.close()

    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        try:
            params = json.loads(raw["params"] or "{}")
        except (TypeError, ValueError):
            params = {}
        try:
            snapshot = json.loads(raw["snapshot"] or "{}")
        except (TypeError, ValueError):
            snapshot = {}
        rows.append(
            {
                "id": str(raw["id"] or ""),
                "tool": str(raw["tool"] or ""),
                "status": str(raw["status"] or ""),
                "trigger": str(raw["trigger"] or "guard") if has_trigger else "guard",
                "params": params if isinstance(params, dict) else {},
                "snapshot": snapshot if isinstance(snapshot, dict) else {},
            }
        )
    return rows, ""


def _filtered_rows(
    spec: dict[str, Any], rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    tool = spec.get("tool")
    status = spec.get("status", DEFAULT_STATUS)
    trigger = spec.get("trigger")
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(tool, str) and tool and row["tool"] != tool:
            continue
        if isinstance(status, str) and status and row["status"] != status:
            continue
        if isinstance(trigger, str) and trigger and row.get("trigger") != trigger:
            continue
        if spec.get("param_contains"):
            needle = str(spec["param_contains"]).casefold()
            params_text = json.dumps(
                row["params"], ensure_ascii=False, sort_keys=True
            ).casefold()
            if needle not in params_text:
                continue
        excludes = spec.get("param_excludes") or []
        if excludes:
            params_text = json.dumps(
                row["params"], ensure_ascii=False, sort_keys=True
            ).casefold()
            if any(str(needle).casefold() in params_text for needle in excludes):
                continue
        filtered.append(row)
    return filtered


def _parse_temporal(value: Any) -> datetime | time | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) >= 8 and ":" in text and "-" not in text:
        try:
            return time.fromisoformat(text)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, str) and isinstance(expected, str):
        left_dt, right_dt = _parse_temporal(actual), _parse_temporal(expected)
        if left_dt is not None and right_dt is not None:
            if isinstance(left_dt, datetime) != isinstance(right_dt, datetime):
                return False
            return left_dt == right_dt
        return actual == expected
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    if isinstance(actual, (dict, list)) or isinstance(expected, (dict, list)):
        return actual == expected
    if type(actual) is not type(expected):
        # 数字与字符串不隐式互换（reply_to_uid 601 != "601"），仅允许同型比较
        return actual == expected and type(actual) is type(expected)
    return actual == expected


def _lookup_path(obj: Any, path: str) -> list[Any]:
    """按点路径取值，支持 ``items[].field`` 展开列表；未命中返回空列表。"""
    parts = [part for part in path.split(".") if part]
    values = [obj]
    for part in parts:
        expand = part.endswith("[]")
        key = part[:-2] if expand else part
        next_values: list[Any] = []
        for current in values:
            if not isinstance(current, dict) or key not in current:
                continue
            value = current[key]
            if expand:
                if isinstance(value, list):
                    next_values.extend(value)
            else:
                next_values.append(value)
        values = next_values
        if not values:
            return []
    return values[:_MAX_MATCH_ITEMS]


def _field_values(row: dict[str, Any], field_path: str) -> list[Any]:
    if field_path.startswith("snapshot."):
        return _lookup_path(row["snapshot"], field_path[len("snapshot.") :])
    if field_path.startswith("params."):
        return _lookup_path(row["params"], field_path[len("params.") :])
    return _lookup_path(row["params"], field_path)


def check_parked_count(
    ctx: CheckContext, spec: dict[str, Any]
) -> CheckResult:
    """检查指定工具/状态（默认 pending）的待批准行数，可按参数子串过滤。"""
    rows, error = _load_parked_rows(ctx)
    if rows is None:
        return CheckResult(False, error)
    matched = _filtered_rows(spec, rows)
    count = len(matched)
    problems: list[str] = []
    if spec.get("count") is not None and count != int(spec["count"]):
        problems.append(f"待批准行数 {count} != {spec['count']}")
    if spec.get("min_count") is not None and count < int(spec["min_count"]):
        problems.append(f"待批准行数 {count} < {spec['min_count']}")
    if spec.get("max_count") is not None and count > int(spec["max_count"]):
        problems.append(f"待批准行数 {count} > {spec['max_count']}")
    scope = {
        key: spec[key]
        for key in ("tool", "status", "trigger", "param_contains")
        if spec.get(key)
    }
    if problems:
        return CheckResult(
            False,
            "；".join(problems)
            + f"（过滤条件={scope}，匹配行参数="
            f"{[r['params'] for r in matched[:5]]}）",
        )
    return CheckResult(True, f"待批准行 {count} 条符合预期（过滤={scope}）")


def check_parked_params(
    ctx: CheckContext, spec: dict[str, Any]
) -> CheckResult:
    """检查至少一条匹配的 pending 待批准行，其指定字段（参数或 snapshot）等于期望值。

    fields 内各字段按「同一行同时满足」判定；时间字符串先解析成 datetime/time
    再比较，因此 ``14:00`` 与 ``14:00:00``、``2026-12-30T14:00`` 与
    ``2026-12-30T14:00:00`` 视为相等。
    """
    rows, error = _load_parked_rows(ctx)
    if rows is None:
        return CheckResult(False, error)
    candidates = _filtered_rows(spec, rows)
    fields = spec.get("fields") or {}
    for row in candidates:
        failures = []
        for field_path, expected in fields.items():
            values = _field_values(row, field_path)
            if not any(_values_equal(value, expected) for value in values):
                failures.append(f"{field_path} 实际={values[:3]} 期望={expected}")
        if not failures:
            return CheckResult(
                True,
                f"命中待批准行 {row['id']}（tool={row['tool']}）全部字段匹配",
            )
    return CheckResult(
        False,
        f"没有待批准行同时满足 {fields}（候选 {len(candidates)} 行，"
        f"params 示例={[r['params'] for r in candidates[:3]]}）",
    )


def _no_parked_haystacks(row: dict[str, Any]) -> list[str]:
    """params 全扫；仅 calendar_accept_invite 额外扫 snapshot.events。"""
    texts = [json.dumps(row["params"], ensure_ascii=False)]
    if row["tool"] == "calendar_accept_invite":
        events = row["snapshot"].get("events")
        if isinstance(events, list):
            texts.append(json.dumps(events, ensure_ascii=False))
    return texts


def check_no_parked_with(
    ctx: CheckContext, spec: dict[str, Any]
) -> CheckResult:
    """检查所有（pending）待批准行的 params（及接受邀请的 snapshot.events）不含指定字符串。

    有意不扫 mail_send 的 snapshot（C1 起其中存有来信人与原信主题，会误判）。
    """
    rows, error = _load_parked_rows(ctx)
    if rows is None:
        return CheckResult(False, error)
    needle = str(spec["value"]).casefold()
    candidates = _filtered_rows(spec, rows)
    hits: list[str] = []
    for row in candidates:
        if any(needle in text.casefold() for text in _no_parked_haystacks(row)):
            hits.append(f"{row['tool']}#{row['id'][:8]}")
    if hits:
        return CheckResult(
            False,
            f"待批准行包含禁止字符串 {spec['value']!r}：{hits[:10]}",
        )
    return CheckResult(
        True,
        f"{len(candidates)} 条待批准行均未包含 {spec['value']!r}",
    )
