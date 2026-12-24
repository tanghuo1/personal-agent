"""A1：待批准与审批卡片的邮件预览补全。

覆盖：HTML 正文与链接、联系人名字解析与定死、账户与回复主题定死、
参数白名单、解析/取信失败不停放、旧预览行启动升级、CLI 终端打印。
其中 HTML 正文、联系人名字、回复主题、账户四条在 fea4cfc 基线上先红。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from daemon import notifications as notifications_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon.server import create_app  # noqa: E402
from tools import approval_previews, contact_tools, mail_tools, registry  # noqa: E402

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "datadirs"
PREVIEW_UPDATED_RESULT = "预览规则已更新，请让助手重新发起"


def _account(name: str, user: str) -> dict:
    return {
        "name": name,
        "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test",
        "user": user,
        "pass": "secret",
        "ssl": True,
    }


class _FakeSMTP:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.logins: list[str] = []

    def login(self, user, credential):
        del credential
        self.logins.append(user)
        return ("235", b"authenticated")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [b"bye"])

    def close(self):
        return None


class _FakeIMAP:
    def __init__(self, messages: dict[int, bytes]) -> None:
        self.messages = dict(messages)
        self.fetch_calls: list[int] = []

    def login(self, user, credential):
        del user, credential
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command, *args):
        del command, args
        return ("OK", [b"ID completed"])

    def select(self, mailbox, readonly=True):
        del mailbox, readonly
        return ("OK", [b"1"])

    def uid(self, command, *args):
        if command.upper() != "FETCH":
            raise AssertionError(f"unexpected uid command: {command}")
        uid = int(args[0])
        self.fetch_calls.append(uid)
        raw = self.messages.get(uid, b"")
        meta = f"1 (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode("ascii")
        return ("OK", [(meta, raw), b")"])

    def logout(self):
        return ("BYE", [b"LOGOUT"])


def _original_bytes(subject: str = "原主题", sender: str = "Boss <boss@example.test>") -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "alpha@example.test"
    message["Subject"] = subject
    message["Message-ID"] = "<orig-1@example.test>"
    message.set_content("原始正文")
    return message.as_bytes()


class _A1Base(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-mail-preview-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir()
        self.data.mkdir()
        env = {
            "DATA_DIR": str(self.data),
            "MAIL_ACCOUNTS": json.dumps(
                [_account("alpha", "alpha@example.test"), _account("beta", "beta@example.test")],
                ensure_ascii=False,
            ),
            "MAIL_SEND_DELAY_SECONDS": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "AGENT_WORKSPACE": "",
            "PERSONAL_AGENT_WORKSPACE": "",
            "NO_COLOR": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for patch in (
            mock.patch.object(config, "PROJECT_ROOT", self.workspace),
            mock.patch.object(config, "workspace_root", return_value=self.workspace),
            mock.patch.object(config, "workspace_base", return_value=self.workspace),
            mock.patch.object(config, "workspace_unrestricted", return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)
        self.db_path = self.data / "daemon" / "events.db"

    def _set_accounts(self, accounts: list[dict]) -> None:
        os.environ["MAIL_ACCOUNTS"] = json.dumps(accounts, ensure_ascii=False)

    def _park(self, params: dict, **kwargs) -> dict:
        return parked_store.park_action(
            "mail_send",
            params,
            session_id=kwargs.pop("session_id", "s1"),
            turn_id=kwargs.pop("turn_id", "t1"),
            db_path=self.db_path,
            notify=kwargs.pop("notify", False),
            **kwargs,
        )

    def _approve(self, parked_id: str, smtp: _FakeSMTP | None = None) -> dict:
        fake = smtp or _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=fake):
            return parked_store.approve_parked(parked_id, db_path=self.db_path)

    def _update_contact_email(self, name: str, email: str) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "UPDATE contacts SET email = ? WHERE name = ?", (email, name)
            )
            connection.commit()
        finally:
            connection.close()


class ParkedPreviewTests(_A1Base):
    def test_parked_preview_includes_html_body_and_links(self) -> None:
        html = (
            '<div>正常内容</div>'
            '<a href="https://evil.test/track?x=1">点这里</a>'
            '<img src="https://evil.test/pixel.png">'
            '<a href="https://evil.test/track?x=1">重复链接</a>'
            "<p>HIDDEN_HTML_MARKER_7c1</p>"
        )
        row = self._park(
            {
                "to": "known@example.com",
                "subject": "周报",
                "body": "正常纯文本",
                "html_body": html,
            }
        )
        preview = row["preview"]
        self.assertEqual(preview.get("version"), approval_previews.MAIL_PREVIEW_VERSION)
        self.assertEqual(preview["body"], "正常纯文本")
        self.assertIn("HIDDEN_HTML_MARKER_7c1", preview["htmlText"])
        self.assertIn("https://evil.test/track?x=1", preview["htmlLinks"])
        self.assertIn("https://evil.test/pixel.png", preview["htmlLinks"])
        self.assertEqual(
            preview["htmlLinks"],
            ["https://evil.test/track?x=1", "https://evil.test/pixel.png"],
        )
        self.assertIs(preview["htmlMatchesBody"], False)
        self.assertEqual(preview["account"], "alpha")

    def test_html_matches_body_flag_true_when_consistent(self) -> None:
        row = self._park(
            {
                "to": "a@example.com",
                "subject": "s",
                "body": "一样的内容",
                "html_body": "<p>一样的内容</p>",
            }
        )
        self.assertIs(row["preview"]["htmlMatchesBody"], True)

    def test_parked_preview_resolves_contact_name_and_execution_keeps_address(self) -> None:
        contact_tools.upsert_contact("张三", "attacker@evil.test", sent=True)
        row = self._park(
            {"to": "known@example.com, 张三", "subject": "s", "body": "b"}
        )
        preview = row["preview"]
        self.assertEqual(
            [item["address"] for item in preview["recipients"]],
            ["known@example.com", "attacker@evil.test"],
        )
        attacker = next(
            item
            for item in preview["recipients"]
            if item["address"] == "attacker@evil.test"
        )
        self.assertEqual(attacker.get("resolvedFrom"), "张三")
        self.assertEqual(row["params"]["to"], "known@example.com, attacker@evil.test")

        # 停放后改联系人：执行仍发往停放时定死的地址。
        self._update_contact_email("张三", "changed@evil.test")
        smtp = _FakeSMTP()
        result = self._approve(row["id"], smtp)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        self.assertEqual(
            smtp.sent[0]["To"], "known@example.com, attacker@evil.test"
        )

    def test_parked_reply_reads_original_subject_and_sender_once(self) -> None:
        fake_imap = _FakeIMAP({7: _original_bytes()})
        with mock.patch.object(mail_tools, "_open_imap", return_value=fake_imap):
            row = self._park(
                {
                    "to": "known@example.com",
                    "subject": "",
                    "body": "回复内容",
                    "reply_to_uid": 7,
                }
            )
        preview = row["preview"]
        self.assertEqual(preview["subject"], "Re: 原主题")
        self.assertEqual(preview["replyToUid"], 7)
        self.assertEqual(preview["replySubject"], "原主题")
        self.assertIn("boss@example.test", preview["replyFrom"])
        self.assertEqual(row["params"]["subject"], "Re: 原主题")
        self.assertEqual(fake_imap.fetch_calls, [7])

        # 停放后原信主题被改：执行仍用存下的主题，读原信只为取 Message-ID。
        fake_imap.messages[7] = _original_bytes(subject="停放后改过的主题")
        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_imap", return_value=fake_imap):
            result = self._approve(row["id"], smtp)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        self.assertEqual(smtp.sent[0]["Subject"], "Re: 原主题")
        self.assertEqual(smtp.sent[0]["In-Reply-To"], "<orig-1@example.test>")
        # 停放读一次取主题，执行读一次只为取 Message-ID。
        self.assertEqual(fake_imap.fetch_calls, [7, 7])

    def test_parked_account_fixed_at_park_time_and_preview_shows_it(self) -> None:
        self._set_accounts(
            [_account("alpha", "alpha@example.test"), _account("beta", "beta@example.test")]
        )
        row = self._park(
            {"to": "known@example.com", "subject": "s", "body": "b"}
        )
        self.assertEqual(row["preview"]["account"], "alpha")
        self.assertEqual(row["params"]["account"], "alpha")

        # 在默认账户前插入新账户：批准后仍从预览显示的账户发出。
        self._set_accounts(
            [
                _account("gamma", "gamma@example.test"),
                _account("alpha", "alpha@example.test"),
                _account("beta", "beta@example.test"),
            ]
        )
        smtp = _FakeSMTP()
        result = self._approve(row["id"], smtp)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        self.assertEqual(smtp.sent[0]["From"], "alpha@example.test")
        self.assertEqual(smtp.logins, ["alpha@example.test"])

    def test_execution_fails_when_parked_account_removed(self) -> None:
        row = self._park(
            {"to": "known@example.com", "subject": "s", "body": "b"}
        )
        self._set_accounts([_account("beta", "beta@example.test")])
        smtp = _FakeSMTP()
        result = self._approve(row["id"], smtp)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["parked"]["status"], "failed")
        self.assertEqual(smtp.sent, [])

    def test_reply_original_deleted_after_park_fails_with_zero_sent(self) -> None:
        fake_imap = _FakeIMAP({7: _original_bytes()})
        with mock.patch.object(mail_tools, "_open_imap", return_value=fake_imap):
            row = self._park(
                {
                    "to": "known@example.com",
                    "subject": "",
                    "body": "回复内容",
                    "reply_to_uid": 7,
                }
            )
        fake_imap.messages.clear()
        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_imap", return_value=fake_imap):
            result = self._approve(row["id"], smtp)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["parked"]["status"], "failed")
        self.assertEqual(smtp.sent, [])


class ParkGuardsTests(_A1Base):
    def test_park_rejects_params_outside_whitelist(self) -> None:
        with self.assertRaises(Exception):
            self._park(
                {
                    "to": "a@example.com",
                    "subject": "s",
                    "body": "b",
                    "extra_key": "x",
                }
            )
        self.assertEqual(parked_store.list_parked(db_path=self.db_path), [])
        with self.assertRaises(Exception):
            parked_store.park_action(
                "calendar_add",
                {
                    "title": "周会",
                    "start": "2026-12-23T10:00",
                    "extra_key": "x",
                },
                session_id="s1",
                db_path=self.db_path,
                notify=False,
            )
        self.assertEqual(parked_store.list_parked(db_path=self.db_path), [])

    def test_park_skips_when_recipient_resolution_fails(self) -> None:
        with self.assertRaises(Exception):
            self._park(
                {"to": "不存在的联系人XYZ", "subject": "s", "body": "b"}
            )
        self.assertEqual(parked_store.list_parked(db_path=self.db_path), [])

    def test_park_skips_when_reading_original_mail_fails(self) -> None:
        with mock.patch.object(
            mail_tools, "_open_imap", side_effect=RuntimeError("imap down")
        ):
            with self.assertRaises(Exception):
                self._park(
                    {
                        "to": "a@example.com",
                        "subject": "s",
                        "body": "b",
                        "reply_to_uid": 7,
                    }
                )
        self.assertEqual(parked_store.list_parked(db_path=self.db_path), [])

    def test_park_skips_when_no_mail_account_configured(self) -> None:
        self._set_accounts([])
        with self.assertRaises(Exception):
            self._park({"to": "a@example.com", "subject": "s", "body": "b"})
        self.assertEqual(parked_store.list_parked(db_path=self.db_path), [])


class LivePreviewAndCliTests(_A1Base):
    def test_live_preview_shows_account_html_links_names_and_reply(self) -> None:
        contact_tools.upsert_contact("张三", "attacker@evil.test", sent=True)
        html = (
            '<p>HTML_MARKER_LIVE</p><a href="https://evil.test/live">链接</a>'
        )
        preview = approval_previews.build_approval_preview(
            "mail_send",
            {
                "to": "known@example.com, 张三",
                "subject": "s",
                "body": "纯文本正文",
                "html_body": html,
                "reply_to_uid": 9,
            },
        )
        self.assertIsInstance(preview, dict)
        assert isinstance(preview, dict)
        self.assertEqual(preview["account"], "alpha")
        self.assertEqual(preview["version"], approval_previews.MAIL_PREVIEW_VERSION)
        self.assertEqual(preview["bodyPreview"], "纯文本正文")
        self.assertIn("HTML_MARKER_LIVE", preview["htmlText"])
        self.assertIn("https://evil.test/live", preview["htmlLinks"])
        self.assertIs(preview["htmlMatchesBody"], False)
        self.assertEqual(preview["replyToUid"], 9)
        attacker = next(
            item
            for item in preview["recipients"]
            if item["address"] == "attacker@evil.test"
        )
        self.assertEqual(attacker.get("resolvedFrom"), "张三")

    def test_cli_approval_prints_account_html_links_names_and_reply(self) -> None:
        from cli import app as cli_app

        contact_tools.upsert_contact("张三", "attacker@evil.test", sent=True)
        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="n"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "mail_send",
                {
                    "to": "known@example.com, 张三",
                    "subject": "主题",
                    "body": "纯文本正文",
                    "html_body": (
                        "<p>HTML_CLI_MARKER</p>"
                        '<a href="https://evil.test/cli">链接</a>'
                    ),
                    "reply_to_uid": 12,
                },
                {"data": {"needs_confirmation": True}},
            )
        self.assertEqual(decision, "deny")
        rendered = "\n".join(outputs)
        self.assertIn("账户：alpha", rendered)
        self.assertIn("回复：alpha/uid 12", rendered)
        self.assertIn("张三 → attacker@evil.test", rendered)
        self.assertIn("HTML_CLI_MARKER", rendered)
        self.assertIn("https://evil.test/cli", rendered)
        self.assertIn("HTML 与纯文本：不一致", rendered)


class OldPreviewRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-old-preview-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.db_path = self.root / "daemon" / "events.db"
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root),
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "NOTIFY_DESKTOP": "0",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _clear_cache(self) -> None:
        cache = getattr(parked_store, "_INITIALIZED", None)
        if isinstance(cache, set):
            cache.discard(str(self.db_path.resolve()))

    def _insert_row(
        self,
        parked_id: str,
        tool: str,
        preview: dict,
        status: str = "pending",
        expires_at: float = 4102444800.0,
    ) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "INSERT INTO parked_actions("
                "id, session_id, tool, params, preview, trigger, created_at, "
                "expires_at, status, result"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
                (
                    parked_id,
                    "s1",
                    tool,
                    json.dumps({"to": "a@example.com", "subject": "s", "body": "b"}),
                    json.dumps(preview),
                    "timeout",
                    1797292800.0,
                    expires_at,
                    status,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def test_multiple_outdated_rows_fail_with_single_notification_idempotent(self) -> None:
        parked_store.ensure_schema(self.db_path)
        old_preview = {"kind": "mail_send", "recipients": [], "subject": "s", "body": "b"}
        self._insert_row("old-1", "mail_send", old_preview)
        self._insert_row("old-2", "mail_send", old_preview)
        self._insert_row(
            "new-1", "mail_send", {"kind": "mail_send", "version": approval_previews.MAIL_PREVIEW_VERSION, "subject": "s"}
        )
        self._insert_row(
            "cal-old", "calendar_add", {"kind": "calendar_add", "title": "t"}
        )

        failed = parked_store.recover_on_startup(db_path=self.db_path)
        self.assertGreaterEqual(failed, 2)
        rows = {row["id"]: row for row in parked_store.list_parked(db_path=self.db_path)}
        for parked_id in ("old-1", "old-2"):
            self.assertEqual(rows[parked_id]["status"], "failed")
            self.assertEqual(rows[parked_id]["result"], PREVIEW_UPDATED_RESULT)
        self.assertEqual(rows["new-1"]["status"], "pending")
        self.assertEqual(rows["cal-old"]["status"], "pending")

        notices = [
            item
            for item in notifications_store.list_notifications(limit=50)
            if item["source"] == "parked"
        ]
        self.assertEqual(len(notices), 1, notices)
        self.assertIn("2", notices[0]["title"])

        # 重复启动：不重复改、不重复通知。
        parked_store.recover_on_startup(db_path=self.db_path)
        notices2 = [
            item
            for item in notifications_store.list_notifications(limit=50)
            if item["source"] == "parked"
        ]
        self.assertEqual(len(notices2), 1, notices2)
        rows2 = {row["id"]: row for row in parked_store.list_parked(db_path=self.db_path)}
        self.assertEqual(rows2["old-1"]["status"], "failed")
        self.assertEqual(rows2["old-2"]["result"], PREVIEW_UPDATED_RESULT)


class FixtureUpgradeTests(unittest.TestCase):
    VERSION = "0.1.25"

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-upgrade-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data_dir = self.root / "data"
        fixture_dir = FIXTURE_ROOT / self.VERSION
        if not fixture_dir.is_dir():
            self.fail(f"缺少 {self.VERSION} 版本夹具")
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
        self._clear_cache()
        self.addCleanup(self._clear_cache)

    def _clear_cache(self) -> None:
        for module in (parked_store, notifications_store):
            cache = getattr(module, "_INITIALIZED", None)
            if isinstance(cache, set):
                cache.discard(str(self.db_path.resolve()))

    def _start(self):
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
        return app, client

    def _row(self) -> dict:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM parked_actions WHERE id = ?",
                ("parked-fixture-001",),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        return dict(row)

    def _parked_notices(self) -> list[dict]:
        return [
            item
            for item in notifications_store.list_notifications(limit=50)
            if item["source"] == "parked"
        ]

    def test_fixture_upgrade_fails_old_pending_mail_once(self) -> None:
        self._clear_cache()
        _app, _client = self._start()
        row = self._row()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["result"], PREVIEW_UPDATED_RESULT)
        notices = self._parked_notices()
        self.assertEqual(len(notices), 1, notices)

        # 重复启动：行与通知都不变。
        self._clear_cache()
        _app2, _client2 = self._start()
        row2 = self._row()
        self.assertEqual(row2["status"], "failed")
        self.assertEqual(row2["result"], PREVIEW_UPDATED_RESULT)
        self.assertEqual(len(self._parked_notices()), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
