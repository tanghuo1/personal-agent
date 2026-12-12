"""P1：SQLite schema 版本化（PRAGMA user_version）与迁移失败降级启动。

覆盖：
- 新库一次建到 ``SCHEMA_VERSION``，``user_version`` 直接是 1；
- 旧库（``user_version = 0``、首版结构）幂等升级到 1，旧数据保留；
- 重复启动不重复加列、版本号不变；
- 模拟 ALTER 抛异常：迁移失败不阻塞启动，ERROR 日志含失败步骤，
  Store 仍可用、``/api/health`` 暴露 ``migrations_warning``。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import store as store_module
from daemon.server import create_app
from daemon.store import SCHEMA_VERSION, Store


def _legacy_schema_db(path: Path) -> None:
    """写一个首版结构（user_version=0，未设版本号）的数据库。

    与 ``test_daemon_p3`` 的旧库构造一致：sessions/turns/events/approvals
    都没有后续版本新增的列，且没有 session_checkpoints 表。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                model TEXT,
                permission_mode TEXT,
                mode TEXT NOT NULL DEFAULT 'normal',
                state_version INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (0),
                updated_at REAL NOT NULL DEFAULT (0)
            );
            CREATE TABLE turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                prompt TEXT NOT NULL,
                reply TEXT,
                error TEXT,
                started_at REAL NOT NULL DEFAULT (0),
                finished_at REAL,
                UNIQUE(session_id, request_id),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE events (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                turn_id TEXT NOT NULL,
                name TEXT NOT NULL,
                ts REAL NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY(session_id, seq),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE approvals (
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
            INSERT INTO sessions(id, model, permission_mode, mode, state_version,
                                 created_at, updated_at)
            VALUES ('legacy', 'm1', 'ask', 'normal', 3, 100.0, 200.0);
            """
        )
        connection.commit()
    finally:
        connection.close()


def _user_version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0
    finally:
        connection.close()


def _columns(path: Path, table: str) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        ]
    finally:
        connection.close()


class SchemaVersionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.db_path = self.data_dir / "daemon" / "events.db"

    # -- 新库 ---------------------------------------------------------------
    def test_new_database_is_created_at_schema_version(self) -> None:
        store = Store(self.data_dir)

        self.assertEqual(_user_version(store.db_path), SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 1)
        # 新库的 CREATE 一次建到 v1：迁移时补的列也必须已经在建表语句里。
        self.assertIn("pending", _columns(store.db_path, "sessions"))
        self.assertIn("title", _columns(store.db_path, "sessions"))
        self.assertIn("archived", _columns(store.db_path, "sessions"))
        self.assertIn("tool_calls", _columns(store.db_path, "turns"))
        self.assertIn("request_fingerprint", _columns(store.db_path, "turns"))
        self.assertIn("history", _columns(store.db_path, "session_checkpoints"))
        # 新库不应触发任何迁移告警。
        self.assertIsNone(store.migration_warning)

    def test_new_database_is_usable_at_once(self) -> None:
        store = Store(self.data_dir)
        session = store.upsert_session("s1", model="m1")
        self.assertEqual(session["model"], "m1")
        turn = store.create_turn("s1", "r1", "hello")
        store.finish_turn(turn["id"], "done", reply="world")
        self.assertEqual(store.get_turn(turn["id"])["status"], "done")

    # -- 旧库升级 -----------------------------------------------------------
    def test_legacy_database_upgrades_to_version_one(self) -> None:
        _legacy_schema_db(self.db_path)
        self.assertEqual(_user_version(self.db_path), 0, "旧库构造后版本号应为 0")

        store = Store(self.data_dir)

        self.assertEqual(_user_version(self.db_path), SCHEMA_VERSION)
        self.assertIsNone(store.migration_warning)
        self.assertIn("title", _columns(self.db_path, "sessions"))
        self.assertIn("pending", _columns(self.db_path, "sessions"))
        self.assertIn("archived", _columns(self.db_path, "sessions"))
        self.assertIn("tool_calls", _columns(self.db_path, "turns"))
        self.assertIn("tool_budget", _columns(self.db_path, "turns"))
        self.assertIn("budget_exhausted", _columns(self.db_path, "turns"))
        self.assertIn("request_fingerprint", _columns(self.db_path, "turns"))
        self.assertIn("history", _columns(self.db_path, "session_checkpoints"))
        # 旧数据保留。
        legacy = store.get_session("legacy")
        assert legacy is not None
        self.assertEqual(legacy["model"], "m1")
        self.assertEqual(legacy["state_version"], 3)
        self.assertIsNone(legacy["title"])
        self.assertFalse(legacy["archived"])

    def test_repeated_startup_keeps_version_and_does_not_duplicate_columns(self) -> None:
        _legacy_schema_db(self.db_path)
        Store(self.data_dir)
        columns_after_first = _columns(self.db_path, "sessions")

        # 第二次启动：列不加、版本不变、无告警。
        store = Store(self.data_dir)
        self.assertEqual(_user_version(self.db_path), SCHEMA_VERSION)
        self.assertIsNone(store.migration_warning)
        columns_after_second = _columns(self.db_path, "sessions")
        self.assertEqual(columns_after_second, columns_after_first)
        self.assertEqual(
            len(columns_after_second), len(set(columns_after_second)),
            "重复启动后列名不应重复",
        )
        self.assertEqual(store.get_session("legacy")["model"], "m1")

    # -- 迁移失败降级 -------------------------------------------------------
    def test_migration_failure_degrades_start_with_warning(self) -> None:
        _legacy_schema_db(self.db_path)

        original = store_module._add_column_if_missing

        def fail_on_archived(connection, table, column, ddl):
            # 旧库确实缺 ``sessions.archived``：真实路径会走到 ALTER，
            # 这里让 ALTER 抛异常，模拟迁移中途失败。
            if column == "archived":
                raise sqlite3.OperationalError("simulated ALTER failure")
            return original(connection, table, column, ddl)

        with mock.patch.object(
            store_module, "_add_column_if_missing", side_effect=fail_on_archived
        ):
            with self.assertLogs("daemon.store", level="ERROR") as captured:
                store = Store(self.data_dir)

        # 1) 不抛异常，daemon 能起来；2) 警告可见且含失败步骤。
        self.assertIsNotNone(store.migration_warning)
        self.assertIn("迁移失败", store.migration_warning)
        self.assertIn("sessions.archived", store.migration_warning)
        # 3) ERROR 日志包含失败步骤。
        joined = "\n".join(captured.output)
        self.assertIn("sessions.archived", joined)
        self.assertIn("simulated ALTER failure", joined)
        # 4) 版本号不前进（下次启动会重试）。
        self.assertEqual(_user_version(self.db_path), 0)
        # 5) 失败步骤之前的迁移已生效，Store 仍可用。
        self.assertIn("pending", _columns(self.db_path, "sessions"))
        session = store.upsert_session("after-failure", model="m2")
        self.assertEqual(session["model"], "m2")
        self.assertEqual(store.get_session("legacy")["model"], "m1")
        # 6) 配置读取不受影响（降级启动不是全局故障）。
        from agent.config import get_settings

        self.assertTrue(str(get_settings().data_dir))

        # 7) 下次启动会重试并完成迁移（版本号回到 SCHEMA_VERSION）。
        retried = Store(self.data_dir)
        self.assertIsNone(retried.migration_warning)
        self.assertEqual(_user_version(self.db_path), SCHEMA_VERSION)
        self.assertIn("archived", _columns(self.db_path, "sessions"))

    def test_health_reports_migration_warning(self) -> None:
        _legacy_schema_db(self.db_path)

        original = store_module._add_column_if_missing

        def fail_on_archived(connection, table, column, ddl):
            if column == "archived":
                raise sqlite3.OperationalError("simulated ALTER failure")
            return original(connection, table, column, ddl)

        with mock.patch.object(
            store_module, "_add_column_if_missing", side_effect=fail_on_archived
        ):
            with self.assertLogs("daemon.store", level="ERROR"):
                app = create_app(
                    {
                        "data_dir": self.data_dir,
                        "web_dir": self.data_dir / "missing-web",
                    }
                )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        token = app.state.daemon.token

        response = client.get("/api/health", headers={"x-pa-token": token})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIs(payload["ok"], True)
        self.assertIn("migrations_warning", payload)
        self.assertIn("迁移失败", payload["migrations_warning"])

    def test_health_has_no_warning_for_a_healthy_database(self) -> None:
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        token = app.state.daemon.token

        payload = client.get(
            "/api/health", headers={"x-pa-token": token}
        ).json()
        self.assertEqual(set(payload), {"ok", "pid", "version", "protocol"})
        self.assertNotIn("migrations_warning", payload)


if __name__ == "__main__":
    unittest.main()
