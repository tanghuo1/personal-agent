"""H5 邮箱配置向导测试：mail_test 连接测试 + 预设与 daemon 接口。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from daemon.server import create_app
from tools import mail_tools


class FakeIMAP:
    """记录 login / ID / select / logout 调用的假 IMAP 连接。"""

    def __init__(self, *, fail_login: str | None = None) -> None:
        self.fail_login = fail_login
        self.login_calls: list[tuple[str, str]] = []
        self.id_calls: list[tuple[str, str]] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.logout_called = False

    def login(self, user: str, credential: str):
        if self.fail_login:
            raise RuntimeError(self.fail_login)
        self.login_calls.append((user, credential))
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command: str, *args):
        self.id_calls.append((command, *args))
        return ("OK", [b"ID completed"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def logout(self):
        self.logout_called = True
        return ("BYE", [b"LOGOUT"])

    def shutdown(self):
        pass


def _account(**overrides):
    account = {
        "name": "qq",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "user": "tester@qq.com",
        "pass": "pw-987654",
        "ssl": True,
    }
    account.update(overrides)
    return account


class MailTestToolTests(unittest.TestCase):
    def test_mail_test_success_logs_in_sends_id_selects_inbox_and_logs_out(self) -> None:
        fake = FakeIMAP()
        with patch.object(mail_tools, "_open_imap", return_value=fake) as open_imap:
            result = mail_tools.mail_test(_account())

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["message"], "连接成功")
        open_imap.assert_called_once()
        self.assertEqual(fake.login_calls, [("tester@qq.com", "pw-987654")])
        self.assertTrue(any(call[0] == "ID" for call in fake.id_calls))
        self.assertEqual(fake.select_calls, [("INBOX", True)])
        self.assertTrue(fake.logout_called)

    def test_mail_test_failure_is_readable_and_hides_password(self) -> None:
        secret = "pw-987654"
        fake = FakeIMAP(fail_login=f"auth failed password={secret}")
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_test(_account(**{"pass": secret}))

        self.assertFalse(result["ok"])
        self.assertIn("IMAP 连接失败", result["message"])
        self.assertNotIn(secret, result["message"])
        self.assertTrue(fake.logout_called)

    def test_mail_test_invalid_config_returns_error(self) -> None:
        self.assertFalse(mail_tools.mail_test({"user": "a@b.com"})["ok"])
        self.assertFalse(mail_tools.mail_test("not-a-dict")["ok"])

    def test_presets_cover_five_providers(self) -> None:
        presets = mail_tools.MAIL_PROVIDER_PRESETS
        self.assertEqual(set(presets), {"163", "126", "qq", "gmail", "outlook"})
        self.assertEqual(presets["163"]["imap_host"], "imap.163.com")
        self.assertEqual(presets["163"]["imap_port"], 993)
        self.assertEqual(presets["163"]["smtp_host"], "smtp.163.com")
        self.assertEqual(presets["163"]["smtp_port"], 465)
        self.assertEqual(presets["126"]["smtp_port"], 465)
        self.assertEqual(presets["qq"]["imap_host"], "imap.qq.com")
        self.assertEqual(presets["gmail"]["smtp_host"], "smtp.gmail.com")
        self.assertEqual(presets["outlook"]["imap_host"], "outlook.office365.com")
        self.assertEqual(presets["outlook"]["smtp_port"], 587)
        for name, item in presets.items():
            self.assertIn("hint", item, name)
            self.assertTrue(item["hint"])


class MailTestApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}

    def test_post_mail_test_without_token_returns_401(self) -> None:
        response = self.client.post("/api/mail/test", json=_account())
        self.assertEqual(response.status_code, 401)
        denied = self.client.post(
            "/api/mail/test", json=_account(), headers={"X-PA-Token": "wrong"}
        )
        self.assertEqual(denied.status_code, 401)

    def test_post_mail_test_with_token_runs_mail_test(self) -> None:
        fake = FakeIMAP()
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            response = self.client.post(
                "/api/mail/test", json=_account(), headers=self.headers
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["message"], "连接成功")
        self.assertTrue(fake.logout_called)

    def test_post_mail_test_malformed_json_returns_400(self) -> None:
        response = self.client.post(
            "/api/mail/test",
            content=b"not-json",
            headers={**self.headers, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 400)

    def test_get_mail_presets_requires_no_token_and_returns_five(self) -> None:
        response = self.client.get("/api/mail/presets")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"163", "126", "qq", "gmail", "outlook"})
        self.assertEqual(len(payload), 5)


if __name__ == "__main__":
    unittest.main()
