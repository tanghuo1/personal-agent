"""R15 邮箱配置向导保存接口测试。

使用内存 keyring 后端，不访问系统凭据库；所有 IMAP 连接均为假对象。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError
from starlette.testclient import TestClient

from agent import config
from agent import secrets
from daemon.server import create_app
from tools import mail_tools

AUTH_CODE = "app-auth-code-r15"


class MemoryKeyring(KeyringBackend):
    """内存 keyring 后端。"""

    priority = 1

    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}
        self.fail = fail

    def get_password(self, service: str, username: str):
        if self.fail:
            raise RuntimeError("keyring backend unavailable")
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str):
        if self.fail:
            raise RuntimeError("keyring backend unavailable")
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str):
        if self.fail:
            raise RuntimeError("keyring backend unavailable")
        if (service, username) not in self.store:
            raise PasswordDeleteError("not found")
        del self.store[(service, username)]


class FakeIMAP:
    """mail_list 用最小假 IMAP。"""

    def __init__(self) -> None:
        self.login_calls: list[tuple[str, str]] = []
        self.logout_called = False

    def login(self, user: str, credential: str):
        self.login_calls.append((user, credential))
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command: str, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        return ("OK", [b"0"])

    def uid(self, command: str, *args):
        if command.upper() == "SEARCH":
            return ("OK", [b""])
        return ("OK", [b""])

    def logout(self):
        self.logout_called = True
        return ("BYE", [b"LOGOUT"])

    def shutdown(self):
        pass


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class MailAccountsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_backend = keyring.get_keyring()
        self.backend = MemoryKeyring()
        keyring.set_keyring(self.backend)
        secrets._warned_backend = False
        self.addCleanup(self._restore_keyring)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}

    def _restore_keyring(self) -> None:
        keyring.set_keyring(self.previous_backend)
        secrets._warned_backend = False

    def _preset_body(self) -> dict:
        return {
            "name": "163box",
            "provider": "163",
            "user": "tester@163.com",
            "pass": AUTH_CODE,
        }

    def test_post_accounts_requires_token(self) -> None:
        response = self.client.post("/api/mail/accounts", json=self._preset_body())
        self.assertEqual(response.status_code, 401)

    def test_save_stores_password_in_keyring_and_only_secret_ref_in_file(self) -> None:
        response = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)

        # 密码进 keyring，文件里只有 secret:// 引用。
        self.assertEqual(
            self.backend.store.get((secrets.SERVICE_NAME, "mail/163box")), AUTH_CODE
        )
        accounts_file = self.data_dir / "mail_accounts.json"
        self.assertTrue(accounts_file.is_file())
        file_text = accounts_file.read_text(encoding="utf-8")
        self.assertNotIn(AUTH_CODE, file_text)
        stored = json.loads(file_text)
        self.assertEqual(len(stored), 1)
        entry = stored[0]
        self.assertEqual(entry["name"], "163box")
        self.assertEqual(entry["pass"], "secret://mail/163box")
        self.assertEqual(entry["imap_host"], "imap.163.com")
        self.assertEqual(entry["imap_port"], 993)
        self.assertEqual(entry["smtp_host"], "smtp.163.com")
        self.assertEqual(entry["smtp_port"], 465)
        self.assertEqual(entry["user"], "tester@163.com")
        self.assertNotIn(AUTH_CODE, json.dumps(entry, ensure_ascii=False))

        # 响应里不得出现授权码。
        self.assertNotIn(AUTH_CODE, response.text)
        self.assertNotIn(AUTH_CODE, json.dumps(payload, ensure_ascii=False))

    def test_corrupt_accounts_file_is_quarantined_and_save_returns_409(self) -> None:
        corrupt = '{"name": "oldbox", "user": "old@163.com" BROKEN'
        accounts_file = self.data_dir / "mail_accounts.json"
        accounts_file.write_text(corrupt, encoding="utf-8")

        response = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertFalse(response.json().get("ok", False))
        self.assertNotIn(AUTH_CODE, response.text)

        backups = sorted(self.data_dir.glob("mail_accounts.json.corrupt-*"))
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), corrupt)
        self.assertFalse(accounts_file.exists())
        self.assertIsNone(
            self.backend.store.get((secrets.SERVICE_NAME, "mail/163box"))
        )

    def test_corrupt_accounts_file_is_left_in_place_when_loaded(self) -> None:
        corrupt = "[not valid json 已有账号"
        accounts_file = self.data_dir / "mail_accounts.json"
        accounts_file.write_text(corrupt, encoding="utf-8")
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": ""}, clear=False):
            accounts = config.get_mail_accounts()
        self.assertEqual(accounts, [])
        # B2：读取路径不再改名，坏文件留在原位，保存接口才能返回 409。
        self.assertEqual(
            sorted(self.data_dir.glob("mail_accounts.json.corrupt-*")), []
        )
        self.assertTrue(accounts_file.is_file())
        self.assertEqual(accounts_file.read_text(encoding="utf-8"), corrupt)

    def test_save_preserves_single_object_accounts_file_with_bom(self) -> None:
        existing = {
            "name": "oldbox",
            "imap_host": "imap.old.example",
            "smtp_host": "smtp.old.example",
            "user": "old@example.com",
            "pass": "secret://mail/oldbox",
        }
        accounts_file = self.data_dir / "mail_accounts.json"
        payload = json.dumps(existing, ensure_ascii=False)
        accounts_file.write_bytes(b"\xef\xbb\xbf" + payload.encode("utf-8"))
        response = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        stored = json.loads(accounts_file.read_text(encoding="utf-8-sig"))
        self.assertEqual(
            sorted(item["name"] for item in stored), ["163box", "oldbox"]
        )

    def test_save_preserves_single_object_accounts_file(self) -> None:
        existing = {
            "name": "oldbox",
            "imap_host": "imap.old.example",
            "smtp_host": "smtp.old.example",
            "user": "old@example.com",
            "pass": "secret://mail/oldbox",
        }
        accounts_file = self.data_dir / "mail_accounts.json"
        accounts_file.write_text(
            json.dumps(existing, ensure_ascii=False), encoding="utf-8"
        )
        response = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        stored = json.loads(accounts_file.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(item["name"] for item in stored), ["163box", "oldbox"]
        )

    def test_save_does_not_log_password(self) -> None:
        capture = _LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            response = self.client.post(
                "/api/mail/accounts", json=self._preset_body(), headers=self.headers
            )
        finally:
            root.removeHandler(capture)
        self.assertEqual(response.status_code, 200)
        joined = "\n".join(capture.messages)
        self.assertNotIn(AUTH_CODE, joined)

    def test_save_other_provider_requires_hosts_and_uses_given_ports(self) -> None:
        missing = self.client.post(
            "/api/mail/accounts",
            json={
                "name": "custom",
                "provider": "other",
                "user": "me@example.com",
                "pass": AUTH_CODE,
            },
            headers=self.headers,
        )
        self.assertEqual(missing.status_code, 400)

        response = self.client.post(
            "/api/mail/accounts",
            json={
                "name": "custom",
                "provider": "other",
                "user": "me@example.com",
                "pass": AUTH_CODE,
                "imap_host": "imap.example.com",
                "imap_port": 1993,
                "smtp_host": "smtp.example.com",
                "smtp_port": 1587,
                "ssl": False,
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        stored = json.loads(
            (self.data_dir / "mail_accounts.json").read_text(encoding="utf-8")
        )
        self.assertEqual(stored[0]["imap_host"], "imap.example.com")
        self.assertEqual(stored[0]["imap_port"], 1993)
        self.assertEqual(stored[0]["smtp_host"], "smtp.example.com")
        self.assertEqual(stored[0]["smtp_port"], 1587)
        self.assertFalse(stored[0]["ssl"])
        self.assertNotIn(AUTH_CODE, json.dumps(stored, ensure_ascii=False))

    def test_save_rejects_missing_fields_and_malformed_body(self) -> None:
        bad_json = self.client.post(
            "/api/mail/accounts",
            content=b"not-json",
            headers={**self.headers, "Content-Type": "application/json"},
        )
        self.assertEqual(bad_json.status_code, 400)
        missing_password = self.client.post(
            "/api/mail/accounts",
            json={"name": "x", "provider": "163", "user": "a@163.com"},
            headers=self.headers,
        )
        self.assertEqual(missing_password.status_code, 400)
        missing_user = self.client.post(
            "/api/mail/accounts",
            json={"name": "x", "provider": "163", "pass": AUTH_CODE},
            headers=self.headers,
        )
        self.assertEqual(missing_user.status_code, 400)

    def test_save_upserts_same_name_and_never_writes_plaintext_on_keyring_failure(
        self,
    ) -> None:
        first = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(first.status_code, 200)
        second = self.client.post(
            "/api/mail/accounts",
            json={**self._preset_body(), "user": "new@163.com"},
            headers=self.headers,
        )
        self.assertEqual(second.status_code, 200)
        stored = json.loads(
            (self.data_dir / "mail_accounts.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["user"], "new@163.com")

        # keyring 写入失败：返回错误且不把明文写进文件。
        keyring.set_keyring(MemoryKeyring(fail=True))
        secrets._warned_backend = False
        failed = self.client.post(
            "/api/mail/accounts",
            json={**self._preset_body(), "name": "failbox", "pass": "other-code-x"},
            headers=self.headers,
        )
        self.assertGreaterEqual(failed.status_code, 400)
        self.assertFalse(failed.json().get("ok", False))
        file_text = (self.data_dir / "mail_accounts.json").read_text(encoding="utf-8")
        self.assertNotIn("other-code-x", file_text)
        self.assertNotIn("failbox", file_text)

    def test_saved_account_is_immediately_usable_by_mail_list(self) -> None:
        response = self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        self.assertEqual(response.status_code, 200)

        fake = FakeIMAP()
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list({})

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["account"], "163box")
        self.assertEqual(fake.login_calls, [("tester@163.com", AUTH_CODE)])
        self.assertTrue(fake.logout_called)

    def test_merge_reads_env_and_file_sources(self) -> None:
        self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        env_account = {
            "name": "envbox",
            "imap_host": "imap.env.example",
            "imap_port": 993,
            "smtp_host": "smtp.env.example",
            "smtp_port": 465,
            "user": "env@example.com",
            "pass": "env-secret",
            "ssl": True,
        }
        with patch.dict(
            os.environ, {"MAIL_ACCOUNTS": json.dumps([env_account])}, clear=False
        ):
            accounts = config.get_mail_accounts()

        names = [str(item["name"]) for item in accounts]
        self.assertIn("envbox", names)
        self.assertIn("163box", names)
        by_name = {str(item["name"]): item for item in accounts}
        self.assertEqual(by_name["envbox"]["user"], "env@example.com")
        self.assertEqual(by_name["163box"][config.MAIL_PASSWORD_KEY], "secret://mail/163box")

        # 仅文件来源（env 为空）也能读到。
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": ""}, clear=False):
            file_only = config.get_mail_accounts()
        self.assertEqual([str(item["name"]) for item in file_only], ["163box"])

    def test_file_account_overrides_same_name_from_env(self) -> None:
        self.client.post(
            "/api/mail/accounts", json=self._preset_body(), headers=self.headers
        )
        env_account = {
            "name": "163box",
            "imap_host": "imap.old.example",
            "smtp_host": "smtp.old.example",
            "user": "old@163.com",
            "pass": "old-secret",
        }
        with patch.dict(
            os.environ, {"MAIL_ACCOUNTS": json.dumps([env_account])}, clear=False
        ):
            accounts = config.get_mail_accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["user"], "tester@163.com")
        self.assertEqual(accounts[0][config.MAIL_PASSWORD_KEY], "secret://mail/163box")

    def test_presets_and_test_endpoints_still_work(self) -> None:
        presets = self.client.get("/api/mail/presets")
        self.assertEqual(presets.status_code, 200)
        self.assertEqual(
            set(presets.json()), {"163", "126", "qq", "gmail", "outlook"}
        )

        fake = FakeIMAP()
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            tested = self.client.post(
                "/api/mail/test",
                json={
                    "name": "163box",
                    "imap_host": "imap.163.com",
                    "smtp_host": "smtp.163.com",
                    "user": "tester@163.com",
                    "pass": AUTH_CODE,
                },
                headers=self.headers,
            )
        self.assertEqual(tested.status_code, 200)
        self.assertTrue(tested.json()["ok"], tested.text)
        self.assertNotIn(AUTH_CODE, tested.text)


if __name__ == "__main__":
    unittest.main()
