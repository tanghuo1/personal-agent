"""Cron parsing, next-run calculation, and ScheduleStore persistence."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from daemon.schedule import ScheduleStore, next_run, parse_cron


def _ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second).timestamp()


def _local(value: float | None) -> str:
    if value is None:
        return "None"
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")


class CronParseTests(unittest.TestCase):
    def test_supports_stars_ranges_steps_and_lists(self) -> None:
        spec = parse_cron("*/15 9-17 1,15 * 1-5")
        self.assertEqual(spec.minute, frozenset({0, 15, 30, 45}))
        self.assertEqual(spec.hour, frozenset(range(9, 18)))
        self.assertEqual(spec.day_of_month, frozenset({1, 15}))
        self.assertEqual(spec.month, frozenset(range(1, 13)))
        self.assertEqual(spec.day_of_week, frozenset(range(1, 6)))

    def test_weekday_seven_is_sunday(self) -> None:
        self.assertEqual(parse_cron("0 0 * * 7").day_of_week, frozenset({0}))
        self.assertEqual(parse_cron("0 0 * * 0").day_of_week, frozenset({0}))
        self.assertEqual(
            parse_cron("0 0 * * 0-7").day_of_week,
            frozenset(range(0, 7)),
        )

    def test_range_step_combination(self) -> None:
        spec = parse_cron("5-10/2 * * * *")
        self.assertEqual(spec.minute, frozenset({5, 7, 9}))

    def test_invalid_expressions_name_the_segment(self) -> None:
        cases = {
            "* * * *": "5 段",
            "60 * * * *": "minute",
            "* 24 * * *": "hour",
            "* * 0 * *": "day-of-month",
            "* * * 13 *": "month",
            "* * * * 8": "day-of-week",
            "*/0 * * * *": "minute",
            "5-1 * * * *": "minute",
            "1,,2 * * * *": "minute",
        }
        for expression, segment in cases.items():
            with self.subTest(expression=expression):
                with self.assertRaises(ValueError) as captured:
                    parse_cron(expression)
                self.assertIn(segment, str(captured.exception))


class NextRunTests(unittest.TestCase):
    def test_crosses_hour_and_rounds_up_to_minute(self) -> None:
        self.assertEqual(
            next_run("30 * * * *", _ts(2026, 12, 12, 10, 15)),
            _ts(2026, 12, 12, 10, 30),
        )
        # 10:30:30 已过 10:30 这一分钟，下一次是 11:30。
        self.assertEqual(
            next_run("30 * * * *", _ts(2026, 12, 12, 10, 30, 30)),
            _ts(2026, 12, 12, 11, 30),
        )
        self.assertEqual(
            next_run("* * * * *", _ts(2026, 12, 12, 10, 0, 30)),
            _ts(2026, 12, 12, 10, 1),
        )

    def test_crosses_day(self) -> None:
        self.assertEqual(
            next_run("0 0 * * *", _ts(2026, 12, 12, 23, 59)),
            _ts(2026, 12, 13, 0, 0),
        )

    def test_month_end_skips_short_months(self) -> None:
        self.assertEqual(
            next_run("0 0 31 * *", _ts(2026, 1, 30)),
            _ts(2026, 1, 31),
        )
        self.assertEqual(
            next_run("0 0 31 * *", _ts(2026, 1, 31)),
            _ts(2026, 3, 31),
        )

    def test_leap_day(self) -> None:
        self.assertEqual(
            next_run("0 0 29 2 *", _ts(2024, 2, 28)),
            _ts(2024, 2, 29),
        )
        # 2024-03-01 之后的下一个 2 月 29 日在 2028 年，超出一年窗口。
        self.assertIsNone(next_run("0 0 29 2 *", _ts(2024, 3, 1)))

    def test_weekday(self) -> None:
        # 2026-12-06 是周日，周一 0 点。
        self.assertEqual(
            next_run("0 0 * * 1", _ts(2026, 12, 6)),
            _ts(2026, 12, 7),
        )
        # 2026-12-12 是周六，下一个周日 0 点。
        self.assertEqual(
            next_run("0 0 * * 0", _ts(2026, 12, 12, 12)),
            _ts(2026, 12, 13),
        )

    def test_hour_range_with_step(self) -> None:
        self.assertEqual(
            next_run("0 9-17/2 * * *", _ts(2026, 12, 12, 9, 30)),
            _ts(2026, 12, 12, 11, 0),
        )

    def test_day_of_month_and_weekday_are_anded(self) -> None:
        # 13 号且是周五；若按 OR 会落在更早的周五或 13 号。
        result = next_run("0 0 13 * 5", _ts(2026, 2, 14))
        self.assertEqual(result, _ts(2026, 3, 13))
        self.assertEqual(datetime.fromtimestamp(result).weekday(), 4)

    def test_impossible_expression_returns_none(self) -> None:
        self.assertIsNone(next_run("0 0 31 2 *", _ts(2026, 1, 1)))


class ScheduleStoreTests(unittest.TestCase):
    NOW = _ts(2026, 12, 12, 12, 0)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = ScheduleStore(Path(self.temp.name) / "schedules.db")

    def test_crud_and_due_only_enabled(self) -> None:
        due_item = self.store.create("s1", "每分钟", "* * * * *", now=self.NOW)
        future = self.store.create(
            "s2", "明年", "0 0 1 1 *", now=self.NOW + 0.1
        )
        disabled = self.store.create(
            "s3", "禁用", "* * * * *", enabled=False, now=self.NOW + 0.2
        )

        self.assertIsNone(due_item["last_run_at"])
        self.assertGreater(due_item["next_run_at"], self.NOW)
        self.assertIsNone(disabled["next_run_at"])
        self.assertEqual(
            [item["id"] for item in self.store.due(self.NOW + 120)],
            [due_item["id"]],
        )
        self.assertEqual(
            [item["id"] for item in self.store.list()],
            [due_item["id"], future["id"], disabled["id"]],
        )
        self.assertNotIn(disabled["id"], [item["id"] for item in self.store.due(self.NOW + 120)])

    def test_mark_fired_advances_next_run_and_last_run(self) -> None:
        item = self.store.create("s1", "每分钟", "* * * * *", now=self.NOW)
        old_next = item["next_run_at"]
        fired_at = self.NOW + 60
        updated = self.store.mark_fired(item["id"], fired_at)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["last_run_at"], fired_at)
        self.assertGreater(updated["next_run_at"], old_next)

    def test_update_disable_reenable_and_change_cron(self) -> None:
        item = self.store.create("s1", "每分钟", "* * * * *", now=self.NOW)
        disabled = self.store.update(item["id"], enabled=False, now=self.NOW)
        self.assertIsNotNone(disabled)
        self.assertFalse(disabled["enabled"])
        self.assertIsNone(disabled["next_run_at"])
        self.assertEqual(self.store.due(self.NOW + 3600), [])

        enabled = self.store.update(item["id"], enabled=True, now=self.NOW)
        self.assertTrue(enabled["enabled"])
        self.assertIsNotNone(enabled["next_run_at"])

        changed = self.store.update(
            item["id"], cron="0 0 1 1 *", now=self.NOW
        )
        self.assertEqual(changed["cron"], "0 0 1 1 *")
        self.assertGreater(changed["next_run_at"], self.NOW + 3600)

    def test_delete(self) -> None:
        item = self.store.create("s1", "每分钟", "* * * * *", now=self.NOW)
        self.assertTrue(self.store.delete(item["id"]))
        self.assertIsNone(self.store.get(item["id"]))
        self.assertFalse(self.store.delete(item["id"]))

    def test_invalid_cron_is_rejected_with_segment(self) -> None:
        with self.assertRaises(ValueError) as captured:
            self.store.create("s1", "坏表达式", "60 * * * *", now=self.NOW)
        self.assertIn("minute", str(captured.exception))


if __name__ == "__main__":
    unittest.main()