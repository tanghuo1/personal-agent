"""M8 联系人：邮件头自动建联系人、lookup、mail_send 名字解析与地址簿切换。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from tools import contact_tools, mail_contacts, mail_tools

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "app-specific-secret",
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


class ContactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="contacts-")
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

    def _contacts_rows(self) -> list[sqlite3.Row]:
        path = self.data_dir / "daemon" / "events.db"
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM contacts").fetchall()
        finally:
            conn.close()

    def test_mail_list_auto_creates_contacts_from_from_and_to_headers(self) -> None:
        raw = _raw_message(
            "张三 <zhang@example.com>", "李四 <li@example.com>", "你好"
        )
        fake = FakeIMAP({1: raw})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list({"limit": 5})
        self.assertTrue(result["ok"], result)
        rows = {row["email"]: row for row in self._contacts_rows()}
        self.assertIn("zhang@example.com", rows)
        self.assertEqual(rows["zhang@example.com"]["name"], "张三")
        self.assertEqual(rows["zhang@example.com"]["count"], 1)
        self.assertGreater(rows["zhang@example.com"]["last_contacted"], 0)
        self.assertIn("li@example.com", rows)
        self.assertEqual(rows["li@example.com"]["name"], "李四")

    def test_mail_send_auto_creates_contact_from_to_header(self) -> None:
        smtp = FakeSMTP()
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = mail_tools.mail_send(
                {
                    "to": "王五 <wang@example.com>",
                    "subject": "hi",
                    "body": "body",
                }
            )
        self.assertTrue(result["ok"], result)
        rows = {row["email"]: row for row in self._contacts_rows()}
        self.assertIn("wang@example.com", rows)
        self.assertEqual(rows["wang@example.com"]["name"], "王五")
        self.assertEqual(rows["wang@example.com"]["count"], 1)

    def test_contact_lookup_unique_multiple_and_none(self) -> None:
        contact_tools.upsert_contact("张三", "zhang@example.com")
        contact_tools.upsert_contact("张四", "zhangsi@example.com")
        contact_tools.upsert_contact("李四", "li@example.com")

        unique = contact_tools.contact_lookup("李四")
        self.assertTrue(unique["ok"], unique)
        self.assertEqual(len(unique["data"]["candidates"]), 1)
        self.assertEqual(unique["data"]["candidates"][0]["email"], "li@example.com")

        multiple = contact_tools.contact_lookup("张")
        self.assertTrue(multiple["ok"], multiple)
        emails = {item["email"] for item in multiple["data"]["candidates"]}
        self.assertEqual(emails, {"zhang@example.com", "zhangsi@example.com"})

        none = contact_tools.contact_lookup("不存在")
        self.assertTrue(none["ok"], none)
        self.assertEqual(none["data"]["candidates"], [])

    def test_mail_send_resolves_name_to_unique_contact(self) -> None:
        contact_tools.upsert_contact("张三", "zhang@example.com")
        smtp = FakeSMTP()
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = mail_tools.mail_send(
                {"to": "张三", "subject": "hi", "body": "body"}
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["to"], ["zhang@example.com"])
        self.assertEqual(len(smtp.sent), 1)
        self.assertEqual(smtp.sent[0]["To"], "zhang@example.com")

    def test_mail_send_ambiguous_name_returns_candidates_without_sending(self) -> None:
        contact_tools.upsert_contact("张三", "zhang@example.com")
        contact_tools.upsert_contact("张四", "zhangsi@example.com")
        smtp = FakeSMTP()
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = mail_tools.mail_send(
                {"to": "张", "subject": "hi", "body": "body"}
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["data"].get("reason"), "ambiguous_contact")
        self.assertEqual(len(result["data"].get("candidates") or []), 2)
        self.assertEqual(smtp.sent, [])

    def test_mail_send_unknown_name_fails_without_sending(self) -> None:
        smtp = FakeSMTP()
        with patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = mail_tools.mail_send(
                {"to": "无名氏", "subject": "hi", "body": "body"}
            )
        self.assertFalse(result["ok"])
        self.assertIn("格式不正确", result["message"])
        self.assertEqual(smtp.sent, [])

    def test_known_recipients_reads_contacts_table(self) -> None:
        # R2：只从来信头部收集的联系人（sent_count=0）不再算已知收件人。
        contact_tools.upsert_contact("", "direct@example.com")
        # 新库已有 sent_count 列，直接写 jsonl 不会触发迁移回填。
        (self.data_dir / "mail_sent.jsonl").write_text(
            json.dumps({"to": ["legacy@example.com"], "at": "2026-01-01"}) + "\n",
            encoding="utf-8",
        )
        known = mail_contacts.known_recipients()
        self.assertNotIn("direct@example.com", known)
        self.assertNotIn("legacy@example.com", known)

        mail_contacts.record_sent(["sent@example.com"])
        self.assertIn("sent@example.com", mail_contacts.known_recipients())


if __name__ == "__main__":
    unittest.main()
