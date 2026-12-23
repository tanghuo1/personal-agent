"""第六轮 B1：邮箱配置文件损坏且无可用账号时，收件箱与邮件工具提示修文件。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from agent import config
from agent import config_mail
from daemon.server import create_app
from test_mail_tools import _plain_message, fake_imap
from tools import mail_tools

EXPECTED_MESSAGE = (
    "邮箱配置文件无法解析（编码错误或不是合法 JSON），请修复或删除后重新配置"
)
EXPECTED_ERROR_CODE = "mail_config_corrupt"
# GBK 编码的合法 JSON：含中文，按 utf-8 解码必然抛 UnicodeDecodeError。
GBK_BYTES = (
    '{"name": "oldbox", "user": "old@163.com", "note": "中文备注"}'
).encode("gbk")
INVALID_JSON = '{"name": "oldbox", "user": "old@163.com" BROKEN'
ENV_ACCOUNT = {
    "name": "envbox",
    "imap_host": "imap.example.com",
    "smtp_host": "smtp.example.com",
    "user": "env@example.com",
    "pass": "dummy",
}


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MailConfigCorruptHintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b1-mail-corrupt-")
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

    def _inbox_payload(self) -> dict:
        client = self._make_daemon_client()
        response = client.get(
            "/api/inbox",
            headers={"X-PA-Token": client.app.state.daemon.token},
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _assert_corrupt_hint(self, payload: dict) -> None:
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("message"), EXPECTED_MESSAGE)
        self.assertEqual(
            payload.get("data", {}).get("error_code"), EXPECTED_ERROR_CODE
        )

    def test_gbk_file_without_accounts_reports_corrupt_hint(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)

        self._assert_corrupt_hint(mail_tools.mail_list({}))
        self._assert_corrupt_hint(self._inbox_payload())

        # 文件保持原位不改名。
        self.assertEqual(self.accounts_file.read_bytes(), GBK_BYTES)

    def test_invalid_json_without_accounts_reports_corrupt_hint(self) -> None:
        self.accounts_file.write_text(INVALID_JSON, encoding="utf-8")

        self._assert_corrupt_hint(mail_tools.mail_list({}))
        self._assert_corrupt_hint(self._inbox_payload())

    def test_corrupt_file_with_env_accounts_still_usable(self) -> None:
        self.accounts_file.write_bytes(GBK_BYTES)
        message = _plain_message("你好", "张三 <zhang@example.com>", "正文")

        capture = _LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            with patch.dict(
                os.environ,
                {"MAIL_ACCOUNTS": json.dumps([ENV_ACCOUNT], ensure_ascii=False)},
                clear=False,
            ):
                accounts = mail_tools.mail_accounts({})
                with fake_imap({1: message}):
                    listed = mail_tools.mail_list({})
        finally:
            root.removeHandler(capture)

        self.assertTrue(accounts["ok"], accounts)
        self.assertEqual(accounts["data"]["accounts"][0]["name"], "envbox")
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["data"]["count"], 1)
        self.assertEqual(listed["data"]["account"], "envbox")

        # 第五轮的损坏告警仍保留。
        warnings = [
            record
            for record in capture.records
            if record.levelno >= logging.WARNING
            and "mail_accounts.json" in record.getMessage()
        ]
        self.assertGreaterEqual(len(warnings), 1, capture.records)

    def test_missing_file_still_reports_not_configured(self) -> None:
        self.assertFalse(self.accounts_file.exists())

        listed = mail_tools.mail_list({})
        self.assertFalse(listed["ok"])
        self.assertIn("邮箱未配置", listed["message"])
        self.assertNotEqual(
            listed.get("data", {}).get("error_code"), EXPECTED_ERROR_CODE
        )

        inbox = self._inbox_payload()
        self.assertFalse(inbox.get("ok"))
        self.assertIn("邮箱未配置", inbox.get("message", ""))
        self.assertNotEqual(
            inbox.get("data", {}).get("error_code"), EXPECTED_ERROR_CODE
        )


if __name__ == "__main__":
    unittest.main()
