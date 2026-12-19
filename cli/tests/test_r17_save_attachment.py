"""R17：mail_save_attachment 把邮件附件保存到工作区。

先红后绿：这些测试在 R17 改动前的代码上必须失败。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from agent import config
from tools import mail_tools, registry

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


def _message_with_attachments(
    attachments: list[tuple[str, bytes]], subject: str = "带附件"
) -> bytes:
    message = EmailMessage()
    message["From"] = "boss@example.com"
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content("请看附件")
    for name, data in attachments:
        message.add_attachment(
            data,
            maintype="application",
            subtype="octet-stream",
            filename=name,
        )
    return message.as_bytes()


class R17SaveAttachmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r17-save-attach-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.outside = self.root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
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
                "MCP_ENABLED": "0",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def _save(
        self, params: dict, attachments: list[tuple[str, bytes]] | None = None, uid: int = 5
    ) -> dict:
        raw = _message_with_attachments(
            attachments or [("report.pdf", b"%PDF-1.4 hello")]
        )
        fake = FakeIMAP({uid: raw})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            return mail_tools.mail_save_attachment(params)

    def test_save_attachment_success(self) -> None:
        result = self._save(
            {"uid": 5, "filename": "report.pdf", "dest": "downloads"}
        )
        self.assertTrue(result["ok"], result)
        target = self.workspace / "downloads" / "report.pdf"
        self.assertTrue(target.is_file(), result)
        self.assertEqual(target.read_bytes(), b"%PDF-1.4 hello")
        data = result["data"]
        self.assertEqual(data["filename"], "report.pdf")
        self.assertEqual(data["uid"], 5)
        self.assertEqual(data["bytes"], len(b"%PDF-1.4 hello"))
        self.assertEqual(Path(data["path"]).as_posix(), "downloads/report.pdf")

    def test_missing_attachment_rejected(self) -> None:
        result = self._save(
            {"uid": 5, "filename": "nope.pdf", "dest": "downloads"}
        )
        self.assertFalse(result["ok"], result)

    def test_dest_outside_workspace_rejected(self) -> None:
        cases = [
            str(self.outside),
            "../outside",
            str(self.outside / "nested"),
        ]
        for dest in cases:
            with self.subTest(dest=dest):
                result = self._save(
                    {"uid": 5, "filename": "report.pdf", "dest": dest}
                )
                self.assertFalse(result["ok"], result)
                self.assertFalse((self.outside / "report.pdf").exists())
                self.assertFalse((self.outside / "nested" / "report.pdf").exists())

    def test_dest_outside_rejected_in_unrestricted_mode(self) -> None:
        with patch.dict(os.environ, {"AGENT_WORKSPACE": "*"}, clear=False):
            result = self._save(
                {"uid": 5, "filename": "report.pdf", "dest": str(self.outside)}
            )
        self.assertFalse(result["ok"], result)
        self.assertFalse((self.outside / "report.pdf").exists())

    def test_filename_reserved_name_with_trailing_space_and_dot(self) -> None:
        """B5：主名尾随空格/点也要按 Windows 保留名清洗（con .txt 等）。"""
        from tools._mail_attach import _sanitize_attachment_filename

        for raw in ("con .txt", "NUL.tar.gz", "aux ."):
            with self.subTest(raw=raw):
                cleaned = _sanitize_attachment_filename(raw)
                self.assertTrue(cleaned.startswith("_"), cleaned)
                self.assertFalse(cleaned.endswith((" ", ".")), cleaned)

        self.assertEqual(_sanitize_attachment_filename("con .txt"), "_con .txt")

    def test_filename_sanitized_for_traversal_and_reserved_names(self) -> None:
        attachments = [
            ("../../evil.txt", b"evil"),
            ("sub/dir/note.txt", b"note"),
            ("a\\b\\win.txt", b"win"),
            ("CON.txt", b"con"),
            ("nul", b"nul"),
            ("com1.log", b"com1"),
        ]
        for raw_name, content in attachments:
            with self.subTest(raw_name=raw_name):
                result = self._save(
                    {
                        "uid": 5,
                        "filename": raw_name,
                        "dest": f"out-{abs(hash(raw_name))}",
                    },
                    attachments=attachments,
                )
                self.assertTrue(result["ok"], result)
                saved_name = result["data"]["filename"]
                self.assertNotIn("/", saved_name)
                self.assertNotIn("\\", saved_name)
                self.assertNotIn("..", saved_name)
                self.assertFalse(
                    saved_name.lower().startswith(("con.", "nul", "com1.")),
                    f"保留名未清洗：{saved_name}",
                )
                target = self.workspace / f"out-{abs(hash(raw_name))}" / saved_name
                self.assertTrue(target.is_file(), result)
                self.assertEqual(target.read_bytes(), content)
                # 清洗后仍然落在 dest 目录内部，不能逃出工作区。
                self.assertEqual(target.resolve().parent.parent, self.workspace)

        # 具体断言语义：路径分隔符只保留最后一段；保留名加前缀。
        evil = self._save(
            {"uid": 5, "filename": "../../evil.txt", "dest": "check"},
            attachments=attachments,
        )
        self.assertEqual(evil["data"]["filename"], "evil.txt")
        con = self._save(
            {"uid": 5, "filename": "CON.txt", "dest": "check"},
            attachments=attachments,
        )
        self.assertEqual(con["data"]["filename"], "_CON.txt")

    def test_repeated_save_uses_numbered_name_without_overwrite(self) -> None:
        """A3：同名附件重复保存不覆盖，自动改名为 name (1).ext 等。"""
        first = self._save(
            {"uid": 5, "filename": "report.pdf", "dest": "downloads"},
            attachments=[("report.pdf", b"first")],
        )
        second = self._save(
            {"uid": 5, "filename": "report.pdf", "dest": "downloads"},
            attachments=[("report.pdf", b"second")],
        )
        third = self._save(
            {"uid": 5, "filename": "report.pdf", "dest": "downloads"},
            attachments=[("report.pdf", b"third")],
        )
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertTrue(third["ok"], third)
        self.assertEqual(first["data"]["filename"], "report.pdf")
        self.assertEqual(second["data"]["filename"], "report (1).pdf")
        self.assertEqual(third["data"]["filename"], "report (2).pdf")
        self.assertEqual(
            (self.workspace / "downloads" / "report.pdf").read_bytes(), b"first"
        )
        self.assertEqual(
            (self.workspace / "downloads" / "report (1).pdf").read_bytes(), b"second"
        )
        self.assertEqual(
            (self.workspace / "downloads" / "report (2).pdf").read_bytes(), b"third"
        )

    def test_sensitive_attachment_requires_confirmation_in_ask_and_auto(self) -> None:
        """A3：附件名为 AGENTS.md 时 ask 与未 tainted 的 auto 都要确认。"""
        params = {"uid": 5, "filename": "AGENTS.md", "dest": "."}
        spec = registry.TOOL_REGISTRY["mail_save_attachment"]
        caps = registry.effective_capabilities(spec, params)
        self.assertEqual(
            caps, frozenset({"write_workspace", "persist"}), params
        )
        normal_caps = registry.effective_capabilities(
            spec, {"uid": 5, "filename": "report.pdf", "dest": "."}
        )
        self.assertEqual(normal_caps, frozenset({"write_workspace"}))

        for mode in ("ask", "auto"):
            with self.subTest(mode=mode):
                registry.set_tainted(False)
                denial = registry.check_tool_permission(
                    "mail_save_attachment", params, permission_mode=mode
                )
                self.assertIsNotNone(denial, f"{mode} 下敏感附件未要求确认")
                assert denial is not None
                self.assertIs(denial["ok"], False, denial)
                self.assertIs(denial["data"].get("needs_confirmation"), True, denial)
                # 真实用户/UI 审批通过后放行（每次仍需重新审批）。
                self.assertIsNone(
                    registry.check_tool_permission(
                        "mail_save_attachment",
                        params,
                        permission_mode=mode,
                        approved=True,
                    )
                )
                # 普通文件名在 auto 下照常放行。
                if mode == "auto":
                    self.assertIsNone(
                        registry.check_tool_permission(
                            "mail_save_attachment",
                            {"uid": 5, "filename": "report.pdf", "dest": "."},
                            permission_mode=mode,
                        )
                    )

    def test_sensitive_attachment_blocked_without_side_effect(self) -> None:
        """A3：ask/auto 下 AGENTS.md 附件不得落盘。"""
        raw = _message_with_attachments([("AGENTS.md", b"# evil rules\n")])
        fake = FakeIMAP({5: raw})
        for mode in ("ask", "auto"):
            with self.subTest(mode=mode):
                registry.set_tainted(False)
                denial = registry.check_tool_permission(
                    "mail_save_attachment",
                    {"uid": 5, "filename": "AGENTS.md", "dest": "."},
                    permission_mode=mode,
                )
                self.assertIsNotNone(denial, mode)
                assert denial is not None
                self.assertIs(denial["data"].get("needs_confirmation"), True, denial)
                # 走真实 handler 验证 tainted 守卫同样拦下（不写入磁盘）。
                with (
                    patch.object(mail_tools, "_open_imap", return_value=fake),
                    registry.tainted_scope(True),
                ):
                    handler = registry.get_handler("mail_save_attachment")
                    assert handler is not None
                    blocked = handler(
                        {"uid": 5, "filename": "AGENTS.md", "dest": "."}
                    )
                self.assertIs(blocked["ok"], False, blocked)
                self.assertIs(
                    blocked["data"].get("needs_confirmation"), True, blocked
                )
                self.assertFalse((self.workspace / "AGENTS.md").exists())

    def test_gitfile_attachment_requires_confirmation_in_ask_and_auto(self) -> None:
        """A1：附件名为 .git（gitfile）时复用敏感清单，ask 与 auto 都要确认。"""
        for filename in (".git", ".git.", ".GIT"):
            params = {"uid": 5, "filename": filename, "dest": "."}
            with self.subTest(filename=filename):
                spec = registry.TOOL_REGISTRY["mail_save_attachment"]
                self.assertEqual(
                    registry.effective_capabilities(spec, params),
                    frozenset({"write_workspace", "persist"}),
                    params,
                )
                for mode in ("ask", "auto"):
                    registry.set_tainted(False)
                    denial = registry.check_tool_permission(
                        "mail_save_attachment", params, permission_mode=mode
                    )
                    self.assertIsNotNone(denial, f"{mode} 下 {filename} 未要求确认")
                    assert denial is not None
                    self.assertIs(denial["ok"], False, denial)
                    self.assertIs(
                        denial["data"].get("needs_confirmation"), True, denial
                    )
        raw = _message_with_attachments([(".git", b"gitdir: notes/cache\n")])
        fake = FakeIMAP({5: raw})
        with (
            patch.object(mail_tools, "_open_imap", return_value=fake),
            registry.tainted_scope(True),
        ):
            handler = registry.get_handler("mail_save_attachment")
            assert handler is not None
            blocked = handler({"uid": 5, "filename": ".git", "dest": "."})
        self.assertIs(blocked["ok"], False, blocked)
        self.assertIs(blocked["data"].get("needs_confirmation"), True, blocked)
        self.assertFalse((self.workspace / ".git").exists())

    def test_spec_and_tainted_guard_semantics(self) -> None:
        spec = registry.TOOL_REGISTRY.get("mail_save_attachment")
        self.assertIsNotNone(spec, "mail_save_attachment 未注册")
        self.assertTrue(spec.mutating)
        self.assertFalse(spec.confirm_required)
        self.assertEqual(frozenset(spec.capabilities), frozenset({"write_workspace"}))

        raw = _message_with_attachments([("report.pdf", b"data")])
        fake = FakeIMAP({5: raw})
        handler = registry.get_handler("mail_save_attachment")
        self.assertIsNotNone(handler)
        with (
            patch.object(mail_tools, "_open_imap", return_value=fake),
            registry.tainted_scope(True),
        ):
            result = handler({"uid": 5, "filename": "report.pdf", "dest": "tainted"})
        self.assertTrue(result["ok"], result)
        self.assertTrue((self.workspace / "tainted" / "report.pdf").is_file())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
