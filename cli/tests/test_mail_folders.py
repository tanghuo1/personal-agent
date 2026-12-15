"""M1 多文件夹测试：IMAP LIST、folder 参数、modified UTF-7 编解码。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from tools import imap_utf7, mail_tools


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


def _raw_message(subject: str, body: str, sender: str = "sender@example.com") -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content(body)
    return message.as_bytes()


class FakeFolderIMAP:
    """支持 LIST / SELECT / UID SEARCH+FETCH 的假 IMAP 客户端。"""

    def __init__(self, messages=None, folders=None):
        self.messages = dict(messages or {})
        self.folders = list(folders or [])
        self.login_calls: list[tuple[str, str]] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.fetch_calls: list[tuple] = []
        self.list_calls = 0
        self.logout_called = False

    def login(self, user: str, credential: str):
        self.login_calls.append((user, credential))
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command: str, *args):
        return ("OK", [b"ID completed"])

    def list(self):
        self.list_calls += 1
        return ("OK", list(self.folders))

    def select(self, mailbox: str, readonly: bool = False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command: str, *args):
        command = command.upper()
        if command == "SEARCH":
            criteria = " ".join(str(item) for item in args if item is not None)
            uids = sorted(self.messages)
            if "UNSEEN" in criteria.upper():
                uids = [uid for uid in uids if uid != 1]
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


class FolderCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-mail-folders-")
        self.addCleanup(self._tmp.cleanup)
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


class ImapUtf7Tests(unittest.TestCase):
    def test_roundtrip_chinese_and_ampersand(self) -> None:
        for text in ("已发送", "收件箱", "A&B", "收件箱/2026 & 账单", "INBOX"):
            encoded = imap_utf7.encode_utf7(text)
            self.assertEqual(imap_utf7.decode_utf7(encoded), text)

    def test_ampersand_and_encoding_shape(self) -> None:
        self.assertEqual(imap_utf7.encode_utf7("A&B"), "A&-B")
        self.assertEqual(imap_utf7.decode_utf7("&-"), "&")
        encoded = imap_utf7.encode_utf7("已发送")
        self.assertTrue(encoded.startswith("&") and encoded.endswith("-"))
        self.assertNotIn("=", encoded)
        self.assertEqual(encoded, "&XfJT0ZAB-")
        # 纯 ASCII 可打印字符原样保留。
        self.assertEqual(imap_utf7.encode_utf7("Sent Items"), "Sent Items")
        self.assertEqual(imap_utf7.decode_utf7("INBOX"), "INBOX")

    def test_mixed_ascii_and_chinese(self) -> None:
        encoded = imap_utf7.encode_utf7("2026年账单")
        self.assertIn("2026", encoded)
        self.assertEqual(imap_utf7.decode_utf7(encoded), "2026年账单")


class MailListFoldersTests(FolderCase):
    def test_list_returns_three_folders_with_decoded_names(self) -> None:
        sent_encoded = imap_utf7.encode_utf7("已发送")
        folders = [
            b'(\\HasNoChildren) "/" "INBOX"',
            f'(\\Sent) "/" "{sent_encoded}"'.encode("ascii"),
            b'(\\HasNoChildren) "/" "Archive"',
        ]
        fake = FakeFolderIMAP(folders=folders)
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list_folders()

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["count"], 3)
        self.assertEqual(len(data["folders"]), 3)
        names = [item["name"] for item in data["folders"]]
        self.assertEqual(names, ["INBOX", "已发送", "Archive"])
        self.assertEqual(data["names"], names)
        self.assertEqual(data["folders"][1]["raw"], sent_encoded)
        self.assertEqual(data["folders"][0]["delimiter"], "/")
        self.assertTrue(fake.logout_called)

    def test_list_command_failure_returns_readable_error(self) -> None:
        class FailingListIMAP(FakeFolderIMAP):
            def list(self):
                return ("BAD", [b"list failed"])

        fake = FailingListIMAP()
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list_folders({})
        self.assertFalse(result["ok"])
        self.assertIn("文件夹失败", result["message"])
        self.assertTrue(fake.logout_called)


class FolderParameterTests(FolderCase):
    def test_mail_list_passes_folder_to_select(self) -> None:
        fake = FakeFolderIMAP(messages={1: _raw_message("主题", "正文")})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list({"folder": "Archive"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["folder"], "Archive")
        self.assertEqual(fake.select_calls, [("Archive", True)])

    def test_mail_list_encodes_chinese_folder_name(self) -> None:
        fake = FakeFolderIMAP(messages={1: _raw_message("主题", "正文")})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list({"folder": "已发送"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(fake.select_calls, [(imap_utf7.encode_utf7("已发送"), True)])

    def test_mail_read_passes_folder_to_select(self) -> None:
        fake = FakeFolderIMAP(messages={7: _raw_message("多文件夹邮件", "内容")})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_read({"uid": 7, "folder": "已发送"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["subject"], "多文件夹邮件")
        self.assertEqual(result["data"]["folder"], "已发送")
        self.assertEqual(fake.select_calls, [(imap_utf7.encode_utf7("已发送"), True)])

    def test_default_folder_is_inbox(self) -> None:
        fake = FakeFolderIMAP(messages={1: _raw_message("主题", "正文")})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_list({})
        self.assertTrue(result["ok"], result)
        self.assertEqual(fake.select_calls, [("INBOX", True)])


if __name__ == "__main__":
    unittest.main()
