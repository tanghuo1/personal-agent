"""M16 测试：日志收集 bench 草稿（脱敏）与 task_bench 历史回归检测。"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import harvest_bench  # noqa: E402
import task_bench  # noqa: E402


class HarvestBenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="m16-harvest-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.temp_dir), True))

    def _build_log(self) -> tuple[Path, list[str]]:
        sk_key = "sk-" + "A" * 24
        ghp_key = "ghp_" + "b" * 32
        tvly_key = "tvly-" + "c" * 12
        bearer = "Bearer " + "tok" + "enABCDEF123"
        xpa = "x-pa-token: " + "secret" + "XPA98765"
        secrets = [sk_key, ghp_key, tvly_key, bearer, xpa]

        prompt_failure = f"查一下接口 {sk_key} 返回 {bearer} 为什么失败"
        prompt_budget = f"整理目录时带上配置 {xpa} 直到预算耗尽"
        prompt_abort = f"请停止那个长任务 {ghp_key} 和 {tvly_key}"

        lines = [
            "2026-12-15 10:00:00 | INFO | daemon.runtime | Daemon turn start: "
            f"session=s1 turn=t1 prompt={json.dumps(prompt_failure, ensure_ascii=False)}",
            "2026-12-15 10:00:01 | WARNING | daemon.runtime | "
            "Daemon turn failed in model layer: session=s1 turn=t1 code=model_timeout",
            "2026-12-15 10:01:00 | INFO | daemon.runtime | "
            f'Daemon turn start: session=s2 turn=t2 prompt={json.dumps(prompt_budget, ensure_ascii=False)}',
            "2026-12-15 10:01:05 | INFO | daemon.runtime | "
            "Daemon turn paused on task tool budget: session=s2 turn=t2 rounds=2 used=60/60 elapsed=5.0s",
            "2026-12-15 10:02:00 | INFO | daemon.runtime | "
            f'Daemon turn start: session=s3 turn=t3 prompt={json.dumps(prompt_abort, ensure_ascii=False)}',
            "2026-12-15 10:02:02 | INFO | daemon.runtime | "
            "Daemon turn aborted by user: session=s3 turn=t3",
            # 正常结束的会话不应被收集
            "2026-12-15 10:03:00 | INFO | daemon.runtime | "
            'Daemon turn start: session=s4 turn=t4 prompt="正常完成的任务"',
            "2026-12-15 10:03:01 | INFO | daemon.runtime | "
            "Daemon turn finished status=done session=s4 turn=t4",
            # 结构化 JSON 日志也同样识别
            json.dumps(
                {
                    "timestamp": "2026-12-15T10:04:00",
                    "session_id": "s5",
                    "turn_id": "t5",
                    "prompt": "分析 " + sk_key + " 相关报错",
                    "status": "failed",
                    "error_code": "internal",
                },
                ensure_ascii=False,
            ),
        ]
        log_path = self.temp_dir / "agent.log"
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return log_path, secrets

    def test_log_failures_export_redacted_drafts_only_to_candidates(self) -> None:
        log_path, secrets = self._build_log()
        out_dir = self.temp_dir / "candidates"
        data_dir = self.temp_dir / "empty-data"
        data_dir.mkdir()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = harvest_bench.main(
                [
                    "--log",
                    str(log_path),
                    "--out",
                    str(out_dir),
                    "--data-dir",
                    str(data_dir),
                ]
            )
        self.assertEqual(code, 0, stdout.getvalue())
        files = sorted(out_dir.glob("*.json"))
        self.assertEqual(len(files), 4, [path.name for path in files])
        drafts = [json.loads(path.read_text(encoding="utf-8")) for path in files]
        self.assertEqual(
            {draft["source"]["reason"] for draft in drafts},
            {"failure", "budget_exceeded", "user_interrupted"},
        )
        for draft in drafts:
            self.assertIs(draft["draft"], True)
            self.assertIs(draft["review_required"], True)
            self.assertTrue(draft["id"].startswith("H-"))
            self.assertTrue(draft["prompt"])
            self.assertEqual(draft["category"], "regression")

        combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
        for secret in secrets:
            self.assertNotIn(secret, combined)
        self.assertIn("***", combined)
        # 正常会话不在草稿里
        self.assertNotIn("正常完成的任务", combined)
        # 草稿目录里没有正式题库文件，正式题库未被自动追加
        self.assertFalse((out_dir / "bench-tasks.json").exists())

    def test_parse_log_handles_inline_prompt_and_ignores_plain_lines(self) -> None:
        text = (
            "2026-12-15 11:00:00 | WARNING | daemon.runtime | "
            'Daemon turn failed: session=x1 turn=y1 prompt="带空格 的任务"\n'
            "2026-12-15 11:00:01 | INFO | agent.config | 普通日志行\n"
        )
        events, prompts = harvest_bench.parse_log_text(text, "mock.log")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["session_id"], "x1")
        self.assertEqual(events[0]["turn_id"], "y1")
        self.assertEqual(events[0]["prompt"], "带空格 的任务")
        self.assertEqual(events[0]["reason"], "failure")
        self.assertTrue(prompts)

    def test_events_without_prompt_are_skipped_when_no_history_available(self) -> None:
        out_dir = self.temp_dir / "candidates-empty"
        result = harvest_bench.harvest(
            [
                (
                    "mock.log",
                    "2026-12-15 12:00:00 | WARNING | daemon.runtime | "
                    "Daemon turn failed: session=no-prompt turn=t9\n",
                )
            ],
            out_dir=out_dir,
            data_dir=None,
        )
        self.assertEqual(result["events"], 1)
        self.assertEqual(result["exported"], 0)
        self.assertEqual(result["skipped_no_prompt"], 1)
        self.assertFalse(out_dir.exists())


class TaskBenchHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="m16-bench-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.temp_dir), True))
        self.history = self.temp_dir / "history.csv"
        self.tasks = SCRIPTS / "bench-tasks.example.json"
        self.report_dir = self.temp_dir / "reports"

    def _run_with_statuses(self, statuses: dict[str, str]) -> tuple[int, str, str]:
        def fake_run(task: dict, **kwargs: object) -> dict:
            status = statuses[task["id"]]
            return {
                "id": task["id"],
                "category": task["category"],
                "prompt": task["prompt"],
                "expect": task.get("expect", ""),
                "session_id": "s",
                "status": status,
                "duration_seconds": 1.0,
                "tool_calls": 1,
                "tools": [],
                "assistant_chars": 1,
                "empty_reply": False,
                "paused_budget": False,
                "approvals_denied": 0,
                "error": None,
            }

        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(task_bench, "run_task", side_effect=fake_run),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = task_bench.main(
                [
                    "--tasks",
                    str(self.tasks),
                    "--port",
                    "4321",
                    "--token",
                    "test-token",
                    "--report-dir",
                    str(self.report_dir),
                    "--history",
                    str(self.history),
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def _read_rows(self) -> list[dict[str, str]]:
        with self.history.open("r", encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_results_append_to_history_csv(self) -> None:
        code, _, _ = self._run_with_statuses(
            {"T01": "ok", "T02": "ok", "T03": "ok"}
        )
        self.assertEqual(code, 0)
        rows = self._read_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ok"], "3")
        self.assertEqual(rows[0]["total"], "3")
        self.assertEqual(float(rows[0]["success_rate"]), 1.0)
        self.assertTrue(rows[0]["report_path"].endswith(".json"))

        code, _, _ = self._run_with_statuses(
            {"T01": "ok", "T02": "ok", "T03": "error"}
        )
        self.assertNotEqual(code, 0)
        rows = self._read_rows()
        self.assertEqual(len(rows), 2)
        self.assertLess(float(rows[1]["success_rate"]), 1.0)

    def test_success_rate_drop_over_ten_percent_returns_nonzero(self) -> None:
        # 先写入上次成功率 80%
        previous_report = {
            "generated_at": "2026-12-14T00:00:00",
            "tasks_file": str(self.tasks),
            "permission": "auto",
            "summary": {
                "ok": 4,
                "total": 5,
                "success_rate": 0.8,
                "failed": 1,
                "avg_duration_seconds": 1.0,
                "needs_manual_continue": 0,
                "timeouts": 0,
            },
        }
        task_bench.append_history_row(previous_report, self.history)

        # 本次 1/3 ≈ 33.3%，相对上次 80% 下降超过 10%
        code, _, err = self._run_with_statuses(
            {"T01": "ok", "T02": "error", "T03": "error"}
        )
        self.assertNotEqual(code, 0)
        self.assertIn("regression", err)
        rows = self._read_rows()
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(task_bench.detect_regression(
            rows[0]["success_rate"], rows[1]["success_rate"]
        ), True)

    def test_no_drop_returns_zero(self) -> None:
        code, _, err = self._run_with_statuses(
            {"T01": "ok", "T02": "ok", "T03": "ok"}
        )
        self.assertEqual(code, 0)
        self.assertNotIn("regression", err)

    def test_detect_regression_threshold_is_strictly_over_ten_percent(self) -> None:
        self.assertFalse(task_bench.detect_regression(None, 1.0))
        self.assertFalse(task_bench.detect_regression(1.0, 0.9))  # 恰好 10%，不超过
        self.assertTrue(task_bench.detect_regression(1.0, 0.89))
        self.assertTrue(task_bench.detect_regression(0.5, 0.44))  # 相对下降 12%
        self.assertFalse(task_bench.detect_regression(0.5, 0.46))  # 相对下降 8%
        self.assertTrue(task_bench.detect_regression("0.8000", "0.7000"))
        self.assertFalse(task_bench.detect_regression(0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
