"""R4：附件只允许工作区内文件（全盘模式也一样）。

先红后绿：这些测试在 R4 改动前的代码上必须失败。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config
from tools import mail_tools

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "dummy-pass",
    "ssl": True,
}


class FakeSMTP:
    def __init__(self):
        self.sent = []

    def login(self, user, credential):
        return ("235", b"authenticated")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [b"bye"])

    def close(self):
        pass


class R4AttachmentWorkspaceTests(unittest.TestCase):
    """附件必须落在真实工作区内，全盘模式也不放行工作区外文件。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r4-mail-attach-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.outside_dir = self.root / "outside"
        self.workspace.mkdir()
        self.outside_dir.mkdir()
        self.outside = self.outside_dir / "id_rsa"
        self.outside.write_text("secret", encoding="utf-8")
        root_patch = patch.object(config, "PROJECT_ROOT", self.workspace)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT]),
                "AGENT_WORKSPACE": "",
                "PERSONAL_AGENT_WORKSPACE": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _send(self, attachments: list[str]):
        smtp = FakeSMTP()
        with (
            patch.object(mail_tools, "_open_smtp", return_value=smtp),
            patch.object(mail_tools, "_open_imap", return_value=None),
        ):
            result = mail_tools.mail_send(
                {"to": "a@example.com", "body": "正文", "attachments": attachments}
            )
        return result, smtp

    def test_unrestricted_rejects_outside_workspace(self) -> None:
        with patch.dict(os.environ, {"AGENT_WORKSPACE": "*"}, clear=False):
            result, smtp = self._send([str(self.outside)])
        self.assertFalse(result["ok"], result)
        self.assertIn("复制到工作区", result["message"])
        self.assertEqual(smtp.sent, [])

    def test_unrestricted_allows_inside_workspace(self) -> None:
        attachment = self.workspace / "report.txt"
        attachment.write_text("附件内容", encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_WORKSPACE": "*"}, clear=False):
            result, smtp = self._send([str(attachment)])
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        parts = list(smtp.sent[0].iter_attachments())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_filename(), "report.txt")

    def test_normal_mode_behavior_unchanged(self) -> None:
        inside = self.workspace / "note.txt"
        inside.write_text("内容", encoding="utf-8")
        ok_result, smtp = self._send(["note.txt"])
        self.assertTrue(ok_result["ok"], ok_result)
        self.assertEqual(len(smtp.sent), 1)

        outside_result, smtp2 = self._send([str(self.outside)])
        self.assertFalse(outside_result["ok"], outside_result)
        self.assertEqual(smtp2.sent, [])


if __name__ == "__main__":
    unittest.main()
