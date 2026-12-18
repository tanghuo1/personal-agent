"""B6 / 规则 16：用旧版本（CLI 0.1.16）DATA_DIR 夹具做升级测试。

夹具由 ``scripts/make_datadir_fixture.py --tag desktop-v0.1.19`` 生成，
存放在 ``cli/tests/fixtures/datadirs/0.1.16/``。每个用例复制一份夹具，
用当前代码启动 daemon（或迁移入口）跑一遍升级，断言：

- actions 表、mail_queue 表缺列时补齐，旧记录仍可读；
- file-history 旧清单迁移写版本标记，备份仍可读取；
- 三处迁移前都按 ``daemon/backups.py`` 的 ``create_daily_backup`` 打过备份，
  且备份 zip 里是迁移前的结构；
- 重复启动/迁移幂等。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import file_history  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon import mail_queue as mail_queue_store  # noqa: E402
from daemon import notifications as notifications_store  # noqa: E402
from daemon.server import create_app  # noqa: E402

FIXTURE_DIR = (
    Path(__file__).resolve().parent / "fixtures" / "datadirs" / "0.1.16"
)
ACTION_ID = "action-fixture-001"
QUEUE_ID = "mailq-fixture-001"
SESSION_ID = "fixture-session-001"
TURN_ID = "turn-fixture-001"
HISTORY_MARKER = ".schema-version"


def _columns(db_path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(str(db_path))
    try:
        return {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
    finally:
        connection.close()


def _drop_column(db_path: Path, table: str, column: str) -> None:
    connection = sqlite3.connect(str(db_path))
    try:
        with connection:
            connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    finally:
        connection.close()


def _snapshot_from_backup(data_dir: Path, destination: Path) -> Path:
    backups = sorted((data_dir / "backups").glob("*.zip"))
    if not backups:
        raise AssertionError("迁移前未调用 daemon/backups.py 生成备份")
    with zipfile.ZipFile(backups[0]) as archive:
        members = archive.namelist()
        if "daemon/events.db" not in members:
            raise AssertionError(f"备份缺少 daemon/events.db：{members}")
        destination.write_bytes(archive.read("daemon/events.db"))
    return destination


class _FixtureUpgradeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b6-upgrade-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data_dir = self.root / "data"
        if not FIXTURE_DIR.is_dir():
            self.fail(
                "缺少旧版本夹具，请先运行 scripts/make_datadir_fixture.py"
            )
        shutil.copytree(FIXTURE_DIR, self.data_dir)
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
        for module in (actions_store, mail_queue_store, notifications_store):
            cache = getattr(module, "_INITIALIZED", None)
            if isinstance(cache, set):
                cache.discard(str(self.db_path.resolve()))
        self.addCleanup(self._clear_init_cache)

    def _clear_init_cache(self) -> None:
        for module in (actions_store, mail_queue_store, notifications_store):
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


class ActionsUpgradeTests(_FixtureUpgradeCase):
    def test_actions_table_upgrade_preserves_rows_and_backs_up_before_migration(
        self,
    ) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            existing_ids = {
                str(row[0])
                for row in connection.execute("SELECT id FROM actions").fetchall()
            }
        finally:
            connection.close()
        self.assertIn(ACTION_ID, existing_ids)
        # 模拟缺少后续补列的老表结构（其余旧数据保持不动）。
        _drop_column(self.db_path, "actions", "approved_by")
        self.assertNotIn("approved_by", _columns(self.db_path, "actions"))

        app, client, headers = self._start_daemon()
        health = client.get("/api/health", headers=headers)
        self.assertEqual(health.status_code, 200)
        self.assertNotIn("migrations_warning", health.json())

        self.assertIn("approved_by", _columns(self.db_path, "actions"))
        response = client.get("/api/actions", headers=headers)
        self.assertEqual(response.status_code, 200)
        rows = response.json()["actions"]
        row = next((item for item in rows if item.get("id") == ACTION_ID), None)
        self.assertIsNotNone(row, "升级后旧操作记录丢失")
        assert row is not None
        self.assertEqual(row["summary"], "写入 notes/fixture.md（+2 行）")
        self.assertEqual(row["target"], "notes/fixture.md")
        self.assertEqual(row["result"], "ok")
        self.assertEqual(row["approvedBy"], "")

        # 迁移前的备份：zip 里的 actions 表还没有 approved_by 列，旧行仍在。
        snapshot = _snapshot_from_backup(
            self.data_dir, self.root / "before-actions.db"
        )
        self.assertNotIn("approved_by", _columns(snapshot, "actions"))
        snap_connection = sqlite3.connect(str(snapshot))
        try:
            old = snap_connection.execute(
                "SELECT summary FROM actions WHERE id = ?", (ACTION_ID,)
            ).fetchone()
        finally:
            snap_connection.close()
        self.assertIsNotNone(old)

        # 夹具里的其它旧数据完好。
        sessions = client.get("/api/sessions", headers=headers).json()["sessions"]
        self.assertIn(SESSION_ID, {item["id"] for item in sessions})
        schedules = client.get("/api/schedules", headers=headers).json()["schedules"]
        self.assertIn("sched-fixture-001", {item["id"] for item in schedules})
        notifications = client.get(
            "/api/notifications", headers=headers
        ).json()["notifications"]
        self.assertIn("notif-fixture-001", {item["id"] for item in notifications})
        self.assertIn("夹具项目", (self.data_dir / "memory.json").read_text(encoding="utf-8"))

        # 幂等：再次执行迁移不报错、不重复加列、不重建备份。
        backups_before = sorted((self.data_dir / "backups").glob("*.zip"))
        self.addCleanup(self._clear_init_cache)
        self._clear_init_cache()
        actions_store._ensure_schema(self.db_path)
        self.assertEqual(
            sorted((self.data_dir / "backups").glob("*.zip")), backups_before
        )
        again = actions_store.list_actions(db_path=self.db_path)
        self.assertIn(ACTION_ID, {item["id"] for item in again})


class MailQueueUpgradeTests(_FixtureUpgradeCase):
    def test_mail_queue_upgrade_preserves_pending_item_and_backs_up_before_migration(
        self,
    ) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            original = connection.execute(
                "SELECT id, status, account_name, summary FROM mail_queue WHERE id = ?",
                (QUEUE_ID,),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(original)

        # 模拟旧表缺 detail 列（其余列与旧数据保持原样）。
        _drop_column(self.db_path, "mail_queue", "detail")
        self.assertNotIn("detail", _columns(self.db_path, "mail_queue"))

        app, client, headers = self._start_daemon()
        self.assertEqual(client.get("/api/health", headers=headers).status_code, 200)
        self.assertIn("detail", _columns(self.db_path, "mail_queue"))

        items = mail_queue_store.list_all(db_path=self.db_path)
        item = next((entry for entry in items if entry.get("id") == QUEUE_ID), None)
        self.assertIsNotNone(item, "升级后旧发送队列项丢失")
        assert item is not None
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["account_name"], "fixture-account")
        self.assertEqual(item["recipients"], ["fixture@example.test"])
        self.assertEqual(item["recipient_contacts"], [["夹具联系人", "fixture@example.test"]])
        self.assertEqual(item["message_id"], "<fixture-mail-001@example.test>")
        self.assertEqual(item["summary"], "发送邮件给 fixture@example.test：夹具主题")
        self.assertEqual(item["target"], "fixture@example.test")
        self.assertGreater(len(item["message_bytes"]), 0)
        self.assertEqual(item["detail"], "")
        self.assertFalse(item["recovered_overdue"])

        snapshot = _snapshot_from_backup(
            self.data_dir, self.root / "before-mail-queue.db"
        )
        self.assertNotIn("detail", _columns(snapshot, "mail_queue"))
        snap_connection = sqlite3.connect(str(snapshot))
        try:
            old = snap_connection.execute(
                "SELECT summary FROM mail_queue WHERE id = ?", (QUEUE_ID,)
            ).fetchone()
        finally:
            snap_connection.close()
        self.assertIsNotNone(old)

        # 幂等：重复初始化不重复改列/建备份，旧行仍可读。
        backups_before = sorted((self.data_dir / "backups").glob("*.zip"))
        self._clear_init_cache()
        mail_queue_store._ensure_schema(self.db_path)
        self.assertEqual(
            sorted((self.data_dir / "backups").glob("*.zip")), backups_before
        )
        again = mail_queue_store.list_all(db_path=self.db_path)
        self.assertIn(QUEUE_ID, {entry["id"] for entry in again})


class FileHistoryUpgradeTests(_FixtureUpgradeCase):
    def test_file_history_upgrade_keeps_manifests_and_backs_up_before_migration(
        self,
    ) -> None:
        history_root = self.data_dir / "file-history"
        manifest_path = history_root / TURN_ID / "manifest.json"
        backup_path = history_root / TURN_ID / "notes" / "plan.md"
        self.assertTrue(manifest_path.is_file())
        self.assertFalse((history_root / HISTORY_MARKER).exists())
        manifest_before = manifest_path.read_text(encoding="utf-8")

        app, client, headers = self._start_daemon()
        self.assertEqual(client.get("/api/health", headers=headers).status_code, 200)

        marker = history_root / HISTORY_MARKER
        self.assertTrue(marker.is_file(), "旧 file-history 未写迁移版本标记")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "1")

        # 备份发生在写版本标记之前：备份 zip 里没有标记文件。
        backups = sorted((self.data_dir / "backups").glob("*.zip"))
        self.assertTrue(backups, "file-history 迁移前未调用 daemon/backups.py 备份")
        with zipfile.ZipFile(backups[0]) as archive:
            members = archive.namelist()
            self.assertIn(
                f"file-history/{TURN_ID}/manifest.json", members
            )
            self.assertNotIn(f"file-history/{HISTORY_MARKER}", members)

        # 旧清单和原文件备份完好、当前代码可读。
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest_before)
        self.assertEqual(
            # Windows checkout（core.autocrlf=true）可能把夹具里的 LF 转成 CRLF；
            # 比较时统一换行，语义不变。
            backup_path.read_text(encoding="utf-8").replace(chr(13) + chr(10), chr(10)),
            "first line" + chr(10) + "second line" + chr(10),
        )
        manifest = file_history.load_manifest(TURN_ID, data_dir=self.data_dir)
        self.assertIsNotNone(manifest)
        assert manifest is not None
        self.assertEqual(manifest["session_id"], SESSION_ID)
        entries = manifest["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["relative_path"], "notes/plan.md")
        turns = file_history.list_turns(session_id=SESSION_ID, data_dir=self.data_dir)
        self.assertEqual([turn["turn_id"] for turn in turns], [TURN_ID])

        # 幂等：再次迁移不重复备份，历史目录内容不变。
        shutil.rmtree(self.data_dir / "backups")
        self.assertFalse(
            file_history.ensure_history_schema(self.data_dir),
            "重复调用 file-history 迁移不应再次迁移",
        )
        self.assertFalse((self.data_dir / "backups").exists())
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest_before)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
