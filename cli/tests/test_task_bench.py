"""scripts/task_bench.py 的任务校验、连接参数与报告聚合回归。"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import task_bench  # noqa: E402


class TaskFileTests(unittest.TestCase):
    def test_example_file_is_valid(self) -> None:
        tasks = task_bench.load_tasks(SCRIPTS / "bench-tasks.example.json")
        self.assertGreaterEqual(len(tasks), 2)
        self.assertTrue(all(task["id"] and task["prompt"] for task in tasks))
        self.assertEqual(tasks[0]["category"], "computer")

    def test_duplicate_ids_are_rejected(self) -> None:
        payload = {
            "tasks": [
                {"id": "T01", "category": "a", "prompt": "one"},
                {"id": "T01", "category": "b", "prompt": "two"},
            ]
        }
        with self.assertRaises(task_bench.BenchError) as caught:
            task_bench.validate_tasks(payload)
        self.assertIn("id 重复", str(caught.exception))

    def test_missing_fields_are_rejected(self) -> None:
        payload = {"tasks": [{"id": "T01", "category": "a"}]}
        with self.assertRaises(task_bench.BenchError) as caught:
            task_bench.validate_tasks(payload)
        self.assertIn("prompt", str(caught.exception))

    def test_missing_task_file_falls_back_to_example(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bench-tasks-") as temp:
            root = Path(temp)
            example = root / "bench-tasks.example.json"
            example.write_text(
                json.dumps(
                    {"tasks": [{"id": "T1", "category": "c", "prompt": "p"}]}
                ),
                encoding="utf-8",
            )
            path, used_example = task_bench.resolve_tasks_path(
                str(root / "bench-tasks.json")
            )
            self.assertTrue(used_example)
            self.assertEqual(path, example)

    def test_dry_run_validates_without_daemon(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = task_bench.main(
                [
                    "--dry-run",
                    "--tasks",
                    str(SCRIPTS / "bench-tasks.example.json"),
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("OK", out.getvalue())
        self.assertIn("T01", out.getvalue())


class ReportAggregationTests(unittest.TestCase):
    def test_summary_counts_success_continue_and_timeout(self) -> None:
        results = [
            {"status": "ok", "duration_seconds": 10.0, "paused_budget": False},
            {"status": "timeout", "duration_seconds": 20.0, "paused_budget": False},
            {
                "status": "paused_budget",
                "duration_seconds": 30.0,
                "paused_budget": True,
            },
        ]
        summary = task_bench.summarize(results)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["ok"], 1)
        self.assertEqual(summary["failed"], 2)
        self.assertAlmostEqual(summary["success_rate"], 0.3333)
        self.assertAlmostEqual(summary["avg_duration_seconds"], 20.0)
        self.assertEqual(summary["needs_manual_continue"], 1)
        self.assertEqual(summary["timeouts"], 1)

    def test_console_line_uses_status_and_tool_count(self) -> None:
        line = task_bench.console_line(
            {"id": "T01", "status": "ok", "duration_seconds": 42.4, "tool_calls": 6}
        )
        self.assertEqual(line, "T01 ok 42s tools=6")

    def test_report_contains_details_and_summary(self) -> None:
        result = {
            "id": "T01",
            "category": "computer",
            "status": "ok",
            "duration_seconds": 1.0,
            "tool_calls": 2,
            "paused_budget": False,
        }
        report = task_bench.build_report(
            [result],
            tasks_file=Path("tasks.json"),
            port=1234,
            permission="auto",
            timeout=300.0,
            generated_at="2026-12-12T00:00:00",
        )
        self.assertEqual(report["daemon"]["url"], "ws://127.0.0.1:1234/ws")
        self.assertEqual(report["tasks"], [result])
        self.assertEqual(report["summary"]["ok"], 1)


class ConnectionAndArgsTests(unittest.TestCase):
    def test_connection_files_are_read_from_data_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bench-daemon-") as temp:
            daemon_dir = Path(temp) / "daemon"
            daemon_dir.mkdir()
            (daemon_dir / "port").write_text("4321\n", encoding="utf-8")
            (daemon_dir / "token").write_text("secret\n", encoding="utf-8")
            port, token = task_bench.resolve_connection(
                port=None, token=None, data_dir=temp
            )
            self.assertEqual((port, token), (4321, "secret"))

    def test_explicit_flags_override_files(self) -> None:
        port, token = task_bench.resolve_connection(
            port=9999, token="flag-token", data_dir=None
        )
        self.assertEqual((port, token), (9999, "flag-token"))

    def test_parser_defaults(self) -> None:
        args = task_bench.build_parser().parse_args([])
        self.assertEqual(args.timeout, 300.0)
        self.assertEqual(args.permission, "auto")
        self.assertFalse(args.dry_run)
        self.assertTrue(args.tasks.endswith("bench-tasks.json"))


if __name__ == "__main__":
    unittest.main()
