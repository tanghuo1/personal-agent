"""B7：全盘模式（``AGENT_WORKSPACE=*``）下相对路径落到 ``workspace_base()``。

先红后绿：这些测试在 B7 改动前的代码上必须失败。

场景全部使用真实 ``workspace_root()`` / ``workspace_base()``（通过
``config.PROJECT_ROOT`` 指向临时工作区 + ``AGENT_WORKSPACE=*``），不 mock
边界守卫本身；只替换外部依赖（IMAP/SMTP 连接、下载 HTTP 传输）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

# 先按生产入口顺序初始化 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from tools import (  # noqa: E402
    attachment_tool,
    download_tool,
    file_reader,
    file_tools,
    mail_tools,
    patch_tool,
    registry,
)
from tools import _browser_support, ooxml_tool, path_safety  # noqa: E402

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "secret",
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


def _message_with_attachment(name: str, data: bytes) -> bytes:
    message = EmailMessage()
    message["From"] = "boss@example.com"
    message["To"] = "tester@qq.com"
    message["Subject"] = "B7 附件"
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content("请看附件")
    message.add_attachment(
        data, maintype="application", subtype="octet-stream", filename=name
    )
    return message.as_bytes()


SAMPLE = b"b7-full-disk-payload\n"


class _DownloadHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        if self.path == "/files/sample.bin":
            body = SAMPLE
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        del request, client_address


class _LoopbackTransport(httpx.BaseTransport):
    """把已校验的“公网”地址连接到本机测试服务器。"""

    def __init__(self, destination: tuple[str, int]) -> None:
        self._destination = destination
        self._inner = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host, port = self._destination
        headers = request.headers.copy()
        headers["Host"] = f"{host}:{port}"
        rewritten = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=host, port=port),
            headers=headers,
            content=request.read(),
            extensions=request.extensions,
        )
        return self._inner.handle_request(rewritten)

    def close(self) -> None:
        self._inner.close()


class FullDiskRelativePathTests(unittest.TestCase):
    """全盘模式：相对路径与默认落盘目录都应以 workspace_base() 为准。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _QuietServer(("127.0.0.1", 0), _DownloadHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        _, port = cls.server.server_address[:2]
        cls.base_url = f"http://download.test:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b7-full-disk-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self.data_env = patch.dict(
            os.environ,
            {
                "AGENT_WORKSPACE": "*",
                "PERSONAL_AGENT_WORKSPACE": "",
                "DATA_DIR": str(self.data_dir),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT]),
                "MCP_ENABLED": "0",
            },
            clear=False,
        )
        self.data_env.start()
        self.addCleanup(self.data_env.stop)
        root_patch = patch.object(config, "PROJECT_ROOT", self.workspace)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        token = config.set_permission_override(config.PERMISSION_MODE_AUTO)
        self.addCleanup(config.reset_permission_override, token)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

        resolver_patch = patch.object(
            download_tool, "_resolve_host", return_value=("8.8.8.8",)
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)
        transport_patch = patch.object(
            download_tool,
            "_make_transport",
            side_effect=lambda: _LoopbackTransport(self.server.server_address[:2]),
        )
        transport_patch.start()
        self.addCleanup(transport_patch.stop)

    def _rel(self, name: str) -> str:
        """每个用例独立的相对路径，避免撞到盘符根上已有文件。"""
        return f"b7-{self.root.name}/{name}"

    def _assert_full_disk_split(self) -> tuple[Path, Path]:
        root = config.workspace_root()
        base = config.workspace_base()
        self.assertEqual(base, self.workspace.resolve())
        self.assertNotEqual(
            os.path.normcase(str(root)), os.path.normcase(str(base))
        )
        return root, base

    def test_relative_path_helper_contract(self) -> None:
        root, base = self._assert_full_disk_split()
        rel = self._rel("helper/note.md")
        self.assertEqual(
            path_safety.join_workspace_base(rel), (base / rel).resolve()
        )
        self.assertEqual(path_safety.workspace_base_path(root), base.resolve())
        absolute = base / "absolute.md"
        self.assertEqual(path_safety.join_workspace_base(str(absolute)), absolute)

    def test_write_file_and_read_text_file_relative_paths_use_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        rel = self._rel("notes/sub/note.md")
        written = file_tools.write_file({"path": rel, "content": "B7 全盘相对路径"})
        self.assertTrue(written["ok"], written)
        expected = (base / rel).resolve()
        self.assertTrue(expected.is_file(), written)
        self.assertEqual(expected.read_text(encoding="utf-8"), "B7 全盘相对路径")
        self.assertFalse((root / rel).exists(), "write_file 的相对路径落到了盘符根")
        self.assertEqual(Path(written["data"]["path"]).resolve(), expected)
        self.assertEqual(written["data"]["relativePath"], rel)

        read = file_reader.read_text_file({"path": rel})
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["data"]["content"], "B7 全盘相对路径")
        self.assertEqual(Path(read["data"]["path"]).resolve(), expected)
        self.assertEqual(read["data"]["relativePath"], rel)

    def test_apply_patch_relative_path_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        rel = self._rel("patch_target.py")
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("a = 1\n", encoding="utf-8")
        patch = (
            f"--- a/{rel}\n+++ b/{rel}\n"
            "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n"
        )
        result = patch_tool.apply_patch({"patch": patch})
        self.assertTrue(result["ok"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "a = 2\n")
        self.assertFalse((root / rel).exists(), "apply_patch 的相对路径落到了盘符根")
        self.assertEqual(result["data"]["files"][0]["path"], rel)

    def test_download_url_default_artifacts_dir_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        self.assertEqual(
            download_tool._artifacts_dir().resolve(),
            (base / "artifacts").resolve(),
        )
        result = download_tool.download_url(
            {"url": f"{self.base_url}/files/sample.bin"}
        )
        self.assertTrue(result["ok"], result)
        expected = base / "artifacts" / "sample.bin"
        self.assertTrue(expected.is_file(), result)
        self.assertEqual(expected.read_bytes(), SAMPLE)
        self.assertFalse(
            (root / "artifacts" / "sample.bin").exists(),
            "download_url 默认落了盘符根 artifacts",
        )
        self.assertEqual(result["data"]["path"], "artifacts/sample.bin")

    def test_mail_save_attachment_relative_dest_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        fake = FakeIMAP({5: _message_with_attachment("report.pdf", b"B7 attachment")})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_save_attachment(
                {"uid": 5, "filename": "report.pdf", "dest": "b7_downloads"}
            )
        self.assertTrue(result["ok"], result)
        expected = base / "b7_downloads" / "report.pdf"
        self.assertTrue(expected.is_file(), result)
        self.assertEqual(expected.read_bytes(), b"B7 attachment")
        self.assertFalse(
            (root / "b7_downloads" / "report.pdf").exists(),
            "mail_save_attachment 的相对 dest 落到了盘符根",
        )
        self.assertEqual(Path(result["data"]["absolute_path"]).resolve(), expected.resolve())
        self.assertEqual(result["data"]["path"], "b7_downloads/report.pdf")

    def test_mail_send_relative_attachment_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        attachment = base / "b7_send.txt"
        attachment.write_text("相对附件", encoding="utf-8")
        smtp = FakeSMTP()
        with (
            patch.object(mail_tools, "_open_smtp", return_value=smtp),
            patch.object(mail_tools, "_open_imap", return_value=None),
        ):
            result = mail_tools.mail_send(
                {"to": "a@example.com", "body": "正文", "attachments": ["b7_send.txt"]}
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        parts = list(smtp.sent[0].iter_attachments())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_filename(), "b7_send.txt")
        self.assertFalse((root / "b7_send.txt").exists())

    def test_read_attachment_relative_path_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        rel = self._rel("b7_attach.csv")
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        content = b"name,value\nb7,42\n"
        target.write_bytes(content)
        result = attachment_tool.read_attachment({"path": rel})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["path"], rel)
        self.assertEqual(result["data"]["bytes"], len(content))
        self.assertEqual(result["data"]["format"], "csv")
        self.assertFalse((root / rel).exists())

    def test_office_document_relative_path_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        rel = self._rel("b7_note.docx")
        written = ooxml_tool.write_office_document(
            {"path": rel, "paragraphs": ["B7 正文"]}
        )
        self.assertTrue(written["ok"], written)
        expected = base / rel
        self.assertTrue(expected.is_file(), written)
        self.assertFalse((root / rel).exists(), "ooxml 相对路径落到了盘符根")
        read = ooxml_tool.read_office_document({"path": rel})
        self.assertTrue(read["ok"], read)
        self.assertIn("B7 正文", read["data"]["paragraphs"])

    def test_browser_screenshot_default_dir_uses_workspace_base(self) -> None:
        root, base = self._assert_full_disk_split()
        target = _browser_support._screenshot_path("b7-shot.png")
        self.assertEqual(target, (base / "artifacts" / "b7-shot.png").resolve())
        self.assertNotEqual(target.parent, (root / "artifacts").resolve())

    def test_restricted_mode_relative_paths_unchanged(self) -> None:
        with patch.dict(os.environ, {"AGENT_WORKSPACE": ""}, clear=False):
            self.assertEqual(
                config.workspace_root().resolve(), config.workspace_base().resolve()
            )
            result = file_tools.write_file(
                {"path": "b7_restricted_note.md", "content": "受限"}
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(
                (self.workspace / "b7_restricted_note.md").read_text(encoding="utf-8"),
                "受限",
            )
            read = file_reader.read_text_file({"path": "b7_restricted_note.md"})
            self.assertTrue(read["ok"], read)
            self.assertEqual(read["data"]["content"], "受限")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
