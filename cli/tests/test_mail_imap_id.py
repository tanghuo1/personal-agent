"""S1：网易 163/126 要求 SELECT 之前发 IMAP ID，否则返回 Unsafe Login。

用一个线程内的假 IMAP 服务器复现：收到 SELECT 时若之前没有非空 ID，
就回 ``NO SELECT Unsafe Login``；修复后 ``mail_list`` 必须成功，
且服务器日志里 ID 出现在 SELECT 之前。
"""

from __future__ import annotations

import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from tools import mail_tools


class _FakeImapHandler(socketserver.StreamRequestHandler):
    """按行读、按行写并 flush；不用 makefile('rwb')，读写混用时容易卡死。"""

    def _send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def handle(self) -> None:
        server = self.server
        server.seen_id = False
        server.commands = []
        self._send("* OK Fake IMAP ready")
        while True:
            try:
                raw = self.rfile.readline()
            except (OSError, ConnectionError):
                return
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                continue
            parts = line.split(" ", 2)
            if len(parts) < 2:
                continue
            tag, command = parts[0], parts[1].upper()
            rest = parts[2] if len(parts) > 2 else ""
            server.commands.append(command)
            if command == "CAPABILITY":
                self._send("* CAPABILITY IMAP4rev1 ID")
                self._send(f"{tag} OK CAPABILITY done")
            elif command == "LOGIN":
                self._send(f"{tag} OK LOGIN done")
            elif command == "ID":
                # 空ID () 网易照样拒绝
                body = rest.strip().strip('"')
                server.seen_id = bool(body) and body != "()"
                self._send(f"* ID (\"name\" \"fake\")")
                self._send(f"{tag} OK ID done")
            elif command in ("SELECT", "EXAMINE"):
                if not server.seen_id:
                    self._send(
                        f"{tag} NO SELECT Unsafe Login. Please contact kefu@188.com"
                    )
                else:
                    self._send(f"* {server.message_count} EXISTS")
                    self._send(f"{tag} OK [READ-ONLY] SELECT done")
            elif command == "LOGOUT":
                self._send(f"* BYE Fake IMAP logging out")
                self._send(f"{tag} OK LOGOUT done")
                return
            else:
                self._send(f"{tag} OK {command} done")


class _FakeImapServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen_id = False
        self.commands: list[str] = []
        self.message_count = 0


class ImapIdBeforeSelectTests(unittest.TestCase):
    """登录后必须在 SELECT 之前发非空 ID。"""

    def setUp(self) -> None:
        self.server = _FakeImapServer(("127.0.0.1", 0), _FakeImapHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.data_dir = Path(tempfile.mkdtemp(prefix="pa-imap-id-")).resolve()
        import shutil

        self.addCleanup(shutil.rmtree, self.data_dir, ignore_errors=True)
        self.account = {
            "name": "netease",
            "imap_host": "127.0.0.1",
            "imap_port": self.port,
            "smtp_host": "127.0.0.1",
            "smtp_port": self.port,
            "user": "someone@163.com",
            "password": "app-password",
            "ssl": False,
        }
        import json

        env = patch.dict(
            "os.environ",
            {
                "DATA_DIR": str(self.data_dir),
                "MAIL_ACCOUNTS": json.dumps([self.account]),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _with_account(self):
        # 生产环境 ssl=false 时强制 STARTTLS，这是安全设计；
        # 假服务器没有 TLS，这里 mock 掉。ID 的时序逻辑不受影响。
        starttls = mock.patch.object(
            __import__("imaplib").IMAP4, "starttls", return_value=None
        )
        starttls.start()
        self.addCleanup(starttls.stop)
        return mock.patch.object(
            mail_tools._config, "get_mail_accounts", return_value=[self.account]
        )

    def test_mail_list_sends_id_before_select(self) -> None:
        with self._with_account():
            result = mail_tools.mail_list({"limit": 1})
        self.assertTrue(result.get("ok"), result)
        commands = self.server.commands
        self.assertIn("ID", commands)
        # mail_list 用 EXAMINE（只读 SELECT）；两者都算「SELECT 类」操作
        select_idx = next(
            (i for i, c in enumerate(commands) if c in ("SELECT", "EXAMINE")), None
        )
        self.assertIsNotNone(select_idx, f"没有看到 SELECT/EXAMINE：{commands}")
        self.assertLess(
            commands.index("ID"),
            select_idx,
            f"ID 必须在 SELECT 之前，实际顺序：{commands}",
        )

    def test_id_is_not_empty(self) -> None:
        with self._with_account():
            result = mail_tools.mail_list({"limit": 1})
        self.assertTrue(result.get("ok"), result)
        # 假服务器只在收到非空 ID 时才把 seen_id 置 True
        self.assertTrue(self.server.seen_id)


if __name__ == "__main__":
    unittest.main()
