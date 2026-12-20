"""第四轮 B2：邮箱配置文件读取路径不改名、损坏时通知一次、兼容 BOM。"""

from __future__ import annotations

import codecs
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from agent import config
from agent import config_mail
from daemon import notifications
from daemon.server import create_app

EXPECTED_MESSAGE = "邮箱配置文件损坏，已暂停使用，请到 设置 → 添加邮箱 处理"


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MailConfigReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b2-mail-config-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
                "NOTIFY_DESKTOP": "0",
                "OUTBOUND_PROXY": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        reset = getattr(config_mail, "reset_corrupt_mail_notifications", None)
        if reset is not None:
            reset()
            self.addCleanup(reset)
        self.accounts_file = self.data_dir / "mail_accounts.json"

    def _mail_notifications(self) -> list[dict]:
        return [
            item
            for item in notifications.list_notifications()
            if item.get("source") == "mail_config"
        ]

    def _make_daemon_client(self) -> TestClient:
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_corrupt_file_stays_in_place_across_reads_and_notifies_once(self) -> None:
        corrupt = '{"name": "oldbox", "user": "old@163.com" BROKEN'
        self.accounts_file.write_text(corrupt, encoding="utf-8")
        self._make_daemon_client()

        for _ in range(3):
            self.assertEqual(config.get_mail_accounts(), [])

        # 文件仍在原位、内容未变，也没有生成 .corrupt-* 备份。
        self.assertTrue(self.accounts_file.is_file())
        self.assertEqual(self.accounts_file.read_text(encoding="utf-8"), corrupt)
        self.assertEqual(
            sorted(self.data_dir.glob("mail_accounts.json.corrupt-*")), []
        )

        rows = self._mail_notifications()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["body"], EXPECTED_MESSAGE)
        self.assertNotIn("old@163.com", json.dumps(rows, ensure_ascii=False))

        # 同一 mtime 再读仍只有一条通知。
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": ""}, clear=False):
            self.assertEqual(config.get_mail_accounts(), [])
        self.assertEqual(len(self._mail_notifications()), 1)

    def test_new_mtime_notifies_again_in_same_process(self) -> None:
        self.accounts_file.write_text("[broken", encoding="utf-8")
        self._make_daemon_client()

        self.assertEqual(config.get_mail_accounts(), [])
        self.assertEqual(len(self._mail_notifications()), 1)

        # 文件被改写为新的 mtime：同一进程允许再提醒一次。
        self.accounts_file.write_text("[still broken", encoding="utf-8")
        stat = self.accounts_file.stat()
        os.utime(self.accounts_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        self.assertEqual(config.get_mail_accounts(), [])
        self.assertEqual(len(self._mail_notifications()), 2)

    def test_corrupt_file_read_in_cli_warns_without_notification(self) -> None:
        corrupt = "[not valid json 已有账号"
        self.accounts_file.write_text(corrupt, encoding="utf-8")
        capture = _LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            for _ in range(2):
                self.assertEqual(config.get_mail_accounts(), [])
        finally:
            root.removeHandler(capture)

        self.assertTrue(self.accounts_file.is_file())
        self.assertEqual(self.accounts_file.read_text(encoding="utf-8"), corrupt)
        self.assertEqual(
            sorted(self.data_dir.glob("mail_accounts.json.corrupt-*")), []
        )
        warnings = [
            record
            for record in capture.records
            if record.levelno >= logging.WARNING
            and "mail_accounts.json" in record.getMessage()
        ]
        self.assertGreaterEqual(len(warnings), 2, capture.records)
        self.assertEqual(self._mail_notifications(), [])

    def test_bom_valid_file_is_read_normally(self) -> None:
        payload = json.dumps(
            [
                {
                    "name": "bombox",
                    "imap_host": "imap.example.com",
                    "smtp_host": "smtp.example.com",
                    "user": "bom@example.com",
                    "pass": "secret://mail/bombox",
                }
            ],
            ensure_ascii=False,
        )
        self.accounts_file.write_bytes(codecs.BOM_UTF8 + payload.encode("utf-8"))

        accounts = config.get_mail_accounts()

        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["name"], "bombox")
        self.assertEqual(accounts[0]["user"], "bom@example.com")
        # BOM 合法文件不被当成损坏，不生成备份也不发通知。
        self.assertEqual(
            sorted(self.data_dir.glob("mail_accounts.json.corrupt-*")), []
        )
        self.assertEqual(self._mail_notifications(), [])
        self.assertTrue(self.accounts_file.is_file())
        self.assertTrue(self.accounts_file.read_bytes().startswith(codecs.BOM_UTF8))


if __name__ == "__main__":
    unittest.main()
