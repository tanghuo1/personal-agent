"""M2 邮件搜索测试：IMAP SEARCH CHARSET UTF-8 与本地 FTS5 回退。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from tools import mail_tools


def _account():
    return {
        "name": "qq",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "user": "tester@qq.com",
        "pass": "pw-123456",
        "ssl": True,
    }


def _raw_message(subject: str, body: str, sender: str = "boss@example.com") -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Tue, 02 Jan 2024 10:00:00 +0800"
    message.set_content(body)
    return message.as_bytes()


class FakeSearchIMAP:
    """可配置 SEARCH 成功/失败行为的假 IMAP 客户端。"""

    def __init__(self, messages, *, fail_charset_search: bool = False):
        self.messages = dict(messages)
        self.fail_charset_search = fail_charset_search
        self.search_calls: list[tuple] = []
        self.fetch_calls: list[tuple] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.logout_called = False

    def login(self, user: str, credential: str):
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command: str, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox: str, readonly: bool = False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command: str, *args):
        command = command.upper()
        if command == "SEARCH":
            self.search_calls.append(args)
            joined = " ".join(str(item) for item in args if item is not None)
            if self.fail_charset_search and "CHARSET" in joined.upper():
                return ("BAD", [b"CHARSET UTF-8 unsupported"])
            if "ALL" in joined.upper() or len(args) == 0:
                uids = sorted(self.messages, reverse=True)
                return ("OK", [" ".join(str(uid) for uid in uids).encode("ascii")])
            if self.fail_charset_search:
                return ("BAD", [b"search failed"])
            # IMAP SEARCH 成功场景：返回全部 uid，模拟服务器命中。
            uids = sorted(self.messages, reverse=True)
            return ("OK", [" ".join(str(uid) for uid in uids).encode("ascii")])
        if command == "FETCH":
            self.fetch_calls.append(args)
            uid = int(args[0])
            raw = self.messages.get(uid, b"")
            meta = f"1 (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode("ascii")
            return ("OK", [(meta, raw), b")"])
        raise AssertionError(f"unexpected IMAP command: {command}")

    def logout(self):
        self.logout_called = True
        return ("BYE", [b"LOGOUT"])

    def shutdown(self):
        pass


class MailSearchCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-mail-search-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self._tmp.name,
                "MAIL_ACCOUNTS": json.dumps([_account()]),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _messages(self):
        return {
            1: _raw_message("季度报告", "请查收第三季度报告", "alice@example.com"),
            2: _raw_message("会议纪要", "周会记录", "bob@example.com"),
            3: _raw_message("Invoice 2024", "payment due", "finance@example.com"),
        }


class MailSearchImapTests(MailSearchCase):
    def test_imap_search_success_returns_source_imap(self) -> None:
        fake = FakeSearchIMAP(self._messages())
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_search("季度报告")

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["source"], "imap")
        self.assertEqual(data["folder"], "INBOX")
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["messages"][0]["uid"], 3)
        self.assertEqual(data["messages"][2]["subject"], "季度报告")
        # 第一条 SEARCH 命令带 CHARSET UTF-8 与 TEXT 条件。
        first_args = fake.search_calls[0]
        self.assertIn("CHARSET", first_args)
        self.assertIn("UTF-8", first_args)
        self.assertTrue(any('TEXT "季度报告"' in str(arg) for arg in first_args))
        self.assertTrue(fake.logout_called)

    def test_from_subject_since_are_joined_into_search_command(self) -> None:
        fake = FakeSearchIMAP(self._messages())
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_search(
                query="发票",
                from_addr="boss@example.com",
                subject="报销",
                since="2024-01-02",
            )
        self.assertTrue(result["ok"], result)
        args = fake.search_calls[0]
        joined = " ".join(str(arg) for arg in args)
        self.assertIn("CHARSET", args)
        self.assertIn("UTF-8", args)
        self.assertIn('FROM "boss@example.com"', joined)
        self.assertIn('SUBJECT "报销"', joined)
        self.assertIn("SINCE 02-Jan-2024", joined)
        self.assertIn('TEXT "发票"', joined)


class MailSearchLocalFallbackTests(MailSearchCase):
    def test_search_error_falls_back_to_local_fts(self) -> None:
        fake = FakeSearchIMAP(self._messages(), fail_charset_search=True)
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_search("季度报告")

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["source"], "local")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["messages"][0]["uid"], 1)
        self.assertEqual(data["messages"][0]["subject"], "季度报告")
        # 本地索引库确实建在 DATA_DIR 下。
        self.assertTrue((self.root / mail_tools.MAIL_INDEX_FILENAME).exists())
        # 首次带 CHARSET 失败，随后用 ALL 拉最近邮件。
        self.assertTrue(any("CHARSET" in " ".join(map(str, args)) for args in fake.search_calls))
        self.assertTrue(any("ALL" in " ".join(map(str, args)) for args in fake.search_calls))

    def test_local_fallback_filters_from_subject_and_since(self) -> None:
        fake = FakeSearchIMAP(self._messages(), fail_charset_search=True)
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_search(
                query="报告",
                from_addr="alice",
                subject="季度",
                since="2024-01-01",
            )
        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["source"], "local")
        self.assertEqual([item["uid"] for item in data["messages"]], [1])

        # 不匹配的 from_addr 应过滤掉。
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            filtered = mail_tools.mail_search(
                query="报告", from_addr="nobody@example.com"
            )
        self.assertTrue(filtered["ok"], filtered)
        self.assertEqual(filtered["data"]["source"], "local")
        self.assertEqual(filtered["data"]["messages"], [])

    def test_local_fallback_english_query_and_short_query(self) -> None:
        fake = FakeSearchIMAP(self._messages(), fail_charset_search=True)
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            english = mail_tools.mail_search("invoice")
        self.assertTrue(english["ok"], english)
        self.assertEqual(english["data"]["source"], "local")
        self.assertEqual([item["uid"] for item in english["data"]["messages"]], [3])

        with patch.object(mail_tools, "_open_imap", return_value=fake):
            short = mail_tools.mail_search("报告")
        self.assertTrue(short["ok"], short)
        self.assertIn(1, [item["uid"] for item in short["data"]["messages"]])


if __name__ == "__main__":
    unittest.main()
