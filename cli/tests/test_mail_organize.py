"""M4 邮件整理：mark / move / archive 的 IMAP 调用与注册表权限标注。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import mail_tools, registry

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


class FakeOrganizeIMAP:
    def __init__(self, folders=None):
        self.folders = list(folders or [b'(\\HasNoChildren) "/" "INBOX"'])
        self.select_calls: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[str, tuple]] = []
        self.create_calls: list[str] = []
        self.expunge_calls = 0
        self.sequence: list[str] = []

    def login(self, user, credential):
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox, readonly=False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command, *args):
        command = command.upper()
        self.uid_calls.append((command, args))
        self.sequence.append(command)
        return ("OK", [b"1"])

    def list(self):
        return ("OK", list(self.folders))

    def create(self, mailbox):
        self.create_calls.append(mailbox)
        self.sequence.append(f"CREATE:{mailbox}")
        self.folders.append(f'(\\HasNoChildren) "/" "{mailbox}"'.encode("ascii"))
        return ("OK", [b"CREATED"])

    def expunge(self):
        self.expunge_calls += 1
        self.sequence.append("EXPUNGE")
        return ("OK", [b"1"])

    def logout(self):
        return ("BYE", [b"LOGOUT"])


class MailOrganizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="mail-organize-")
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(Path(self.temp.name) / "data"),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT]),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _run(self, handler, params, imap):
        with patch.object(mail_tools, "_open_imap", return_value=imap) as open_imap:
            result = handler(params)
        return result, open_imap

    def test_mark_uses_store_with_correct_flags(self) -> None:
        expected = {
            "read": ("+FLAGS", "\\Seen"),
            "unread": ("-FLAGS", "\\Seen"),
            "flagged": ("+FLAGS", "\\Flagged"),
            "unflagged": ("-FLAGS", "\\Flagged"),
        }
        for flag, (operation, imap_flag) in expected.items():
            with self.subTest(flag=flag):
                imap = FakeOrganizeIMAP()
                result, _ = self._run(
                    mail_tools.mail_mark, {"uid": 5, "flag": flag}, imap
                )
                self.assertTrue(result["ok"], result)
                stores = [
                    args
                    for command, args in imap.uid_calls
                    if command == "STORE"
                ]
                self.assertEqual(len(stores), 1)
                args = stores[0]
                self.assertEqual(args[0], "5")
                self.assertEqual(args[1], operation)
                self.assertIn(imap_flag, args[2])
                # 修改型操作必须可写选中文件夹。
                self.assertEqual(imap.select_calls[-1], ("INBOX", False))

    def test_mark_rejects_unknown_flag(self) -> None:
        imap = FakeOrganizeIMAP()
        result, open_imap = self._run(
            mail_tools.mail_mark, {"uid": 5, "flag": "deleted"}, imap
        )
        self.assertFalse(result["ok"])
        self.assertIn("flag", result["message"])
        open_imap.assert_not_called()

    def test_move_copies_then_marks_deleted_and_expunges(self) -> None:
        imap = FakeOrganizeIMAP()
        result, open_imap = self._run(
            mail_tools.mail_move, {"uid": 9, "folder": "Later"}, imap
        )
        self.assertTrue(result["ok"], result)
        open_imap.assert_called_once()
        self.assertEqual(imap.select_calls[-1], ("INBOX", False))
        self.assertEqual(imap.sequence, ["COPY", "STORE", "EXPUNGE"])
        copy_args = next(args for cmd, args in imap.uid_calls if cmd == "COPY")
        self.assertEqual(copy_args, ("9", "Later"))
        store_args = next(args for cmd, args in imap.uid_calls if cmd == "STORE")
        self.assertEqual(store_args[0], "9")
        self.assertEqual(store_args[1], "+FLAGS")
        self.assertIn("\\Deleted", store_args[2])
        self.assertEqual(imap.expunge_calls, 1)

    def test_archive_creates_missing_folder_then_moves(self) -> None:
        imap = FakeOrganizeIMAP()  # 只有 INBOX
        result, _ = self._run(mail_tools.mail_archive, {"uid": 3}, imap)
        self.assertTrue(result["ok"], result)
        self.assertEqual(imap.create_calls, ["Archive"])
        self.assertEqual(
            imap.sequence, ["CREATE:Archive", "COPY", "STORE", "EXPUNGE"]
        )
        copy_args = next(args for cmd, args in imap.uid_calls if cmd == "COPY")
        self.assertEqual(copy_args, ("3", "Archive"))
        store_args = next(args for cmd, args in imap.uid_calls if cmd == "STORE")
        self.assertIn("\\Deleted", store_args[2])
        self.assertEqual(imap.expunge_calls, 1)

    def test_archive_does_not_create_when_folder_exists(self) -> None:
        imap = FakeOrganizeIMAP(
            folders=[
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\HasNoChildren) "/" "Archive"',
            ]
        )
        result, _ = self._run(mail_tools.mail_archive, {"uid": 3}, imap)
        self.assertTrue(result["ok"], result)
        self.assertEqual(imap.create_calls, [])
        self.assertEqual(imap.sequence, ["COPY", "STORE", "EXPUNGE"])

    def test_registry_marks_organize_tools_mutating_and_confirm_required(self) -> None:
        for name in ("mail_mark", "mail_move", "mail_archive"):
            with self.subTest(tool=name):
                spec = registry.TOOL_REGISTRY[name]
                self.assertIs(spec.mutating, True)
                self.assertIs(spec.confirm_required, True)
                self.assertIn(name, {item["function"]["name"] for item in registry.get_tool_schemas()})
                self.assertNotIn(
                    name,
                    {item["function"]["name"] for item in registry.get_tool_schemas(mode="plan")},
                )


if __name__ == "__main__":
    unittest.main()
