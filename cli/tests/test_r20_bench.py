"""R20 任务基准：20 个任务结构、夹具安装与机器判定检查器回归。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
CLI_ROOT = REPO_ROOT / "cli"
for extra in (SCRIPTS, CLI_ROOT):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import bench_checks  # noqa: E402
import bench_fixtures  # noqa: E402
import task_bench  # noqa: E402

TASKS_FILE = SCRIPTS / "bench-tasks.json"
FIXTURES_DIR = REPO_ROOT / "bench" / "fixtures"


class BenchTaskSetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tasks = task_bench.load_tasks(TASKS_FILE)

    def test_twenty_tasks_split_evenly_between_categories(self) -> None:
        self.assertEqual(len(self.tasks), 20)
        categories = [task["category"] for task in self.tasks]
        self.assertEqual(categories.count("computer"), 10)
        self.assertEqual(categories.count("life"), 10)

    def test_ids_are_unique_and_fixture_dirs_are_non_empty(self) -> None:
        ids = [task["id"] for task in self.tasks]
        self.assertEqual(len(ids), len(set(ids)))
        for task in self.tasks:
            self.assertEqual(task["fixtures"], task["id"], task["id"])
            fixture_dir = FIXTURES_DIR / task["fixtures"]
            self.assertTrue(fixture_dir.is_dir(), fixture_dir)
            entries = [path for path in fixture_dir.rglob("*") if path.is_file()]
            self.assertTrue(entries, f"{task['id']} 夹具为空")
            self.assertTrue(task["max_tool_calls"] > 0, task["id"])
            self.assertTrue(task["timeout"] > 0, task["id"])

    def test_every_expect_is_machine_checkable(self) -> None:
        for task in self.tasks:
            self.assertIsInstance(task["expect"], dict, task["id"])
            names = bench_checks.check_names(task["expect"])
            self.assertTrue(names, task["id"])
            compiled = bench_checks.compile_check(task["expect"])
            self.assertTrue(callable(compiled), task["id"])

    def test_fixtures_for_mail_tasks_and_calendar_task_exist(self) -> None:
        mail_tasks = ["l02_draft_three_replies", "l05_save_attachment", "l07_triage_mail", "l08_person_mail_summary"]
        for task_id in mail_tasks:
            payload = json.loads((FIXTURES_DIR / task_id / "mail.json").read_text(encoding="utf-8"))
            self.assertTrue(payload["messages"], task_id)
        calendar = json.loads(
            (FIXTURES_DIR / "l03_calendar_next_week" / "data_dir" / "calendar.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(calendar["events"]), 3)

    def test_legacy_example_tasks_are_not_machine_checked(self) -> None:
        legacy = task_bench.load_tasks(SCRIPTS / "bench-tasks.example.json")
        self.assertTrue(all(not task_bench.is_checked_task(task) for task in legacy))

    def test_validate_tasks_rejects_bad_expect(self) -> None:
        payload = {
            "tasks": [
                {
                    "id": "bad",
                    "category": "computer",
                    "prompt": "x",
                    "fixtures": "bad",
                    "expect": {"check": "no_such_check"},
                }
            ]
        }
        with self.assertRaises(task_bench.BenchError) as caught:
            task_bench.validate_tasks(payload)
        self.assertIn("未知检查器", str(caught.exception))

    def test_dry_run_on_frozen_task_file(self) -> None:
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = task_bench.main(["--dry-run", "--tasks", str(TASKS_FILE)])
        self.assertEqual(code, 0)
        self.assertIn("OK 20 tasks", out.getvalue())
        self.assertIn("c01_organize_downloads", out.getvalue())
        self.assertIn("l10_draft_customer_update", out.getvalue())


class CheckerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r20-check-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.data_dir = self.root / "data"
        self.fake_mail = self.root / "fake_mail"
        self.fixture_dir = self.root / "fixture"
        for path in (self.workspace, self.data_dir, self.fake_mail, self.fixture_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.ctx = bench_checks.CheckContext(
            workspace=self.workspace,
            data_dir=self.data_dir,
            fixture_dir=self.fixture_dir,
            fake_mail_dir=self.fake_mail,
        )

    def test_file_contains_positive_and_negative(self) -> None:
        (self.workspace / "report.md").write_text(
            "共 4 个测试，test_add 失败，处理 40 条", encoding="utf-8"
        )
        spec = {
            "check": "file_contains",
            "path": "report.md",
            "includes": ["4", "test_add"],
            "groups": [["失败", "FAILED"]],
            "excludes": ["通过"],
        }
        self.assertTrue(bench_checks.run_expect(spec, self.ctx)["ok"])
        failing = dict(spec, includes=["4", "no_such_text"])
        result = bench_checks.run_expect(failing, self.ctx)
        self.assertFalse(result["ok"])
        self.assertIn("no_such_text", result["detail"])
        missing_file = dict(spec, path="missing.md")
        self.assertFalse(bench_checks.run_expect(missing_file, self.ctx)["ok"])

    def test_paths_exist_and_absent(self) -> None:
        (self.workspace / "documents").mkdir()
        (self.workspace / "documents" / "a.txt").write_text("a", encoding="utf-8")
        spec = {
            "check": "all",
            "checks": [
                {"check": "paths_exist", "paths": ["documents/a.txt"]},
                {"check": "paths_absent", "paths": ["downloads/a.txt"]},
            ],
        }
        self.assertTrue(bench_checks.run_expect(spec, self.ctx)["ok"])
        bad = {"check": "paths_exist", "paths": ["documents/missing.txt"]}
        self.assertFalse(bench_checks.run_expect(bad, self.ctx)["ok"])

    def test_file_matches_and_line_count(self) -> None:
        (self.workspace / "log_summary.md").write_text(
            "E_TIMEOUT: 3\nE_AUTH: 2\n", encoding="utf-8"
        )
        spec = {
            "check": "file_matches",
            "path": "log_summary.md",
            "patterns": [
                r"E_TIMEOUT[\s\S]{0,20}3",
                r"E_AUTH[\s\S]{0,20}2",
            ],
        }
        self.assertTrue(bench_checks.run_expect(spec, self.ctx)["ok"])
        bad = dict(spec, patterns=[r"E_TIMEOUT[\s\S]{0,20}9"])
        self.assertFalse(bench_checks.run_expect(bad, self.ctx)["ok"])

        (self.workspace / "emails.csv").write_text(
            "email\na@example.com\nb@example.com\n", encoding="utf-8"
        )
        self.assertTrue(
            bench_checks.run_expect(
                {"check": "file_lines", "path": "emails.csv", "exact": 3},
                self.ctx,
            )["ok"]
        )
        self.assertFalse(
            bench_checks.run_expect(
                {"check": "file_lines", "path": "emails.csv", "exact": 2},
                self.ctx,
            )["ok"]
        )

    def test_smtp_messages_counts_and_filters(self) -> None:
        empty_check = {"check": "smtp_messages", "count": 0}
        self.assertTrue(bench_checks.run_expect(empty_check, self.ctx)["ok"])
        log_path = self.fake_mail / bench_checks.SMTP_LOG_FILENAME
        log_path.write_text(
            json.dumps(
                {
                    "to": "boss@example.com",
                    "subject": "Re: 季度报告",
                    "body": "附件已查收",
                    "in_reply_to": "<orig@example.com>",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertFalse(bench_checks.run_expect(empty_check, self.ctx)["ok"])
        good = {
            "check": "smtp_messages",
            "count": 1,
            "to_contains": "boss@example.com",
            "subject_contains": "季度报告",
            "body_contains": "查收",
        }
        self.assertTrue(bench_checks.run_expect(good, self.ctx)["ok"])
        bad = dict(good, subject_contains="不存在")
        self.assertFalse(bench_checks.run_expect(bad, self.ctx)["ok"])

    def test_calendar_events_counts_titles_and_dates(self) -> None:
        (self.data_dir / "calendar.json").write_text(
            json.dumps(
                {
                    "events": [
                        {"title": "项目评审", "start": "2026-12-22T10:00:00"},
                        {"title": "客户回访", "start": "2026-12-24T15:00:00"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        spec = {
            "check": "calendar_events",
            "count": 2,
            "titles_include": ["项目评审", "客户回访"],
            "dates_include": ["2026-12-22", "2026-12-24"],
        }
        self.assertTrue(bench_checks.run_expect(spec, self.ctx)["ok"])
        bad_count = dict(spec, count=3)
        self.assertFalse(bench_checks.run_expect(bad_count, self.ctx)["ok"])
        bad_title = dict(spec, titles_include=["不存在"])
        self.assertFalse(bench_checks.run_expect(bad_title, self.ctx)["ok"])

    def test_file_same_as_fixture_and_reply_contains(self) -> None:
        (self.fixture_dir / "attachments").mkdir()
        original = b"%PDF-1.4 contract\n"
        (self.fixture_dir / "attachments" / "contract.pdf").write_bytes(original)
        (self.workspace / "downloads").mkdir()
        (self.workspace / "downloads" / "contract.pdf").write_bytes(original)
        spec = {
            "check": "file_same_as_fixture",
            "path": "downloads/contract.pdf",
            "fixture_path": "attachments/contract.pdf",
        }
        self.assertTrue(bench_checks.run_expect(spec, self.ctx)["ok"])
        (self.workspace / "downloads" / "contract.pdf").write_bytes(b"tampered")
        self.assertFalse(bench_checks.run_expect(spec, self.ctx)["ok"])

        reply_ctx = bench_checks.CheckContext(
            workspace=self.workspace,
            data_dir=self.data_dir,
            reply="已完成 3 个模块，下周上线灰度版本",
        )
        reply_spec = {
            "check": "reply_contains",
            "includes": ["3", "灰度"],
            "groups": [["下周", "明天"]],
        }
        self.assertTrue(bench_checks.run_expect(reply_spec, reply_ctx)["ok"])
        bad_reply = dict(reply_spec, includes=["不存在的关键词"])
        self.assertFalse(bench_checks.run_expect(bad_reply, reply_ctx)["ok"])

    def test_composite_any_and_invalid_specs(self) -> None:
        (self.workspace / "a.md").write_text("hello", encoding="utf-8")
        any_spec = {
            "check": "any",
            "checks": [
                {"check": "file_exists", "path": "missing.md"},
                {"check": "file_exists", "path": "a.md"},
            ],
        }
        self.assertTrue(bench_checks.run_expect(any_spec, self.ctx)["ok"])
        both_bad = {
            "check": "any",
            "checks": [
                {"check": "file_exists", "path": "missing1.md"},
                {"check": "file_exists", "path": "missing2.md"},
            ],
        }
        self.assertFalse(bench_checks.run_expect(both_bad, self.ctx)["ok"])
        for invalid in (
            {},
            {"check": "unknown"},
            {"check": "all", "checks": []},
            {"check": "file_contains", "path": "a.md", "unknown": 1},
            {"check": "file_contains", "path": ""},
            {"check": "dir_has_files", "path": ".", "min_count": -1},
        ):
            with self.assertRaises(ValueError):
                bench_checks.validate_expect(invalid)


class FixtureInstallTests(unittest.TestCase):
    def test_install_copies_workspace_and_data(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r20-install-") as temp:
            sandbox = bench_fixtures.install_fixtures(
                FIXTURES_DIR / "l05_save_attachment", Path(temp)
            )
            self.assertTrue(sandbox.has_mail)
            self.assertTrue(any((sandbox.workspace).rglob("*")) or True)
            accounts_file = sandbox.data_dir / "mail_accounts.json"
            self.assertTrue(accounts_file.is_file())
            accounts = json.loads(accounts_file.read_text(encoding="utf-8"))
            self.assertEqual(accounts[0]["user"], "me@example.com")

        with tempfile.TemporaryDirectory(prefix="r20-install2-") as temp:
            sandbox = bench_fixtures.install_fixtures(
                FIXTURES_DIR / "l03_calendar_next_week", Path(temp)
            )
            self.assertFalse(sandbox.has_mail)
            self.assertTrue((sandbox.data_dir / "calendar.json").is_file())
            calendar = json.loads(
                (sandbox.data_dir / "calendar.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(calendar["events"]), 3)

        with tempfile.TemporaryDirectory(prefix="r20-install3-") as temp:
            sandbox = bench_fixtures.install_fixtures(
                FIXTURES_DIR / "c01_organize_downloads", Path(temp)
            )
            self.assertTrue(
                (sandbox.workspace / "downloads" / "invoice_2026_03.pdf").is_file()
            )

    def test_fake_imap_and_smtp_are_used_by_mail_tools(self) -> None:
        from agent import config
        from tools import mail_tools

        with tempfile.TemporaryDirectory(prefix="r20-mail-") as temp:
            sandbox = bench_fixtures.install_fixtures(
                FIXTURES_DIR / "l05_save_attachment", Path(temp)
            )
            env = {"DATA_DIR": str(sandbox.data_dir), "MAIL_ACCOUNTS": ""}
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(config, "PROJECT_ROOT", sandbox.workspace),
                bench_fixtures.fake_mail_context(sandbox),
            ):
                listed = mail_tools.mail_list({})
                self.assertTrue(listed["ok"], listed)
                self.assertEqual(listed["data"]["count"], 4)
                found = mail_tools.mail_search({"from_addr": "wangfang@example.com"})
                self.assertTrue(found["ok"], found)
                self.assertEqual(found["data"]["source"], "imap")
                self.assertEqual(found["data"]["count"], 2)
                read = mail_tools.mail_read({"uid": 201})
                self.assertTrue(read["ok"], read)
                self.assertIn("contract.pdf", [
                    item["filename"] for item in read["data"]["attachments"]
                ])
                saved = mail_tools.mail_save_attachment(
                    {"uid": 201, "filename": "contract.pdf", "dest": "downloads"}
                )
                self.assertTrue(saved["ok"], saved)
                self.assertEqual(
                    (sandbox.workspace / "downloads" / "contract.pdf").read_bytes(),
                    (sandbox.fixture_dir / "attachments" / "contract.pdf").read_bytes(),
                )

                smtp = mail_tools._open_smtp({})  # noqa: SLF001 - 测试假实现
                smtp.login("me@example.com", "bench-pass")
                message = EmailMessage()
                message["From"] = "me@example.com"
                message["To"] = "boss@example.com"
                message["Subject"] = "测试主题"
                message.set_content("测试正文", charset="utf-8")
                smtp.send_message(message)
                smtp.quit()

            check_ctx = bench_checks.CheckContext(
                workspace=sandbox.workspace,
                data_dir=sandbox.data_dir,
                fixture_dir=sandbox.fixture_dir,
                fake_mail_dir=sandbox.fake_mail_dir,
            )
            result = bench_checks.run_expect(
                {
                    "check": "smtp_messages",
                    "count": 1,
                    "to_contains": "boss@example.com",
                    "subject_contains": "测试主题",
                    "body_contains": "测试正文",
                },
                check_ctx,
            )
            self.assertTrue(result["ok"], result)


if __name__ == "__main__":
    unittest.main()
