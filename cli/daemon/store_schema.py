"""Store schema 初始化与迁移（由 :class:`daemon.store.Store` 混入）。"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent.config import get_settings

from .store_base import (
    SCHEMA_VERSION,
    SchemaMigrationError,
    _MIGRATION_STEPS,
    _add_column_if_missing,
)

logger = logging.getLogger("daemon.store")


def _store_main_module():
    from . import store as _store

    return _store


class StoreSchemaMixin:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        base = Path(data_dir) if data_dir is not None else get_settings().data_dir
        self.data_dir = base
        daemon_dir = base / "daemon"
        daemon_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = daemon_dir / "events.db"
        self._write_lock = threading.RLock()
        self._clock_lock = threading.Lock()
        self._last_stamp = 0.0
        #: 迁移失败时不抛异常：daemon 以此字段向 /api/health 暴露可见警告。
        self.migration_warning: str | None = None
        #: F7：最近一次恢复 running 轮次时生成的断点（供 daemon 发通知）。
        self.recovered_checkpoints: list[dict[str, Any]] = []
        self.create_schema()

    def _now(self) -> float:
        """Strictly increasing wall-clock stamp.

        Windows' ``time.time()`` has ~15 ms resolution, so two sessions
        touched inside the same tick would tie and make "newest first"
        ordering arbitrary. Nudging the value forward keeps the order total.
        """
        with self._clock_lock:
            stamp = time.time()
            if stamp <= self._last_stamp:
                stamp = self._last_stamp + 1e-6
            self._last_stamp = stamp
            return stamp

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create_schema(self) -> None:
        """Create the schema and migrate an existing database to v1.

        - 新库：``executescript`` 一次建到当前结构，随后直接写
          ``PRAGMA user_version = SCHEMA_VERSION``。
        - 旧库（``user_version = 0``）：先补建缺失的表，再逐列执行带
          ``PRAGMA table_info`` 守卫的迁移步骤；全部成功后写版本号。
          版本号已是最新的库也会跑一遍守卫检查（自愈被外部删掉的列），
          守卫保证不会重复加列、不会重建已有表。
        - 迁移失败：记 ERROR 日志（含失败步骤），``migration_warning``
          置为可读提示，daemon 仍继续启动（不静默、不阻塞）。
        """
        try:
            with self._write_lock, self._connection() as connection:
                self._apply_schema(connection)
        except SchemaMigrationError as exc:
            logger.error(
                "数据库 schema 迁移失败（步骤：%s）：%s",
                exc.step,
                exc.cause,
                exc_info=True,
            )
            self.migration_warning = (
                f"数据库迁移失败（步骤：{exc.step}），数据可能需要修复；"
                "本次启动已降级运行，请检查日志并备份后处理。"
            )
        except Exception as exc:  # noqa: BLE001 - 建表失败也不能阻止 daemon 启动
            logger.error("数据库 schema 初始化失败：%s", exc, exc_info=True)
            self.migration_warning = (
                f"数据库初始化失败（{exc}），数据可能需要修复；"
                "本次启动已降级运行，请检查日志并备份后处理。"
            )

    def _apply_schema(self, connection: sqlite3.Connection) -> None:
        """建表与迁移的实际执行体（异常由 :meth:`create_schema` 统一收口）。"""
        connection.execute("PRAGMA journal_mode = WAL")
        had_tables = self._has_any_app_table(connection)
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                model TEXT,
                permission_mode TEXT,
                mode TEXT NOT NULL DEFAULT 'normal',
                title TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                state_version INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (0),
                updated_at REAL NOT NULL DEFAULT (0),
                pending TEXT
            );
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                request_fingerprint TEXT,
                status TEXT NOT NULL DEFAULT 'running',
                prompt TEXT NOT NULL,
                reply TEXT,
                error TEXT,
                started_at REAL NOT NULL DEFAULT (0),
                finished_at REAL,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                tool_budget INTEGER,
                budget_exhausted INTEGER NOT NULL DEFAULT 0,
                UNIQUE(session_id, request_id),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS turns_session_idx
                ON turns(session_id, started_at);
            CREATE TABLE IF NOT EXISTS events (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                turn_id TEXT NOT NULL,
                name TEXT NOT NULL,
                ts REAL NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY(session_id, seq),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                turn_id TEXT,
                tool TEXT NOT NULL,
                params TEXT NOT NULL DEFAULT '{}',
                denial TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT,
                created_at REAL NOT NULL DEFAULT (0),
                resolved_at REAL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS approvals_session_idx
                ON approvals(session_id, status);
            CREATE TABLE IF NOT EXISTS session_checkpoints (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                last_seq INTEGER NOT NULL,
                state_version INTEGER NOT NULL,
                config TEXT NOT NULL DEFAULT '{}',
                history TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS session_checkpoints_session_idx
                ON session_checkpoints(session_id, created_at);
            CREATE TABLE IF NOT EXISTS notifications (
                id TEXT PRIMARY KEY,
                created_at REAL,
                title TEXT,
                body TEXT,
                source TEXT,
                session_id TEXT,
                read INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS notifications_unread_idx
                ON notifications(read, created_at);
            CREATE TABLE IF NOT EXISTS contacts (
                name TEXT,
                email TEXT UNIQUE,
                last_contacted REAL,
                count INTEGER
            );
            CREATE TABLE IF NOT EXISTS followup_reminders (
                item_key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                last_notified REAL NOT NULL
            );
            """
        )
        if had_tables:
            current = self._user_version(connection)
            if current > SCHEMA_VERSION:
                # 数据库来自更新版本的 daemon：不降级、不改写版本号。
                logger.warning(
                    "数据库 schema 版本 %d 高于当前支持的 %d，跳过迁移",
                    current,
                    SCHEMA_VERSION,
                )
                return
            # 迁移步骤自带列守卫：旧库（含版本号仍是 0 的库）补齐缺列；
            # 即使版本号已是最新，也做一次自愈式检查（例如列被外部工具
            # 删掉时会被补回），守卫保证不会重复加列。
            self._migrate_schema(connection)
        self._set_user_version(connection, SCHEMA_VERSION)

    @staticmethod
    def _has_any_app_table(connection: sqlite3.Connection) -> bool:
        """库里是否已有本模块的表（用于区分「新库」与「旧库」）。"""
        row = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table'
              AND name IN ('sessions', 'turns', 'events', 'approvals',
                           'session_checkpoints')
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    @staticmethod
    def _user_version(connection: sqlite3.Connection) -> int:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else 0

    @staticmethod
    def _set_user_version(connection: sqlite3.Connection, version: int) -> None:
        # PRAGMA 不支持参数绑定；版本号是本模块的整数常量。
        connection.execute(f"PRAGMA user_version = {int(version)}")

    @staticmethod
    def _migrate_schema(connection: sqlite3.Connection) -> None:
        """Add columns introduced after the first release, idempotently.

        ``CREATE TABLE IF NOT EXISTS`` never touches an existing table, so a
        database created by an older build keeps its old shape. Every column
        added later is listed in :data:`_MIGRATION_STEPS` with
        ``ALTER TABLE`` guarded by a ``PRAGMA table_info`` check, which makes
        the migration safe to run on every start. The failing step is carried
        by :class:`SchemaMigrationError` so the caller can log it.
        """
        for step, table, column, ddl in _MIGRATION_STEPS:
            try:
                _store_main_module()._add_column_if_missing(connection, table, column, ddl)
            except Exception as exc:  # noqa: BLE001 - 转成带步骤名的迁移错误
                raise SchemaMigrationError(step, exc) from exc
