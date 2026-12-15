"""M3 回复与附件：In-Reply-To/References、附件大小与工作区限制、HTML 双版本。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from tools import file_tools, mail_tools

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
        self.select_calls: list[tuple[str, bool]] = []

    def login(self, user, credential):
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox, readonly=False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command, *args):
        command = command.upper()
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


def _original_message(subject: str, message_id: str) -> bytes:
    message = EmailMessage()
    message["From"] = "boss@example.com"
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message.set_content("原始正文")
    return message.as_bytes()


class MailReplyAttachTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="mail-reply-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT]),
                "AGENT_WORKSPACE": str(self.workspace),
                "PERSONAL_AGENT_WORKSPACE": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _send(self, params: dict, imap: FakeIMAP | None = None):
        smtp = FakeSMTP()
        with (
            patch.object(mail_tools, "_open_smtp", return_value=smtp),
            patch.object(
                mail_tools,
                "_open_imap",
                return_value=imap or FakeIMAP({}),
            ) as open_imap,
        ):
            result = mail_tools.mail_send({"to": "a@example.com", "body": "回复", **params})
        return result, smtp, open_imap

    def test_reply_to_uid_sets_in_reply_to_references_and_re_subject(self) -> None:
        imap = FakeIMAP({7: _original_message("项目进度", "<orig-7@example.com>")})
        result, smtp, open_imap = self._send(
            {"reply_to_uid": 7, "body": "收到"}, imap
        )
        self.assertTrue(result["ok"], result)
        open_imap.assert_called_once()
        sent = smtp.sent[0]
        self.assertEqual(sent["Subject"], "Re: 项目进度")
        self.assertEqual(sent["In-Reply-To"], "<orig-7@example.com>")
        self.assertEqual(sent["References"], "<orig-7@example.com>")
        self.assertTrue(sent.get_body(("plain",)).get_content().strip() == "收到")

    def test_reply_subject_already_prefixed_is_not_duplicated(self) -> None:
        imap = FakeIMAP({8: _original_message("Re: 项目进度", "<orig-8@example.com>")})
        result, smtp, _ = self._send({"reply_to_uid": 8}, imap)
        self.assertTrue(result["ok"], result)
        self.assertEqual(smtp.sent[0]["Subject"], "Re: 项目进度")

    def test_oversize_attachment_rejected_before_smtp(self) -> None:
        big = self.workspace / "big.bin"
        with big.open("wb") as handle:
            handle.truncate(mail_tools.MAX_ATTACHMENT_BYTES + 1)
        with patch.object(
            file_tools,
            "_workspace_root",
            return_value=self.workspace,
        ):
            result, smtp, _ = self._send({"attachments": [str(big)]})
        self.assertFalse(result["ok"])
        self.assertIn("20MB", result["message"])
        self.assertEqual(smtp.sent, [])

    def test_total_attachment_size_limit_rejected(self) -> None:
        first = self.workspace / "a.bin"
        second = self.workspace / "b.bin"
        each = 13 * 1024 * 1024
        for path in (first, second):
            with path.open("wb") as handle:
                handle.truncate(each)
        with patch.object(
            file_tools,
            "_workspace_root",
            return_value=self.workspace,
        ):
            result, smtp, _ = self._send(
                {"attachments": [str(first), str(second)]}
            )
        self.assertFalse(result["ok"])
        self.assertIn("25MB", result["message"])
        self.assertEqual(smtp.sent, [])

    def test_attachment_outside_workspace_rejected(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        with patch.object(
            file_tools,
            "_workspace_root",
            return_value=self.workspace,
        ):
            result, smtp, _ = self._send({"attachments": [str(outside)]})
        self.assertFalse(result["ok"])
        self.assertIn("工作区", result["message"])
        self.assertEqual(smtp.sent, [])

    def test_attachment_inside_workspace_is_added(self) -> None:
        attachment = self.workspace / "report.txt"
        attachment.write_text("附件内容", encoding="utf-8")
        with patch.object(
            file_tools,
            "_workspace_root",
            return_value=self.workspace,
        ):
            result, smtp, _ = self._send({"attachments": ["report.txt"]})
        self.assertTrue(result["ok"], result)
        sent = smtp.sent[0]
        parts = list(sent.iter_attachments())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_filename(), "report.txt")
        self.assertEqual(
            (parts[0].get_payload(decode=True) or b"").decode("utf-8"),
            "附件内容",
        )

    def test_html_body_generates_plain_and_html_alternatives(self) -> None:
        html = (
            "<html><body><h1>标题</h1><p>你好 &amp; 世界</p>"
            "<script>bad()</script></body></html>"
        )
        result, smtp, _ = self._send({"html_body": html, "body": ""})
        self.assertTrue(result["ok"], result)
        sent = smtp.sent[0]
        self.assertEqual(sent.get_content_type(), "multipart/alternative")
        plain = sent.get_body(preferencelist=("plain",))
        html_part = sent.get_body(preferencelist=("html",))
        self.assertIsNotNone(plain)
        self.assertIsNotNone(html_part)
        assert plain is not None and html_part is not None
        self.assertEqual(plain.get_content_type(), "text/plain")
        self.assertEqual(html_part.get_content_type(), "text/html")
        plain_text = plain.get_content()
        self.assertIn("标题", plain_text)
        self.assertIn("你好 & 世界", plain_text)
        self.assertNotIn("bad()", plain_text)
        self.assertIn("<h1>标题</h1>", html_part.get_content())


if __name__ == "__main__":
    unittest.main()
