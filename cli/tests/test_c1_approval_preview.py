"""C1：审批卡片的规范化预览（各工具后端、persist 说明与 CLI 终端提示）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent import config
from tools import approval_previews

PERSIST_TEXT = "这个文件会改变 agent 以后的行为，或在 git、编辑器等操作时执行命令"


class ApprovalPreviewTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c1-preview-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "ws"
        self.root.mkdir()
        patches = [
            mock.patch.object(config, "workspace_root", return_value=self.root),
            mock.patch.object(config, "workspace_base", return_value=self.root),
            mock.patch.object(config, "workspace_unrestricted", return_value=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)


class BackendPreviewTests(ApprovalPreviewTestCase):
    def _build(self, name: str, params: dict) -> dict:
        preview = approval_previews.build_approval_preview(name, params)
        self.assertIsInstance(preview, dict, f"{name} 没有生成预览")
        assert isinstance(preview, dict)
        return preview

    def test_write_file_preview_path_action_size_and_first_40_lines(self) -> None:
        notes = self.root / "notes"
        notes.mkdir()
        (notes / "old.txt").write_text("旧内容", encoding="utf-8")
        content = "\n".join(f"line {i}" for i in range(1, 46)) + "\n"

        preview = self._build(
            "write_file", {"path": "notes/new.txt", "content": content}
        )
        self.assertEqual(preview["kind"], "write_file")
        self.assertEqual(preview["path"], "notes/new.txt")
        self.assertEqual(preview["action"], "create")
        self.assertIs(preview["exists"], False)
        self.assertEqual(preview["bytes"], len(content.encode("utf-8")))
        self.assertEqual(preview["lineCount"], 45)
        self.assertEqual(len(preview["lines"]), 40)
        self.assertEqual(preview["lines"][0], "line 1")
        self.assertEqual(preview["lines"][-1], "line 40")
        self.assertIs(preview["truncated"], True)

        overwrite = self._build(
            "write_file",
            {"path": "notes/old.txt", "content": "新内容", "overwrite": True},
        )
        self.assertEqual(overwrite["action"], "overwrite")
        self.assertIs(overwrite["exists"], True)
        self.assertEqual(overwrite["lines"], ["新内容"])
        self.assertIs(overwrite["truncated"], False)
        # 预览绝不写盘。
        self.assertEqual((notes / "old.txt").read_text(encoding="utf-8"), "旧内容")

    def test_edit_file_preview_keeps_line_diff(self) -> None:
        preview = self._build(
            "edit_file",
            {
                "path": "src/a.py",
                "old": "x = 1\ny = 2\n",
                "new": "x = 1\ny = 9\n",
            },
        )
        self.assertEqual(preview["kind"], "edit_file")
        self.assertEqual(preview["path"], "src/a.py")
        self.assertEqual(preview["additions"], 1)
        self.assertEqual(preview["deletions"], 1)
        self.assertEqual(
            preview["diffRows"],
            [
                {"kind": "context", "text": "x = 1"},
                {"kind": "remove", "text": "y = 2"},
                {"kind": "add", "text": "y = 9"},
            ],
        )

    def test_mail_send_preview_recipients_first_send_body_and_attachments(self) -> None:
        body = "甲" * 350
        with mock.patch(
            "tools.mail_contacts.known_recipients",
            return_value={"known@example.com"},
        ):
            preview = self._build(
                "mail_send",
                {
                    "to": "known@example.com, new@example.com",
                    "subject": "周报",
                    "body": body,
                    "attachments": ["reports/q1.pdf"],
                },
            )
        self.assertEqual(preview["kind"], "mail_send")
        self.assertEqual(
            preview["recipients"],
            [
                {"address": "known@example.com", "firstTime": False},
                {"address": "new@example.com", "firstTime": True},
            ],
        )
        self.assertEqual(preview["subject"], "周报")
        self.assertEqual(preview["bodyPreview"], "甲" * 300)
        self.assertIs(preview["bodyTruncated"], True)
        self.assertEqual(preview["attachments"], ["q1.pdf"])

    def test_run_shell_preview_full_command_cwd_and_redaction(self) -> None:
        command = "python script.py --token=supersecrettoken --verbose " + "x" * 120
        preview = self._build("run_shell", {"command": command})
        self.assertEqual(preview["kind"], "run_shell")
        self.assertIn("python script.py", preview["command"])
        self.assertIn("--verbose", preview["command"])
        self.assertNotIn("supersecrettoken", preview["command"])
        self.assertIn("***", preview["command"])
        self.assertEqual(Path(preview["cwd"]), self.root.resolve())

    def test_schedule_create_preview_describes_cron_and_falls_back(self) -> None:
        daily = self._build(
            "schedule_create",
            {"cron": "0 8 * * *", "prompt": "汇总今天的邮件", "name": "晨报"},
        )
        self.assertEqual(daily["kind"], "schedule_create")
        self.assertEqual(daily["cron"], "0 8 * * *")
        self.assertEqual(daily["cronDescription"], "每天 8:00")
        self.assertEqual(daily["prompt"], "汇总今天的邮件")
        self.assertEqual(daily["name"], "晨报")

        weekly = self._build(
            "schedule_create", {"cron": "0 9 * * 1", "prompt": "周总结"}
        )
        self.assertEqual(weekly["cronDescription"], "每周一 9:00")

        complex_cron = self._build(
            "schedule_create", {"cron": "0 9 * * 1-5", "prompt": "工作日提醒"}
        )
        self.assertEqual(complex_cron["cronDescription"], "0 9 * * 1-5")

    def test_mail_save_attachment_preview_target_path_and_rename(self) -> None:
        downloads = self.root / "downloads"
        downloads.mkdir()
        (downloads / "report.pdf").write_text("old", encoding="utf-8")

        renamed = self._build(
            "mail_save_attachment",
            {"uid": 5, "filename": "report.pdf", "dest": "downloads"},
        )
        self.assertEqual(renamed["kind"], "mail_save_attachment")
        self.assertEqual(renamed["filename"], "report.pdf")
        self.assertEqual(renamed["savedName"], "report (1).pdf")
        self.assertEqual(renamed["path"], "downloads/report (1).pdf")
        self.assertIs(renamed["renamed"], True)

        plain = self._build(
            "mail_save_attachment",
            {"uid": 6, "filename": "photo.jpg", "dest": "fresh"},
        )
        self.assertEqual(plain["savedName"], "photo.jpg")
        self.assertEqual(plain["path"], "fresh/photo.jpg")
        self.assertIs(plain["renamed"], False)
        # 预览不得创建目录。
        self.assertFalse((self.root / "fresh").exists())

    def test_persist_preview_flags_agent_behavior_changes(self) -> None:
        persist = self._build(
            "write_file", {"path": "AGENTS.md", "content": "# 规则"}
        )
        self.assertIs(persist["persist"], True)

        normal = self._build(
            "write_file", {"path": "notes/a.md", "content": "普通内容"}
        )
        self.assertIs(normal["persist"], False)

        schedule = self._build(
            "schedule_create", {"cron": "0 8 * * *", "prompt": "早报"}
        )
        self.assertIs(schedule["persist"], True)

        attachment = self._build(
            "mail_save_attachment",
            {"uid": 1, "filename": "ci.yml", "dest": ".github/workflows"},
        )
        self.assertIs(attachment["persist"], True)

    def test_daemon_approval_preview_wires_new_builders(self) -> None:
        from daemon.runtime_helpers import _approval_preview

        preview = _approval_preview(
            "schedule_create", {"cron": "0 8 * * *", "prompt": "早报"}
        )
        self.assertIsInstance(preview, dict)
        assert isinstance(preview, dict)
        self.assertEqual(preview["kind"], "schedule_create")
        self.assertEqual(preview["cronDescription"], "每天 8:00")
        self.assertIs(preview["persist"], True)


class CliApprovalPromptTests(ApprovalPreviewTestCase):
    def test_cli_approval_prompt_prints_preview_points_and_persist_notice(self) -> None:
        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="y"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "write_file",
                {"path": "AGENTS.md", "content": "规则一\n规则二"},
                {"data": {"needs_confirmation": True}},
            )

        self.assertEqual(decision, "allow_once")
        rendered = "\n".join(outputs)
        self.assertIn("写入文件预览", rendered)
        self.assertIn("AGENTS.md", rendered)
        self.assertIn("新建", rendered)
        self.assertIn("字节", rendered)
        self.assertIn("规则一", rendered)
        self.assertIn("规则二", rendered)
        self.assertIn(PERSIST_TEXT, rendered)

    def test_cli_approval_prompt_prints_calendar_add_preview(self) -> None:
        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="n"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "calendar_add",
                {
                    "title": "项目评审",
                    "start": "2026-12-24T10:00",
                    "end": "2026-12-24T11:00",
                    "location": "会议室 A",
                    "note": "带材料",
                    "rrule": "FREQ=WEEKLY",
                },
                {"data": {"needs_confirmation": True}},
            )

        self.assertEqual(decision, "deny")
        rendered = "\n".join(outputs)
        self.assertIn("添加日程预览", rendered)
        self.assertIn("项目评审", rendered)
        self.assertIn("2026-12-24T10:00", rendered)
        self.assertIn("2026-12-24T11:00", rendered)
        self.assertIn("会议室 A", rendered)
        self.assertIn("带材料", rendered)
        self.assertIn("FREQ=WEEKLY", rendered)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
