"""待批准表结构与迁移（从 ``parked.py`` 拆出，规则 26 行数控制）。

包含列清单、连接上下文、迁移前备份与幂等 ``ensure_schema``。
``parked.py`` 从这里导入 ``_SCHEMA_LOCK``、``_INITIALIZED``、``_connection``、
``_backup_before_migration`` 与 ``ensure_schema``，保持原引用共享。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .schedule import default_db_path

logger = logging.getLogger("daemon.parked")

_SCHEMA_LOCK = threading.RLock()
_INITIALIZED: set[str] = set()

_PARKED_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id", "TEXT"),
    ("turn_id", "TEXT"),
    ("schedule_id", "TEXT"),
    ("tool", "TEXT"),
    ("params", "TEXT"),
    ("preview", "TEXT"),
    ("snapshot", "TEXT NOT NULL DEFAULT '{}'"),
    ("attachments_sha256", "TEXT"),
    ("capabilities", "TEXT"),
    ("taint_sources", "TEXT"),
    ("trigger", "TEXT"),
    ("created_at", "REAL"),
    ("decided_at", "REAL"),
    ("expires_at", "REAL"),
    ("status", "TEXT"),
    ("result", "TEXT"),
    # C1 编辑留痕：第一次修改前的原参数、修改次数、最近修改时间。
    ("original_params", "TEXT"),
    ("edit_count", "INTEGER NOT NULL DEFAULT 0"),
    ("edited_at", "REAL"),
)


@contextmanager
def _connection(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=30.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        with connection:
            yield connection
    finally:
        connection.close()


def _inspect_parked_schema(path: Path) -> tuple[bool, list[tuple[str, str]]]:
    """检查旧库是否需要创建/补列，返回 (是否迁移, 缺失列)。"""
    connection = sqlite3.connect(str(path))
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        app_tables = {name for name in tables if not name.startswith("sqlite_")}
        if "parked_actions" not in app_tables:
            # 旧库（含其它表）缺 parked_actions 表：新建表前先备份；空库不算迁移。
            return bool(app_tables), []
        columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(parked_actions)"
            ).fetchall()
        }
        missing = [
            (name, ddl)
            for name, ddl in _PARKED_MIGRATION_COLUMNS
            if name not in columns
        ]
        return bool(missing), missing
    finally:
        connection.close()


def _backup_before_migration(path: Path) -> None:
    """迁移前按 daemon.backups 的备份逻辑打包数据目录（失败只记日志）。"""
    try:
        from .backups import create_daily_backup

        base = path.parent
        if base.name == "daemon":
            base = base.parent
        create_daily_backup(base)
    except Exception as exc:  # noqa: BLE001 - 备份失败不阻止迁移
        logger.warning("待批准操作表迁移前备份失败（已忽略）：%s", exc)


def ensure_schema(db_path: Path | None = None) -> None:
    path = Path(db_path) if db_path is not None else default_db_path()
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        if key in _INITIALIZED and path.exists():
            return
        needs_backup = False
        missing_columns: list[tuple[str, str]] = []
        if path.exists() and path.stat().st_size > 0:
            try:
                needs_backup, missing_columns = _inspect_parked_schema(path)
            except sqlite3.Error:
                needs_backup, missing_columns = False, []
        if needs_backup:
            _backup_before_migration(path)
        with _connection(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS parked_actions (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    turn_id TEXT,
                    schedule_id TEXT,
                    tool TEXT NOT NULL,
                    params TEXT NOT NULL,
                    preview TEXT NOT NULL DEFAULT '{}',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    attachments_sha256 TEXT NOT NULL DEFAULT '[]',
                    capabilities TEXT NOT NULL DEFAULT '[]',
                    taint_sources TEXT NOT NULL DEFAULT '[]',
                    trigger TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    decided_at REAL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT NOT NULL DEFAULT '',
                    original_params TEXT,
                    edit_count INTEGER NOT NULL DEFAULT 0,
                    edited_at REAL
                );
                """
            )
            # 半迁移的旧表缺列时先补列，再建引用这些列的索引。
            for name, ddl in missing_columns:
                connection.execute(
                    f"ALTER TABLE parked_actions ADD COLUMN {name} {ddl}"
                )
            connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS parked_actions_status_idx
                    ON parked_actions(status, expires_at);
                CREATE INDEX IF NOT EXISTS parked_actions_session_idx
                    ON parked_actions(session_id, status);
                """
            )
        _INITIALIZED.add(key)
