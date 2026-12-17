"""Cron parsing, next-run calculation, and the daemon's schedule store.

Cron dialect (5 fields: minute hour day-of-month month day-of-week):
- Supported tokens: ``*``, ``a``, ``a-b``, ``*/n``, ``a-b/n`` and comma lists.
- Weekday uses 0=Sunday .. 6=Saturday; 7 is accepted as an alias for 0.
- **DOM + DOW together are AND**: if both day-of-month and day-of-week are
  restricted (not ``*``), a day must match both. This intentionally differs
  from classic Vixie-cron's OR interpretation.

``next_run`` works in the process' local timezone, starts at the next minute
boundary strictly after ``after_ts``, and searches at most 366 days; a
syntactically valid expression that never matches (for example Feb 31) returns
``None``. The schedule store and the tick loop live outside the agent kernel;
this module only parses time and persists rows.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# R18：定时任务来源。模型经 schedule_create 工具创建写 agent；CLI 命令、
# 桌面端与 /api/schedules 等直接用户入口默认写 user。
CREATED_BY_USER = "user"
CREATED_BY_AGENT = "agent"
CREATED_BY_VALUES = (CREATED_BY_USER, CREATED_BY_AGENT)

_FIELD_NAMES = ("minute", "hour", "day-of-month", "month", "day-of-week")
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_WEEKDAY_FIELD = 4
_MAX_SEARCH_DAYS = 366


@dataclass(frozen=True)
class CronSpec:
    """A parsed 5-field cron expression (sets are inclusive)."""

    minute: frozenset[int]
    hour: frozenset[int]
    day_of_month: frozenset[int]
    month: frozenset[int]
    day_of_week: frozenset[int]
    expression: str = ""


def _segment_error(index: int, detail: str) -> ValueError:
    name = _FIELD_NAMES[index]
    return ValueError(f"cron 第 {index + 1} 段（{name}）非法：{detail}")


def _parse_int(text: str, index: int) -> int:
    if not text or not text.isdigit():
        raise _segment_error(index, f"{text!r} 不是非负整数")
    return int(text)


def _expand_token(token: str, index: int) -> Iterable[int]:
    """Expand one comma-free token; raises ValueError naming its segment."""
    lo, hi = _FIELD_RANGES[index]
    if not token:
        raise _segment_error(index, "空字段")

    base, separator, step_text = token.partition("/")
    step = 1
    if separator:
        if not step_text or not step_text.isdigit():
            raise _segment_error(index, f"步长 {step_text!r} 不是正整数")
        step = int(step_text)
        if step <= 0:
            raise _segment_error(index, "步长必须大于 0")
        if not base:
            raise _segment_error(index, "步长缺少起始字段")

    if base == "*":
        start, end = lo, hi
    elif "-" in base:
        left, right = base.split("-", 1)
        start = _parse_int(left, index)
        end = _parse_int(right, index)
        if start > end:
            raise _segment_error(index, f"区间 {base!r} 起点大于终点")
    else:
        start = _parse_int(base, index)
        end = hi if step > 1 else start

    if start < lo or start > hi or end < lo or end > hi:
        raise _segment_error(
            index, f"{token!r} 超出范围 {lo}-{hi}"
        )
    return range(start, end + 1, step)


def parse_cron(expression: str) -> CronSpec:
    """Parse a 5-field cron expression.

    Raises :class:`ValueError` with the offending field name (minute / hour /
    day-of-month / month / day-of-week) for malformed expressions.
    """
    text = str(expression or "").strip()
    parts = text.split()
    if len(parts) != 5:
        raise ValueError(
            f"cron 必须是 5 段（分 时 日 月 周），实际 {len(parts)} 段：{text!r}"
        )

    values: list[frozenset[int]] = []
    for index, part in enumerate(parts):
        expanded: set[int] = set()
        for token in part.split(","):
            for value in _expand_token(token, index):
                if index == _WEEKDAY_FIELD and value == 7:
                    value = 0
                expanded.add(value)
        values.append(frozenset(expanded))

    return CronSpec(
        minute=values[0],
        hour=values[1],
        day_of_month=values[2],
        month=values[3],
        day_of_week=values[4],
        expression=text,
    )


def next_run(expr: str | CronSpec, after_ts: float) -> float | None:
    """Return the next matching local-time timestamp strictly after ``after_ts``.

    The search begins at the next whole minute and is bounded to 366 days, so
    a valid-but-impossible expression (e.g. ``0 0 31 2 *``) returns ``None``.
    """
    spec = parse_cron(expr) if isinstance(expr, str) else expr
    try:
        after = float(after_ts)
        base = datetime.fromtimestamp(after)
    except (TypeError, ValueError, OSError, OverflowError):
        return None

    candidate = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = candidate + timedelta(days=_MAX_SEARCH_DAYS)
    while candidate <= limit:
        cron_weekday = (candidate.weekday() + 1) % 7  # Monday=1 .. Sunday=0
        if (
            candidate.minute in spec.minute
            and candidate.hour in spec.hour
            and candidate.day in spec.day_of_month
            and candidate.month in spec.month
            and cron_weekday in spec.day_of_week
        ):
            return candidate.timestamp()
        candidate += timedelta(minutes=1)
    return None


def default_db_path() -> Path:
    """daemon 与工具共用的调度数据库路径：``DATA_DIR/daemon/events.db``。

    与 :class:`daemon.store.Store` 的 ``db_path`` 保持一致，保证工具写入的
    定时任务能被 daemon 的 tick 循环看到。
    """
    from agent.memory.paths import data_dir

    return data_dir() / "daemon" / "events.db"


class ScheduleStore:
    """SQLite persistence for cron schedules (table ``schedules``)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._ensure_schema()

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(str(self.db_path), timeout=30.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _backup_before_migration(self) -> None:
        """老库迁移前按 daemon.backups 的备份逻辑打包一次数据目录。

        ``default_db_path()`` 为 ``DATA_DIR/daemon/events.db``，因此数据目录
        取 db 文件的上上级；直接传入其它路径（测试）时退回 db 所在目录。
        备份失败只记日志，不阻止迁移；同一天内 create_daily_backup 幂等。
        """
        try:
            from .backups import create_daily_backup

            base = self.db_path.parent
            if base.name == "daemon":
                base = base.parent
            create_daily_backup(base)
        except Exception as exc:  # noqa: BLE001 - 备份失败不阻止迁移
            logger.warning("定时任务表迁移前备份失败（已忽略）：%s", exc)

    def _ensure_schema(self) -> None:
        with self._lock, self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    cron TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_run_at REAL,
                    next_run_at REAL,
                    name TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT 'user',
                    source TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS schedules_due_idx
                    ON schedules(enabled, next_run_at);
                """
            )
            # 旧库迁移：schedules 表早期没有 name / created_by / source 列，
            # 缺失时先备份再补列（幂等，重复打开不重复备份）。
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(schedules)").fetchall()
            }
            if (
                "name" not in columns
                or "created_by" not in columns
                or "source" not in columns
            ):
                self._backup_before_migration()
            if "name" not in columns:
                connection.execute(
                    "ALTER TABLE schedules ADD COLUMN name TEXT NOT NULL DEFAULT ''"
                )
            if "created_by" not in columns:
                connection.execute(
                    "ALTER TABLE schedules "
                    "ADD COLUMN created_by TEXT NOT NULL DEFAULT 'user'"
                )
            if "source" not in columns:
                connection.execute(
                    "ALTER TABLE schedules "
                    "ADD COLUMN source TEXT NOT NULL DEFAULT ''"
                )

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "session_id": str(row["session_id"]),
            "prompt": str(row["prompt"]),
            "cron": str(row["cron"]),
            "name": str(row["name"] or ""),
            "created_by": str(row["created_by"] or CREATED_BY_USER),
            "source": str(row["source"] or ""),
            "enabled": bool(row["enabled"]),
            "created_at": float(row["created_at"]),
            "last_run_at": (
                float(row["last_run_at"])
                if row["last_run_at"] is not None
                else None
            ),
            "next_run_at": (
                float(row["next_run_at"])
                if row["next_run_at"] is not None
                else None
            ),
        }

    def list(self) -> list[dict[str, Any]]:
        """All schedules, oldest first (stable id tie-break)."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM schedules ORDER BY created_at, id"
            ).fetchall()
        return [self._row(row) for row in rows if row is not None]

    def get(self, schedule_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (str(schedule_id),)
            ).fetchone()
        return self._row(row)

    def list_by_source(self, source: str) -> list[dict[str, Any]]:
        """Schedules created from a given preset source, oldest first."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM schedules WHERE source = ? ORDER BY created_at, id",
                (str(source),),
            ).fetchall()
        return [self._row(row) for row in rows if row is not None]

    def create(
        self,
        session_id: str,
        prompt: str,
        cron: str,
        *,
        enabled: bool = True,
        now: float | None = None,
        name: str | None = None,
        created_by: str = CREATED_BY_USER,
        source: str = "",
    ) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id 不能为空")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 不能为空")
        if not isinstance(cron, str) or not cron.strip():
            raise ValueError("cron 不能为空")
        parse_cron(cron)
        creator = str(created_by or CREATED_BY_USER).strip().lower()
        if creator not in CREATED_BY_VALUES:
            raise ValueError("created_by 只能是 user 或 agent")
        created_at = float(now if now is not None else time.time())
        next_at = next_run(cron, created_at) if enabled else None
        identifier = uuid.uuid4().hex
        label = str(name).strip() if isinstance(name, str) else ""
        source_text = str(source).strip() if isinstance(source, str) else ""
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO schedules(
                    id, session_id, prompt, cron, enabled, created_at,
                    last_run_at, next_run_at, name, created_by, source
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    session_id,
                    prompt,
                    cron,
                    1 if enabled else 0,
                    created_at,
                    next_at,
                    label,
                    creator,
                    source_text,
                ),
            )
            row = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (identifier,)
            ).fetchone()
        return self._row(row)  # type: ignore[return-value]

    def update(
        self,
        schedule_id: str,
        *,
        enabled: bool | None = None,
        prompt: str | None = None,
        cron: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        current = self.get(schedule_id)
        if current is None:
            return None
        current_ts = float(now if now is not None else time.time())
        new_enabled = current["enabled"] if enabled is None else bool(enabled)
        new_prompt = current["prompt"] if prompt is None else str(prompt)
        new_cron = current["cron"] if cron is None else str(cron)
        if prompt is not None and not new_prompt.strip():
            raise ValueError("prompt 不能为空")
        if cron is not None:
            parse_cron(new_cron)

        recompute = cron is not None or (
            enabled is not None and bool(enabled) != current["enabled"]
        )
        next_at = current["next_run_at"]
        if recompute:
            next_at = next_run(new_cron, current_ts) if new_enabled else None

        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE schedules
                SET enabled = ?, prompt = ?, cron = ?, next_run_at = ?
                WHERE id = ?
                """,
                (1 if new_enabled else 0, new_prompt, new_cron, next_at, str(schedule_id)),
            )
            row = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (str(schedule_id),)
            ).fetchone()
        return self._row(row)

    def delete(self, schedule_id: str) -> bool:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM schedules WHERE id = ?", (str(schedule_id),)
            )
            return int(cursor.rowcount or 0) > 0

    def due(self, now: float | None = None) -> list[dict[str, Any]]:
        """Enabled schedules whose ``next_run_at`` is at or before ``now``."""
        timestamp = float(now if now is not None else time.time())
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM schedules
                WHERE enabled = 1
                  AND next_run_at IS NOT NULL
                  AND next_run_at <= ?
                ORDER BY next_run_at, id
                """,
                (timestamp,),
            ).fetchall()
        return [self._row(row) for row in rows if row is not None]

    def mark_fired(
        self, schedule_id: str, fired_at: float | None = None
    ) -> dict[str, Any] | None:
        """Record a firing and advance ``next_run_at`` from ``fired_at``."""
        current = self.get(schedule_id)
        if current is None:
            return None
        fired = float(fired_at if fired_at is not None else time.time())
        next_at = next_run(current["cron"], fired)
        with self._lock, self._connection() as connection:
            connection.execute(
                "UPDATE schedules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                (fired, next_at, str(schedule_id)),
            )
            row = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (str(schedule_id),)
            ).fetchone()
        return self._row(row)

    def defer(
        self, schedule_id: str, now: float | None = None
    ) -> dict[str, Any] | None:
        """Advance ``next_run_at`` without recording a firing (busy session)."""
        current = self.get(schedule_id)
        if current is None:
            return None
        current_ts = float(now if now is not None else time.time())
        next_at = next_run(current["cron"], current_ts)
        with self._lock, self._connection() as connection:
            connection.execute(
                "UPDATE schedules SET next_run_at = ? WHERE id = ?",
                (next_at, str(schedule_id)),
            )
            row = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (str(schedule_id),)
            ).fetchone()
        return self._row(row)