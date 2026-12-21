"""第五轮 B1：非 UTF-8 邮箱配置文件不抛异常，读取走损坏流程、安全体检报注意。"""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from starlette.testclient import TestClient

from agent import config
from agent import config_mail
from agent.security_checks import collect_security_checks
from cli import commands
from daemon import notifications
from daemon.server import create_app

EXPECTED_MESSAGE = "邮箱配置文件损坏，已暂停使用，请到 设置 → 添加邮箱 处理"

# GBK 编码的合法 JSON：含中文，按 utf-8 解码必然抛 UnicodeDecodeError。
GBK_CONTENT = '{"name": "oldbox", "user": "old@163.com", "note": "中文备注"}'
GBK_BYTES = GBK_CONTENT.encode("gbk")


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MailConfigEncodingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b1-mail-encoding-")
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
                "PERMISSION_MODE": "ask",
                "AGENT_WORKSPACE": "",
                "PERSONAL_AGENT_WORKSPACE": "",
                "MAIL_SEND_DELAY_SECONDS": "",
                "BROWSER_ACT_ORIGINS": "",
                "MOBILE_ENABLED": "",
                "APPDATA": str(self.data_dir / "appdata"),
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

    def _security(self) -> list[dict]:
        with patch.dict(os.environ, {}, clear=False):
            settings = config.get_settings()
            return collect_security_checks(data_dir=self.data_dir, settings=settings)

    def _mail_keyring_item(self, items: list[dict]) -> dict:
        matches = [item for item in items if item["id"] == "mail-keyring"]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_gbk_file_returns_empty_keeps_file_and_notifies_once(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        self._make_daemon_client()

        for _ in range(3):
            self.assertEqual(config.get_mail_accounts(), [])

        # 文件仍在原位、字节未变，也没有生成 .corrupt-* 备份。
        self.assertTrue(self.accounts_file.is_file())
        self.assertEqual(self.accounts_file.read_bytes(), GBK_BYTES)
        self.assertEqual(
            sorted(self.data_dir.glob("mail_accounts.json.corrupt-*")), []
        )

        rows = self._mail_notifications()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["body"], EXPECTED_MESSAGE)
        self.assertNotIn("old@163.com", str(rows))

        # 同一 mtime 再读仍只有一条通知。
        self.assertEqual(config.get_mail_accounts(), [])
        self.assertEqual(len(self._mail_notifications()), 1)

    def test_gbk_file_in_cli_warns_without_notification(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        capture = _LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            for _ in range(2):
                self.assertEqual(config.get_mail_accounts(), [])
        finally:
            root.removeHandler(capture)

        self.assertEqual(self.accounts_file.read_bytes(), GBK_BYTES)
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

    def test_inbox_endpoint_not_500_with_gbk_file(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        client = self._make_daemon_client()
        app = client.app
        response = client.get(
            "/api/inbox",
            headers={"X-PA-Token": app.state.daemon.token},
        )
        self.assertNotEqual(response.status_code, 500)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload.get("ok"))
        self.assertEqual(len(self._mail_notifications()), 1)

    def test_doctor_with_gbk_file_marks_mail_keyring_warn(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        output = commands.dispatch_command("/doctor")
        self.assertNotIn("未识别的命令", output)
        self.assertIn("安全体检", output)
        lines = [
            line
            for line in output.splitlines()
            if "邮箱密码密钥库" in line
        ]
        self.assertEqual(len(lines), 1, output)
        self.assertTrue(lines[0].startswith("[注意]"), lines[0])
        self.assertIn("配置文件无法解析", lines[0])
        self.assertNotIn("old@163.com", output)

    def test_security_gbk_file_marks_mail_keyring_warn(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        item = self._mail_keyring_item(self._security())
        self.assertEqual(item["status"], "warn")
        self.assertIn("配置文件无法解析", item["summary"])
        self.assertNotIn("old@163.com", str(item))

    def test_security_invalid_json_marks_mail_keyring_warn(self) -> None:
        self.accounts_file.write_text(
            '{"name": "oldbox", "user": "old@163.com" BROKEN', encoding="utf-8"
        )
        item = self._mail_keyring_item(self._security())
        self.assertEqual(item["status"], "warn")
        self.assertIn("配置文件无法解析", item["summary"])
        self.assertNotIn("old@163.com", str(item))

    def test_security_valid_secret_ref_file_still_ok(self) -> None:
        payload = (
            '[{"name": "qq", "imap_host": "imap.qq.com", '
            '"smtp_host": "smtp.qq.com", "user": "tester@qq.com", '
            '"pass": "secret://mail/qq"}]'
        )
        self.accounts_file.write_text(payload, encoding="utf-8")
        item = self._mail_keyring_item(self._security())
        self.assertEqual(item["status"], "ok")
        self.assertNotIn("配置文件无法解析", item["summary"])


if __name__ == "__main__":
    unittest.main()
