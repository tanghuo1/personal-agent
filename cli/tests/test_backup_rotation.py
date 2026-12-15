"""L5 每日备份轮换与 /memory export 测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from cli import commands
from daemon.backups import backups_dir, create_daily_backup


class BackupRotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pa-backup-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        (self.data_dir / "preferences.json").write_text(
            '{"name": "测试用户"}', encoding="utf-8"
        )
        (self.data_dir / "todos.json").write_text("[]", encoding="utf-8")
        (self.data_dir / "sub").mkdir()
        (self.data_dir / "sub" / "note.txt").write_text("hello", encoding="utf-8")

    def test_eight_days_keep_newest_seven(self) -> None:
        start = date(2026, 12, 1)
        for offset in range(8):
            day = start + timedelta(days=offset)
            result = create_daily_backup(self.data_dir, today=day)
            self.assertIsNotNone(result)
            self.assertEqual(result.name, f"{day.isoformat()}.zip")

        names = sorted(path.name for path in backups_dir(self.data_dir).glob("*.zip"))
        expected = [
            (start + timedelta(days=offset)).isoformat() + ".zip"
            for offset in range(1, 8)
        ]
        self.assertEqual(names, expected)
        self.assertNotIn("2026-12-01.zip", names)
        self.assertEqual(len(names), 7)

        newest = backups_dir(self.data_dir) / "2026-12-08.zip"
        with zipfile.ZipFile(newest) as archive:
            members = set(archive.namelist())
            self.assertIn("preferences.json", members)
            self.assertIn("todos.json", members)
            self.assertIn("sub/note.txt", members)
            self.assertFalse(any(name.startswith("backups/") for name in members))
            self.assertIn("测试用户", archive.read("preferences.json").decode("utf-8"))

    def test_same_day_backup_is_idempotent(self) -> None:
        day = date(2026, 12, 9)
        first = create_daily_backup(self.data_dir, today=day)
        assert first is not None
        first_stamp = first.stat().st_mtime_ns
        second = create_daily_backup(self.data_dir, today=day)
        self.assertEqual(first, second)
        self.assertEqual(second.stat().st_mtime_ns, first_stamp)
        self.assertEqual(len(list(backups_dir(self.data_dir).glob("*.zip"))), 1)

    def test_daemon_startup_runs_daily_backup(self) -> None:
        from daemon.server import create_app

        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(self.data_dir), "MAIL_ACCOUNTS": ""},
            clear=False,
        ):
            app = create_app(
                {
                    "data_dir": self.data_dir,
                    "web_dir": self.data_dir / "missing-web",
                }
            )
            self.assertTrue(
                hasattr(app.state.daemon, "backup_path")
            )
        today_zip = backups_dir(self.data_dir) / f"{date.today().isoformat()}.zip"
        self.assertTrue(today_zip.is_file())


class MemoryExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pa-memory-export-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.env = mock.patch.dict(
            os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_memory_export_writes_markdown(self) -> None:
        from agent import memory

        memory.add_fact("用户喜欢简洁回复")
        memory.add_fact("用户使用 Windows 系统")
        target = self.data_dir / "export" / "facts.md"

        output = commands.dispatch_command(f"/memory export {target}")

        self.assertIn("已导出 2 条事实", output)
        self.assertTrue(target.is_file())
        markdown = target.read_text(encoding="utf-8")
        self.assertIn("# 记忆事实导出", markdown)
        self.assertIn("事实条数：2", markdown)
        self.assertIn("fact_001", markdown)
        self.assertIn("fact_002", markdown)
        self.assertIn("用户喜欢简洁回复", markdown)
        self.assertIn("用户使用 Windows 系统", markdown)
        self.assertIn("- **fact_001**", markdown)
        self.assertIn("来源：user", markdown)

    def test_memory_export_default_path_in_data_dir(self) -> None:
        from agent import memory

        memory.add_fact("默认导出路径")
        output = commands.dispatch_command("/memory export")

        default_path = self.data_dir / "memory-export.md"
        self.assertIn(str(default_path), output)
        self.assertTrue(default_path.is_file())
        self.assertIn("默认导出路径", default_path.read_text(encoding="utf-8"))

    def test_memory_handler_registered_and_export_in_usage(self) -> None:
        self.assertIs(commands._HANDLERS["memory"], commands.cmd_memory)
        output = commands.dispatch_command("/memory unknown-sub")
        self.assertIn("export", output)


if __name__ == "__main__":
    unittest.main()
