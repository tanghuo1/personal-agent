"""系统凭据库与 secret:// 引用测试（任务书 S4）。

使用内存 dict 的自定义 KeyringBackend 替换系统后端，不访问真实凭据库。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from agent import config
from agent import secrets
from tools import mail_tools

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE_SCRIPT = REPO_ROOT / "scripts" / "migrate_secrets.py"


class MemoryKeyring(KeyringBackend):
    """内存 keyring 后端；``fail=True`` 时所有操作抛异常。"""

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


def _load_migrate_module():
    """按文件路径加载 scripts/migrate_secrets.py。"""
    spec = importlib.util.spec_from_file_location("migrate_secrets", MIGRATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SecretsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_backend = keyring.get_keyring()
        self.backend = MemoryKeyring()
        keyring.set_keyring(self.backend)
        secrets._warned_backend = False

    def tearDown(self) -> None:
        keyring.set_keyring(self.previous_backend)
        secrets._warned_backend = False

    def test_set_get_delete(self) -> None:
        ref = "secret://mail/qq"
        self.assertTrue(secrets.set_secret(ref, "auth-code-123"))
        self.assertEqual(secrets.get_secret(ref), "auth-code-123")
        self.assertEqual(
            self.backend.store[(secrets.SERVICE_NAME, "mail/qq")], "auth-code-123"
        )
        self.assertIn("mail/qq", secrets.list_secret_names())

        self.assertTrue(secrets.delete_secret(ref))
        self.assertIsNone(secrets.get_secret(ref))
        self.assertNotIn("mail/qq", secrets.list_secret_names())

    def test_resolve_secret_prefix_and_plain(self) -> None:
        secrets.set_secret("secret://mail/qq", "s3cret")
        self.assertEqual(secrets.resolve_secret("secret://mail/qq"), "s3cret")
        self.assertEqual(secrets.resolve_secret("plain-value"), "plain-value")

    def test_backend_failure_degrades_without_crashing(self) -> None:
        keyring.set_keyring(MemoryKeyring(fail=True))
        secrets._warned_backend = False
        self.assertIsNone(secrets.get_secret("secret://mail/qq"))
        self.assertFalse(secrets.set_secret("secret://mail/qq", "x"))
        self.assertFalse(secrets.delete_secret("secret://mail/qq"))
        # 再调一次不刷屏（flag 已置位，不抛异常即可）。
        self.assertIsNone(secrets.get_secret("secret://other"))

    def test_mail_tools_resolves_secret_password(self) -> None:
        secrets.set_secret("secret://mail/qq", "resolved-app-password")
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "user": "tester@qq.com",
            config.MAIL_PASSWORD_KEY: "secret://mail/qq",
            "ssl": True,
        }

        class FakeIMAP:
            def __init__(self) -> None:
                self.logins: list[tuple[str, str]] = []

            def login(self, user: str, password: str):
                self.logins.append((user, password))
                return ("OK", [b""])

        conn = FakeIMAP()
        with patch.object(mail_tools, "_send_imap_id", return_value=None):
            mail_tools._imap_login(conn, account)
        self.assertEqual(conn.logins, [("tester@qq.com", "resolved-app-password")])

        created = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs) -> None:
                self.logins: list[tuple[str, str]] = []
                created.append(self)

            def login(self, user: str, password: str):
                self.logins.append((user, password))
                return ("235", b"ok")

            def send_message(self, message):
                return {}

            def quit(self):
                return ("221", b"bye")

            def close(self):
                return None

        payload = json.dumps([account], ensure_ascii=False)
        with (
            patch.dict(os.environ, {"MAIL_ACCOUNTS": payload}, clear=False),
            patch.object(mail_tools.smtplib, "SMTP_SSL", FakeSMTP),
            patch.object(mail_tools, "record_sent", return_value=None),
        ):
            result = mail_tools.mail_send(
                {"to": "a@example.com", "subject": "hi", "body": "body"}
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            created[0].logins, [("tester@qq.com", "resolved-app-password")]
        )

    def test_migrate_env_generates_migrated_file(self) -> None:
        module = _load_migrate_module()
        temp_dir = tempfile.TemporaryDirectory(prefix="secret-migrate-")
        self.addCleanup(temp_dir.cleanup)
        env_path = Path(temp_dir.name) / ".env"
        original_text = (
            "FOO=bar\n"
            "MAIL_ACCOUNTS="
            + json.dumps(
                [
                    {
                        "name": "qq",
                        "imap_host": "imap.qq.com",
                        "smtp_host": "smtp.qq.com",
                        "user": "tester@qq.com",
                        config.MAIL_PASSWORD_KEY: "plain-auth-code",
                        "ssl": True,
                    }
                ],
                ensure_ascii=False,
            )
            + "\n"
        )
        env_path.write_text(original_text, encoding="utf-8")

        out_path, refs = module.migrate_env(env_path)

        self.assertEqual(out_path, env_path.with_name(".env.migrated"))
        self.assertTrue(out_path.is_file())
        self.assertEqual(refs, ["secret://mail/qq"])
        # 原 .env 不被修改
        self.assertEqual(env_path.read_text(encoding="utf-8"), original_text)
        # 新文件保留其它行，密码替换为 secret:// 引用
        migrated_text = out_path.read_text(encoding="utf-8")
        self.assertIn("FOO=bar", migrated_text)
        self.assertNotIn("plain-auth-code", migrated_text)
        account_line = next(
            line
            for line in migrated_text.splitlines()
            if line.startswith("MAIL_ACCOUNTS=")
        )
        migrated_accounts = json.loads(account_line.split("=", 1)[1])
        self.assertEqual(
            migrated_accounts[0][config.MAIL_PASSWORD_KEY], "secret://mail/qq"
        )
        self.assertEqual(secrets.get_secret("secret://mail/qq"), "plain-auth-code")

    def test_secret_command_set_list_delete(self) -> None:
        from cli import commands

        ctx = commands.CommandContext()
        with patch("getpass.getpass", return_value="top-secret-value"):
            out = commands.dispatch_command("/secret set mail/qq", ctx)
        self.assertIn("已保存凭据", out)
        self.assertEqual(secrets.get_secret("secret://mail/qq"), "top-secret-value")

        listing = commands.dispatch_command("/secret list", ctx)
        self.assertIn("mail/qq", listing)
        self.assertNotIn("top-secret-value", listing)

        with patch("builtins.input", return_value="y"):
            deleted = commands.dispatch_command("/secret delete mail/qq", ctx)
        self.assertIn("已删除凭据", deleted)
        self.assertIsNone(secrets.get_secret("secret://mail/qq"))

    def test_repo_plaintext_secret_scan_passes(self) -> None:
        if str(REPO_ROOT / "cli") not in sys.path:
            sys.path.insert(0, str(REPO_ROOT / "cli"))
        from tests.test_no_plaintext_secrets import scan_repository

        self.assertEqual(scan_repository(), [])


if __name__ == "__main__":
    unittest.main()
