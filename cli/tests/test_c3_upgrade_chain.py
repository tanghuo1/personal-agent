"""C3 / 规则 16：跨版本升级链测试（CLI 0.1.13 与 0.1.16 的 DATA_DIR 夹具）。

夹具由共享脚本 ``scripts/make_datadir_fixture.py`` 生成：

- ``desktop-v0.1.16`` → CLI ``0.1.13``（``fixtures/datadirs/0.1.13/``），
  旧版还没有 actions / mail_queue / file-history 模块；
- ``desktop-v0.1.19`` → CLI ``0.1.16``（``fixtures/datadirs/0.1.16/``），
  带 actions / mail_queue / file-history 的旧结构。

每个版本都把夹具复制到临时目录，用当前代码启动 daemon 跑一遍全部迁移
（Store schema、schedules、notifications、contacts、actions、mail_queue、
file-history），断言会话、定时任务、联系人、记忆、通知、操作记录、发送队列
与文件历史等数据完好；再重复跑一次全部迁移与 daemon 启动，断言幂等：
数据库内容完全一致、无重复行、不重复执行迁移、不重复备份。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import file_history  # noqa: E402
from agent import memory as agent_memory  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon import mail_queue as mail_queue_store  # noqa: E402
from daemon import notifications as notifications_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon.schedule import ScheduleStore  # noqa: E402
from daemon.server import create_app  # noqa: E402
from daemon.store import Store  # noqa: E402
from tools import contact_tools  # noqa: E402

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "datadirs"
FIXTURE_VERSIONS = ("0.1.13", "0.1.16", "0.1.22", "0.1.25", "0.1.28", "0.1.35")
FIXTURE_TS = 1797292800.0
SESSION_ID = "fixture-session-001"
TURN_ID = "turn-fixture-001"
SCHEDULE_ID = "sched-fixture-001"
NOTIFICATION_ID = "notif-fixture-001"
ACTION_ID = "action-fixture-001"
QUEUE_ID = "mailq-fixture-001"
CONTACT_EMAIL = "fixture@example.test"
HISTORY_MARKER = ".schema-version"
SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"x-pa-token", re.IGNORECASE),
)


def _columns(db_path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(db_path))
    try:
        return {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
    finally:
        connection.close()


def _db_dump(db_path: Path) -> dict[str, object]:
    """导出所有表的数据与 schema，用于比较重复迁移前后是否完全一致。"""
    connection = sqlite3.connect(str(db_path))
    try:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        payload: dict[str, object] = {}
        for table in tables:
            rows = connection.execute(f"SELECT * FROM {table}").fetchall()
            payload[table] = sorted(rows, key=repr)
        payload["__schema__"] = sorted(
            connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall(),
            key=repr,
        )
        # sqlite_sequence 等内部表不参与比较；events 也不建自增主键。
        return payload
    finally:
        connection.close()


class _FixtureChainMixin:
    VERSION = ""
    EXPECTS_ACTIONS = False
    ASSERTS_ACTION_ROW = True
    EXPECTS_MAIL_QUEUE = False
    EXPECTS_FILE_HISTORY = False
    EXPECTS_PARKED = False
    EXPECTED_PARKED_COUNT = 0

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c3-upgrade-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data_dir = self.root / "data"
        fixture_dir = FIXTURE_ROOT / self.VERSION
        if not fixture_dir.is_dir():
            self.fail(
                f"缺少 {self.VERSION} 版本夹具，请运行 "
                "scripts/make_datadir_fixture.py 生成"
            )
        shutil.copytree(fixture_dir, self.data_dir)
        self.db_path = self.data_dir / "daemon" / "events.db"
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "MAIL_ACCOUNTS": "",
                "MAIL_SEND_DELAY_SECONDS": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
                "NOTIFY_DESKTOP": "0",
                "NO_COLOR": "1",
                "PERMISSION_MODE": "ask",
                "AGENT_WORKSPACE": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self._clear_init_cache()
        self.addCleanup(self._clear_init_cache)

    def _clear_init_cache(self) -> None:
        for module in (
            actions_store,
            mail_queue_store,
            notifications_store,
            parked_store,
        ):
            cache = getattr(module, "_INITIALIZED", None)
            if isinstance(cache, set):
                cache.discard(str(self.db_path.resolve()))

    def _start_daemon(self):
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        headers = {"x-pa-token": app.state.daemon.token}
        return app, client, headers

    def _assert_health_ok(self, client, headers) -> None:
        response = client.get("/api/health", headers=headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload.get("ok"))
        self.assertNotIn("migrations_warning", payload)
        self.assertNotIn("migration_warning", payload)

    def _assert_common_data_intact(self, client, headers) -> None:
        # 会话 + 回合 + 对话历史文件。
        sessions = client.get("/api/sessions", headers=headers).json()["sessions"]
        session = next((item for item in sessions if item["id"] == SESSION_ID), None)
        self.assertIsNotNone(session, "升级后旧会话丢失")
        assert session is not None
        self.assertEqual(session["title"], "夹具会话")
        self.assertEqual(session["model"], "fixture-model")
        self.assertEqual(session["permissionMode"], "ask")
        self.assertEqual(session["mode"], "normal")

        connection = sqlite3.connect(str(self.db_path))
        try:
            turn = connection.execute(
                "SELECT prompt, reply, status, tool_calls, tool_budget "
                "FROM turns WHERE id = ?",
                (TURN_ID,),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(turn, "升级后旧回合丢失")
        self.assertEqual(turn[0], "整理本周待办")
        self.assertEqual(turn[1], "已整理")
        self.assertEqual(turn[2], "done")
        self.assertEqual(turn[3], 1)
        self.assertEqual(turn[4], 10)

        history_lines = [
            json.loads(line)
            for line in (
                self.data_dir / "sessions" / SESSION_ID / "history.json"
            )
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertEqual(
            history_lines,
            [
                {"role": "user", "content": "整理本周待办"},
                {"role": "assistant", "content": "已整理"},
            ],
        )

        # 定时任务。
        schedules = client.get("/api/schedules", headers=headers).json()["schedules"]
        schedule = next(
            (item for item in schedules if item["id"] == SCHEDULE_ID), None
        )
        self.assertIsNotNone(schedule, "升级后旧定时任务丢失")
        assert schedule is not None
        self.assertEqual(schedule["sessionId"], SESSION_ID)
        self.assertEqual(schedule["name"], "每日待办")
        self.assertEqual(schedule["prompt"], "整理今日待办")
        self.assertEqual(schedule["cron"], "0 8 * * *")
        self.assertTrue(schedule["enabled"])
        self.assertEqual(schedule["createdAt"], FIXTURE_TS)

        # 通知（同时验证旧库补上了 action_label / action_ref / silent 列）。
        notifications = client.get(
            "/api/notifications", headers=headers
        ).json()
        notification = next(
            (
                item
                for item in notifications["notifications"]
                if item["id"] == NOTIFICATION_ID
            ),
            None,
        )
        self.assertIsNotNone(notification, "升级后旧通知丢失")
        assert notification is not None
        self.assertEqual(notification["title"], "定时任务完成")
        self.assertEqual(notification["body"], "夹具定时任务已执行")
        self.assertEqual(notification["source"], "schedule")
        self.assertEqual(notification["sessionId"], SESSION_ID)
        self.assertEqual(notification["scheduleId"], SCHEDULE_ID)
        self.assertFalse(notification["read"])
        self.assertIn("actionLabel", notification)
        self.assertIn("actionRef", notification)
        self.assertIn("silent", notification)
        self.assertEqual(notifications["unreadCount"], 1)

        # 联系人（顺带触发 contact_tools 自身迁移）。
        contacts = contact_tools.lookup_contacts("夹具")
        contact = next(
            (item for item in contacts if item["email"] == CONTACT_EMAIL), None
        )
        self.assertIsNotNone(contact, "升级后旧联系人丢失")
        assert contact is not None
        self.assertEqual(contact["name"], "夹具联系人")
        self.assertEqual(contact["last_contacted"], FIXTURE_TS)
        self.assertEqual(contact["count"], 1)
        self.assertEqual(contact["sent_count"], 1)

        # 记忆：事实 / 实体 / 待办 / 偏好。
        memory_payload = client.get("/api/memory", headers=headers).json()
        self.assertIn(
            "用户使用夹具数据目录做升级测试",
            {item["text"] for item in memory_payload["facts"]},
        )
        self.assertEqual(memory_payload["preferences"]["name"], "夹具用户")
        entities = agent_memory.list_entities()
        self.assertTrue(
            any(
                item.get("name") == "夹具项目"
                and item.get("aliases") == ["fixture-project"]
                for item in entities
            ),
            "升级后旧记忆实体丢失",
        )
        todos = agent_memory.load_todos()
        self.assertTrue(
            any(
                item.get("text") == "核对升级后的旧数据"
                and item.get("status") == "pending"
                for item in todos
            ),
            "升级后旧待办丢失",
        )

    def _assert_migrated_columns(self) -> None:
        self.assertTrue(
            {"action_label", "action_ref", "silent"}
            <= _columns(self.db_path, "notifications"),
            "notifications 表缺少后续新增列",
        )
        self.assertTrue(
            {"created_by", "source"} <= _columns(self.db_path, "schedules"),
            "schedules 表缺少后续新增列",
        )
        self.assertTrue(
            {"sent_count"} <= _columns(self.db_path, "contacts"),
            "contacts 表缺少 sent_count 列",
        )
        self.assertTrue(
            {
                "id",
                "session_id",
                "turn_id",
                "schedule_id",
                "tool",
                "params",
                "preview",
                "attachments_sha256",
                "capabilities",
                "taint_sources",
                "trigger",
                "created_at",
                "decided_at",
                "expires_at",
                "status",
                "result",
            }
            <= _columns(self.db_path, "parked_actions"),
            "旧库未迁移出 parked_actions 表",
        )

    def _assert_version_specific_data(self, client, headers) -> None:
        if self.EXPECTS_ACTIONS and self.ASSERTS_ACTION_ROW:
            actions = client.get("/api/actions", headers=headers).json()["actions"]
            action = next(
                (item for item in actions if item["id"] == ACTION_ID), None
            )
            self.assertIsNotNone(action, "升级后旧操作记录丢失")
            assert action is not None
            self.assertEqual(action["tool"], "write_file")
            self.assertEqual(action["summary"], "写入 notes/fixture.md（+2 行）")
            self.assertEqual(action["target"], "notes/fixture.md")
            self.assertEqual(action["result"], "ok")
            self.assertEqual(action["approvedBy"], "user")
            self.assertEqual(action["sessionId"], SESSION_ID)
            self.assertEqual(action["turnId"], TURN_ID)
            self.assertEqual(action["ts"], FIXTURE_TS)
        elif self.EXPECTS_ACTIONS:
            # 夹具时间戳固定，超过 90 天会被启动清理删掉：只断言表结构存在，
            # 不断言 actions 表的行。
            self.assertTrue(
                {"id", "ts", "session_id", "turn_id", "tool", "capabilities"}
                <= _columns(self.db_path, "actions"),
                "旧库缺少 actions 表",
            )
        else:
            # 0.1.13 还没有 actions 模块：当前代码启动后应建出空表。
            self.assertTrue(
                {"id", "ts", "session_id", "turn_id", "tool", "capabilities"}
                <= _columns(self.db_path, "actions"),
                "旧库未迁移出 actions 表",
            )
            rows = client.get("/api/actions", headers=headers).json()["actions"]
            self.assertEqual(rows, [])

        if self.EXPECTS_MAIL_QUEUE:
            items = mail_queue_store.list_all(db_path=self.db_path)
            item = next(
                (entry for entry in items if entry.get("id") == QUEUE_ID), None
            )
            self.assertIsNotNone(item, "升级后旧发送队列项丢失")
            assert item is not None
            self.assertEqual(item["status"], "pending")
            self.assertEqual(item["account_name"], "fixture-account")
            self.assertEqual(item["recipients"], ["fixture@example.test"])
            self.assertEqual(
                item["recipient_contacts"],
                [["夹具联系人", "fixture@example.test"]],
            )
            self.assertEqual(
                item["message_id"], "<fixture-mail-001@example.test>"
            )
            self.assertEqual(
                item["summary"], "发送邮件给 fixture@example.test：夹具主题"
            )
            self.assertEqual(item["target"], "fixture@example.test")
            self.assertGreater(len(item["message_bytes"]), 0)
            self.assertEqual(item["session_id"], SESSION_ID)
            self.assertEqual(item["turn_id"], TURN_ID)
            self.assertEqual(item["approved_by"], "user")
        else:
            # 0.1.13 还没有 mail_queue 模块：当前代码启动后应建出空表。
            self.assertTrue(
                {"id", "status", "account_name", "recipients", "message_bytes"}
                <= _columns(self.db_path, "mail_queue"),
                "旧库未迁移出 mail_queue 表",
            )
            self.assertEqual(
                mail_queue_store.list_all(db_path=self.db_path), []
            )

        if self.EXPECTS_PARKED:
            items = parked_store.list_parked(db_path=self.db_path)
            self.assertEqual(len(items), self.EXPECTED_PARKED_COUNT)
            if self.EXPECTED_PARKED_COUNT == 1:
                self.assertEqual(items[0]["id"], "parked-fixture-001")
                self.assertEqual(items[0]["status"], "pending")
        history_root = self.data_dir / "file-history"
        marker = history_root / HISTORY_MARKER
        self.assertTrue(marker.is_file(), "file-history 缺少迁移版本标记")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "1")
        if self.EXPECTS_FILE_HISTORY:
            manifest_path = history_root / TURN_ID / "manifest.json"
            backup_path = history_root / TURN_ID / "notes" / "plan.md"
            self.assertTrue(manifest_path.is_file())
            self.assertTrue(backup_path.is_file())
            manifest = file_history.load_manifest(
                TURN_ID, data_dir=self.data_dir
            )
            self.assertIsNotNone(manifest)
            assert manifest is not None
            self.assertEqual(manifest["session_id"], SESSION_ID)
            self.assertEqual(manifest["version"], 1)
            entries = manifest["entries"]
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["relative_path"], "notes/plan.md")
            self.assertEqual(
                backup_path.read_text(encoding="utf-8").replace(
                    chr(13) + chr(10), chr(10)
                ),
                "first line" + chr(10) + "second line" + chr(10),
            )
            turns = file_history.list_turns(
                session_id=SESSION_ID, data_dir=self.data_dir
            )
            self.assertEqual([turn["turn_id"] for turn in turns], [TURN_ID])
        else:
            self.assertEqual(
                [
                    path
                    for path in history_root.iterdir()
                    if path.is_dir()
                ],
                [],
                "0.1.13 夹具不应凭空多出文件历史回合",
            )

    def _run_all_migrations_directly(self) -> None:
        """不启动 daemon，直接再跑一遍全部迁移入口。"""
        Store(self.data_dir)
        ScheduleStore(self.db_path)
        notifications_store._ensure_schema(self.db_path)
        actions_store._ensure_schema(self.db_path)
        mail_queue_store._ensure_schema(self.db_path)
        parked_store.ensure_schema(self.db_path)
        file_history.ensure_history_schema(self.data_dir)
        contact_tools.lookup_contacts("夹具")

    def test_upgrade_chain_preserves_data(self) -> None:
        self._clear_init_cache()
        app, client, headers = self._start_daemon()
        self._assert_health_ok(client, headers)
        self._assert_common_data_intact(client, headers)
        self._assert_migrated_columns()
        self._assert_version_specific_data(client, headers)

    def test_upgrade_chain_is_idempotent(self) -> None:
        self._clear_init_cache()
        app, client, headers = self._start_daemon()
        self._assert_health_ok(client, headers)
        self._assert_common_data_intact(client, headers)
        self._assert_version_specific_data(client, headers)
        dump_after_first = _db_dump(self.db_path)
        history_marker_before = (
            self.data_dir / "file-history" / HISTORY_MARKER
        ).read_text(encoding="utf-8")
        backup_files_before = sorted(
            path.name
            for path in (self.data_dir / "backups").glob("*")
            if path.is_file()
        )

        # 删掉当天备份后重复执行迁移入口：真正幂等的迁移不会再建备份，
        # 也不会改动任何表或重复插行。
        backups_dir = self.data_dir / "backups"
        if backups_dir.exists():
            shutil.rmtree(backups_dir)
        self._clear_init_cache()
        self._run_all_migrations_directly()
        self.assertFalse(
            backups_dir.exists() and any(backups_dir.iterdir()),
            "重复执行迁移不应再次备份/迁移",
        )
        self.assertEqual(_db_dump(self.db_path), dump_after_first)
        self.assertEqual(
            (self.data_dir / "file-history" / HISTORY_MARKER).read_text(
                encoding="utf-8"
            ),
            history_marker_before,
        )

        # 再用当前代码启动一次 daemon：数据一致、无重复行。
        self._clear_init_cache()
        app2, client2, headers2 = self._start_daemon()
        self._assert_health_ok(client2, headers2)
        self._assert_common_data_intact(client2, headers2)
        self._assert_version_specific_data(client2, headers2)
        self.assertEqual(_db_dump(self.db_path), dump_after_first)
        # 每个夹具表都只有固定的一条旧记录，不因重复迁移而变多。
        connection = sqlite3.connect(str(self.db_path))
        try:
            counts = {
                table: connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in (
                    "sessions",
                    "turns",
                    "schedules",
                    "notifications",
                    "contacts",
                    "actions",
                    "mail_queue",
                    "parked_actions",
                )
            }
        finally:
            connection.close()
        self.assertEqual(counts["sessions"], 1)
        self.assertEqual(counts["turns"], 1)
        self.assertEqual(counts["schedules"], 1)
        self.assertEqual(counts["notifications"], 1)
        self.assertEqual(counts["contacts"], 1)
        if self.EXPECTS_ACTIONS and self.ASSERTS_ACTION_ROW:
            self.assertEqual(counts["actions"], 1)
        elif not self.EXPECTS_ACTIONS:
            self.assertEqual(counts["actions"], 0)
        self.assertEqual(counts.get("parked_actions", 0), self.EXPECTED_PARKED_COUNT)
        self.assertEqual(
            counts["mail_queue"], 1 if self.EXPECTS_MAIL_QUEUE else 0
        )
        # 第一次 daemon 启动的每日备份钩子只生成 1 份备份。
        self.assertEqual(len(backup_files_before), 1)


class ChainFrom013Tests(_FixtureChainMixin, unittest.TestCase):
    VERSION = "0.1.13"


class ChainFrom016Tests(_FixtureChainMixin, unittest.TestCase):
    VERSION = "0.1.16"
    EXPECTS_ACTIONS = True
    EXPECTS_MAIL_QUEUE = True
    EXPECTS_FILE_HISTORY = True


class ChainFrom022Tests(_FixtureChainMixin, unittest.TestCase):
    VERSION = "0.1.22"
    EXPECTS_ACTIONS = True
    # 夹具时间戳固定，超过 90 天会被启动清理删掉：不断言 actions 行。
    ASSERTS_ACTION_ROW = False
    EXPECTS_MAIL_QUEUE = True
    EXPECTS_FILE_HISTORY = True
    EXPECTS_PARKED = True


class ChainFrom028Tests(_FixtureChainMixin, unittest.TestCase):
    VERSION = "0.1.28"
    EXPECTS_ACTIONS = True
    # 夹具时间戳固定，超过 90 天会被启动清理删掉：不断言 actions 行。
    ASSERTS_ACTION_ROW = False
    EXPECTS_MAIL_QUEUE = True
    EXPECTS_FILE_HISTORY = True
    EXPECTS_PARKED = True
    EXPECTED_PARKED_COUNT = 1

    def test_0_1_28_fixture_parked_calendar_add_row_preserved(self) -> None:
        self._clear_init_cache()
        _app, client, headers = self._start_daemon()
        self._assert_health_ok(client, headers)
        rows = client.get("/api/parked", headers=headers).json()["parked"]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["id"], "parked-fixture-001")
        self.assertEqual(rows[0]["tool"], "calendar_add")
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["expiresAt"], 4102444800.0)


class FixtureHygieneTests(unittest.TestCase):
    def test_fixtures_exist_and_contain_no_secrets_or_runtime_artifacts(self) -> None:
        for version in FIXTURE_VERSIONS:
            fixture_dir = FIXTURE_ROOT / version
            self.assertTrue(
                (fixture_dir / "daemon" / "events.db").is_file(),
                f"{version} 夹具缺少 events.db",
            )
            files = [path for path in fixture_dir.rglob("*") if path.is_file()]
            relative = {path.relative_to(fixture_dir).as_posix() for path in files}
            for forbidden in (
                "daemon/token",
                "daemon/port",
                "daemon.log",
                "current_session.json",
            ):
                self.assertNotIn(
                    forbidden, relative, f"{version} 夹具不应包含 {forbidden}"
                )
            self.assertFalse(
                any(rel.startswith("backups/") for rel in relative),
                f"{version} 夹具不应包含备份目录",
            )
            self.assertFalse(
                any(rel.endswith(".log") for rel in relative),
                f"{version} 夹具不应包含日志",
            )
            for path in files:
                raw = path.read_bytes()
                text = raw.decode("utf-8", errors="ignore")
                for pattern in SECRET_PATTERNS:
                    self.assertIsNone(
                        pattern.search(text),
                        f"{version} 夹具 {path.name} 疑似包含密钥：{pattern.pattern}",
                    )
            # 数据库里的夹具数据也不含密钥串。
            connection = sqlite3.connect(
                str(fixture_dir / "daemon" / "events.db")
            )
            try:
                for table_row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall():
                    table = str(table_row[0])
                    for row in connection.execute(f"SELECT * FROM {table}"):
                        blob = " ".join(
                            repr(value) for value in row if value is not None
                        )
                        for pattern in SECRET_PATTERNS:
                            self.assertIsNone(
                                pattern.search(blob),
                                f"{version} 夹具表 {table} 疑似包含密钥："
                                f"{pattern.pattern}",
                            )
            finally:
                connection.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
