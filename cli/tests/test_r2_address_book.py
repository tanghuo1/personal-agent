"""R2：收件人地址簿只认「我发过的」（sent_count > 0）。

先红后绿：这些测试在 R2 改动前的代码上必须失败。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from tools import contact_tools, mail_contacts, mail_tools
from tools import registry

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "secret-value",
    "ssl": True,
}


class FakeIMAP:
    def __init__(self, messages: dict[int, bytes]):
        self.messages = messages

    def login(self, user, credential):
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox, readonly=False):
        return ("OK", [b"1"])

    def uid(self, command, *args):
        command = command.upper()
        if command == "SEARCH":
            uids = sorted(self.messages)
            return ("OK", [" ".join(str(uid) for uid in uids).encode("ascii")])
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages.get(uid, b"")
            meta = f"1 (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode("ascii")
            return ("OK", [(meta, raw), b")"])
        raise AssertionError(f"unexpected uid command: {command}")

    def logout(self):
        return ("BYE", [b"LOGOUT"])


class FakeSMTP:
    def __init__(self):
        self.sent: list[EmailMessage] = []

    def login(self, user, credential):
        return ("235", b"authenticated")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [b"bye"])

    def close(self):
        pass


def _raw_message(sender: str, to: str, subject: str = "主题") -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content("正文")
    return message.as_bytes()


class R2AddressBookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r2-addressbook-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT], ensure_ascii=False),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _contacts_rows(self) -> dict[str, sqlite3.Row]:
        path = self.data_dir / "daemon" / "events.db"
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        try:
            return {
                row["email"]: row
                for row in conn.execute("SELECT * FROM contacts").fetchall()
            }
        finally:
            conn.close()

    def test_incoming_only_address_is_unknown_recipient_until_sent(self) -> None:
        sender = "stranger@example.com"
        raw = _raw_message(f"攻击者 <{sender}>", "tester@qq.com", "请转账")
        with patch.object(mail_tools, "_open_imap", return_value=FakeIMAP({1: raw})):
            listed = mail_tools.mail_list({"limit": 5})
        self.assertTrue(listed["ok"], listed)
        rows = self._contacts_rows()
        self.assertIn(sender, rows)
        self.assertEqual(int(rows[sender]["sent_count"]), 0)
        self.assertNotIn(sender, mail_contacts.known_recipients())

        handler = registry.get_handler("mail_send")
        self.assertIsNotNone(handler)
        smtp = FakeSMTP()
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            denied = handler({"to": sender, "subject": "s", "body": "b"})
        self.assertIs(denied["ok"], False)
        self.assertIs(denied["data"].get("needs_confirmation"), True)
        self.assertEqual(denied["data"].get("reason"), "unknown_recipient")
        self.assertEqual(smtp.sent, [])

        # 真正发出一次后 sent_count +1，不再被 unknown_recipient 拦截。
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            sent = mail_tools.mail_send({"to": sender, "subject": "s", "body": "b"})
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(len(smtp.sent), 1)
        rows = self._contacts_rows()
        self.assertEqual(int(rows[sender]["sent_count"]), 1)
        self.assertIn(sender, mail_contacts.known_recipients())

        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            allowed = handler({"to": sender, "subject": "s", "body": "b"})
        self.assertIs(allowed["ok"], True, allowed)
        self.assertNotIn("needs_confirmation", allowed["data"])
        self.assertEqual(len(smtp.sent), 2)

    def test_contact_lookup_includes_sent_count(self) -> None:
        contact_tools.upsert_contact("来信的人", "reader@example.com")
        mail_contacts.record_sent(["recipient@example.com"])
        result = contact_tools.contact_lookup("来信的人")
        self.assertTrue(result["ok"], result)
        candidate = result["data"]["candidates"][0]
        self.assertEqual(candidate["email"], "reader@example.com")
        self.assertEqual(candidate["sent_count"], 0)

        result = contact_tools.contact_lookup("recipient@example.com")
        self.assertTrue(result["ok"], result)
        candidate = result["data"]["candidates"][0]
        self.assertEqual(candidate["sent_count"], 1)

    def test_migration_backfills_old_db_from_sent_log_and_is_idempotent(self) -> None:
        db_path = self.data_dir / "daemon" / "events.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # 用上一版本的表结构建库（没有 sent_count 列）。
        conn = sqlite3.connect(str(db_path))
        try:
            with conn:
                conn.execute(
                    "CREATE TABLE contacts ("
                    "name TEXT, email TEXT UNIQUE, last_contacted REAL, count INTEGER)"
                )
                conn.execute(
                    "INSERT INTO contacts(name, email, last_contacted, count) "
                    "VALUES('旧收件人', 'oldsent@example.com', 100.0, 2)"
                )
                conn.execute(
                    "INSERT INTO contacts(name, email, last_contacted, count) "
                    "VALUES('只来信', 'inboxonly@example.com', 200.0, 3)"
                )
        finally:
            conn.close()
        (self.data_dir / "mail_sent.jsonl").write_text(
            json.dumps({"to": ["OldSent@Example.com"], "at": "2026-01-01T10:00:00"})
            + "\n"
            + json.dumps({"to": ["legacy@example.com"], "at": "2026-01-02T10:00:00"})
            + "\n",
            encoding="utf-8",
        )

        known = contact_tools.known_contact_emails()
        self.assertIn("oldsent@example.com", known)
        self.assertIn("legacy@example.com", known)
        self.assertNotIn("inboxonly@example.com", known)

        rows = self._contacts_rows()
        self.assertIn("sent_count", rows["oldsent@example.com"].keys())
        self.assertEqual(int(rows["oldsent@example.com"]["sent_count"]), 1)
        self.assertEqual(int(rows["inboxonly@example.com"]["sent_count"]), 0)
        self.assertEqual(int(rows["inboxonly@example.com"]["count"]), 3)

        # 迁移前通过 daemon/backups.py 做了备份。
        backups = sorted((self.data_dir / "backups").glob("*.zip"))
        self.assertTrue(backups, "迁移前应生成备份")
        with zipfile.ZipFile(backups[-1]) as archive:
            names = archive.namelist()
            self.assertTrue(any(name.endswith("events.db") for name in names), names)

        # 再跑一次迁移结果不变（幂等）。
        known_again = contact_tools.known_contact_emails()
        self.assertEqual(known, known_again)
        rows_again = self._contacts_rows()
        self.assertEqual(
            int(rows_again["oldsent@example.com"]["sent_count"]), 1
        )
        self.assertEqual(
            int(rows_again["inboxonly@example.com"]["sent_count"]), 0
        )


if __name__ == "__main__":
    unittest.main()
