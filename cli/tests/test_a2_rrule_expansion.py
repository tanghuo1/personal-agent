"""第八轮 A2：RRULE 的 UNTIL 对齐、高频重新锚定、BY* fail-closed 与冲突总预算。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from daemon import parked as parked_store
from tools import (
    _calendar_conflicts,
    approval_previews,
    calendar_tools,
)

# 任务书 A2 性能数字上限 0.5 s，按任务书要求断言上限写 3 倍（1.5 s），实测值另记。
PERF_ASSERT_LIMIT = 0.5 * 3
PARTIAL_NOTE = "重复规则过于频繁或无法展开，只检查了部分时间"
HORIZON_NOTE = "按未来 90 天计算"


def _fmt(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _event(
    event_id: str,
    title: str,
    start: str,
    end: str | None = None,
    *,
    all_day: bool = False,
    rrule: str = "",
    uid: str = "",
) -> dict:
    item = {
        "id": event_id,
        "title": title,
        "start": start,
        "all_day": all_day,
        "location": "",
        "note": "",
        "rrule": rrule,
        "created_at": "2026-12-01T00:00:00",
        "reminded": False,
    }
    if end is not None:
        item["end"] = end
    if uid:
        item["uid"] = uid
    return item


class A2RruleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a2-rrule-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root), "PERMISSION_MODE": "auto"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        from agent import config

        root_patch = mock.patch.object(config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def seed(self, events: list[dict]) -> None:
        (self.root / calendar_tools.CALENDAR_FILENAME).write_text(
            json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8"
        )

    def _weekly_future_start(self) -> datetime:
        start = (datetime.now() + timedelta(days=5)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        return start


class UntilAlignmentTests(A2RruleCase):
    def setUp(self) -> None:
        super().setUp()
        # 固定时钟在 2026-12-20，保证 UNTIL=20270301T000000Z 的长期可重复性
        clock_patch = mock.patch.object(
            _calendar_conflicts,
            "_now",
            return_value=datetime(2026, 12, 20, 12, 0, 0),
        )
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def test_01_new_weekly_until_z_naive_dtstart_second_occurrence(self) -> None:
        start = self._weekly_future_start()
        second = start + timedelta(days=7)
        self.seed(
            [
                _event(
                    "evt_001",
                    "已有会议",
                    _fmt(second + timedelta(minutes=30)),
                    _fmt(second + timedelta(minutes=90)),
                )
            ]
        )
        params = {
            "title": "每周一次",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
            "rrule": "FREQ=WEEKLY;UNTIL=20270301T000000Z",
        }
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_001")
        self.assertFalse(truncated)

        listed = calendar_tools.calendar_add_conflicts(params)
        self.assertIsInstance(listed, list)
        self.assertEqual(len(listed), 1)

    def test_02_invite_weekly_until_z_second_occurrence(self) -> None:
        start = self._weekly_future_start()
        second = start + timedelta(days=7)
        self.seed(
            [
                _event(
                    "evt_001",
                    "已有会议",
                    _fmt(second + timedelta(minutes=20)),
                    _fmt(second + timedelta(minutes=50)),
                )
            ]
        )
        invite_event = {
            "uid": "until-invite@example.com",
            "title": "带 UNTIL 邀请",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
            "all_day": False,
            "rrule": "FREQ=WEEKLY;UNTIL=20270301T000000Z",
        }
        conflicts = calendar_tools.invite_conflicts([invite_event])
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_001")

        many, _ = _calendar_conflicts.invite_conflicts_with_status(
            [invite_event, dict(invite_event, uid="other@example.com")]
        )
        self.assertEqual(len(many), 1)

    def test_03_existing_weekly_until_z_new_overlaps_third_occurrence(self) -> None:
        start = self._weekly_future_start()
        third = start + timedelta(days=14)
        self.seed(
            [
                _event(
                    "evt_001",
                    "已有每周例会",
                    _fmt(start),
                    _fmt(start + timedelta(hours=1)),
                    rrule="FREQ=WEEKLY;UNTIL=20270301T000000Z",
                )
            ]
        )
        params = {
            "title": "第三次重叠",
            "start": _fmt(third + timedelta(minutes=15)),
            "end": _fmt(third + timedelta(minutes=45)),
        }
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_001")

    def test_04a_aware_dtstart_without_z_until(self) -> None:
        from tools import _rrule_window

        tz = timezone(timedelta(hours=8))
        dtstart = datetime(2027, 1, 1, 9, 0, tzinfo=tz)
        end_dt = dtstart + timedelta(hours=1)
        # 不带 Z 的 UNTIL 按 DTSTART 时区（UTC+8）2027-01-03 00:00 = 01-02T16:00Z
        occurrences, truncated = _rrule_window.expand_rrule(
            "FREQ=DAILY;UNTIL=20270103T000000",
            dtstart,
            end_dt,
            datetime(2026, 12, 31),
            datetime(2027, 1, 10),
        )
        self.assertFalse(truncated, occurrences)
        self.assertEqual(
            [item[0] for item in occurrences],
            [
                datetime(2027, 1, 1, 9, 0, tzinfo=tz),
                datetime(2027, 1, 2, 9, 0, tzinfo=tz),
            ],
        )

    def test_04b_aware_dtstart_date_only_until_includes_whole_day(self) -> None:
        from tools import _rrule_window

        tz = timezone(timedelta(hours=8))
        dtstart = datetime(2027, 1, 1, 9, 0, tzinfo=tz)
        end_dt = dtstart + timedelta(hours=1)
        # 只有日期的 UNTIL 按该时区 2027-01-03 23:59:59 换算 UTC，当天包含在内
        occurrences, truncated = _rrule_window.expand_rrule(
            "FREQ=DAILY;UNTIL=20270103",
            dtstart,
            end_dt,
            datetime(2026, 12, 31),
            datetime(2027, 1, 10),
        )
        self.assertFalse(truncated, occurrences)
        self.assertEqual(
            [item[0] for item in occurrences],
            [
                datetime(2027, 1, 1, 9, 0, tzinfo=tz),
                datetime(2027, 1, 2, 9, 0, tzinfo=tz),
                datetime(2027, 1, 3, 9, 0, tzinfo=tz),
            ],
        )

    def test_04c_rrule_text_with_dtstart_tzid_line_uses_caller_start(self) -> None:
        start = self._weekly_future_start()
        second = start + timedelta(days=7)
        self.seed(
            [
                _event(
                    "evt_001",
                    "第二次重叠",
                    _fmt(second + timedelta(minutes=10)),
                    _fmt(second + timedelta(minutes=40)),
                )
            ]
        )
        rrule = (
            "DTSTART;TZID=Asia/Shanghai:20250101T090000\n"
            "RRULE:FREQ=WEEKLY;UNTIL=20270301T000000Z"
        )
        added = calendar_tools.calendar_add(
            {
                "title": "含 DTSTART 行的规则",
                "start": _fmt(start),
                "end": _fmt(start + timedelta(hours=1)),
                "rrule": rrule,
            }
        )
        self.assertTrue(added["ok"], added)
        conflicts = added["data"]["conflicts"]
        self.assertEqual(conflicts["count"], 1, conflicts)
        self.assertEqual(
            conflicts["events"][0]["start"],
            _fmt(second + timedelta(minutes=10)),
        )


class ExportWindowTests(A2RruleCase):
    def test_05_ics_export_daily_rule_exports_366_in_366_day_window(self) -> None:
        self.seed(
            [
                _event(
                    "evt_001",
                    "每日站会",
                    "2027-01-01T09:00:00",
                    "2027-01-01T09:30:00",
                    rrule="FREQ=DAILY",
                )
            ]
        )
        out = self.root / "export.ics"
        result = calendar_tools.calendar_export_ics(
            str(out), from_="2027-01-01"
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["count"], 366)
        self.assertEqual(result["data"]["text"].count("BEGIN:VEVENT"), 366)


class RrulePerformanceTests(A2RruleCase):
    def test_06_secondly_dtstart_one_year_ago_reanchored(self) -> None:
        start = (datetime.now() - timedelta(days=365)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        params = {
            "title": "每秒一次",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(seconds=1)),
            "rrule": "FREQ=SECONDLY",
        }
        t0 = time.monotonic()
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        elapsed = time.monotonic() - t0
        print(f"[A2 perf] 6 SECONDLY 1 年前: {elapsed * 1000:.2f} ms, truncated={truncated}")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT)
        self.assertTrue(truncated)
        self.assertIsInstance(conflicts, list)

    def test_07_feb30_new_and_existing_each_under_limit(self) -> None:
        start = self._weekly_future_start()
        self.seed(
            [
                _event(
                    "evt_001",
                    "不可能日程",
                    _fmt(start),
                    _fmt(start + timedelta(hours=1)),
                    rrule="FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
                )
            ]
        )
        params = {
            "title": "不可能新日程",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
            "rrule": "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
        }
        t0 = time.monotonic()
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        elapsed = time.monotonic() - t0
        print(f"[A2 perf] 7 2月30日（新+旧）: {elapsed * 1000:.2f} ms, truncated={truncated}")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT)
        self.assertTrue(truncated)
        self.assertEqual(conflicts, [])

    def test_08_thirty_daily_existing_match_occurrence_by_occurrence(self) -> None:
        now = datetime.now()
        anchor = (now - timedelta(days=3 * 365)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
        events = []
        for i in range(30):
            s = anchor + timedelta(hours=i % 8)
            events.append(
                _event(
                    f"evt_{i:03d}",
                    f"每日{i}",
                    _fmt(s),
                    _fmt(s + timedelta(minutes=30)),
                    rrule="FREQ=DAILY",
                )
            )
        self.seed(events)
        new_start = (now + timedelta(days=2)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        params = {
            "title": "新每日",
            "start": _fmt(new_start),
            "end": _fmt(new_start + timedelta(hours=1)),
            "rrule": "FREQ=DAILY",
        }
        sources = _calendar_conflicts._conflict_sources()
        t0 = time.monotonic()
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        elapsed = time.monotonic() - t0
        print(f"[A2 perf] 8 30 个三年前每日旧日程 + 新每日: {elapsed * 1000:.2f} ms")

        reference_keys: set[tuple[str, str]] = set()
        duration = timedelta(hours=1)
        for i in range(90):
            occ_start = new_start + timedelta(days=i)
            occ_end = occ_start + duration
            for item in _calendar_conflicts._overlapping_events(
                occ_start, occ_end, sources=sources
            ):
                reference_keys.add(
                    (str(item.get("source")), str(item.get("id")))
                )
        batch_keys = {
            (str(item.get("source")), str(item.get("id"))) for item in conflicts
        }
        self.assertEqual(batch_keys, reference_keys)
        self.assertGreater(len(batch_keys), 0)
        self.assertLess(elapsed, PERF_ASSERT_LIMIT)
        self.assertIsInstance(conflicts, list)

    def test_09_thirty_minutely_existing_three_years_ago(self) -> None:
        anchor = (datetime.now() - timedelta(days=3 * 365)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        events = []
        for i in range(30):
            s = anchor + timedelta(hours=i)
            events.append(
                _event(
                    f"evt_{i:03d}",
                    f"每分钟{i}",
                    _fmt(s),
                    _fmt(s + timedelta(seconds=30)),
                    rrule="FREQ=MINUTELY",
                )
            )
        self.seed(events)
        new_start = (datetime.now() + timedelta(days=2)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        params = {
            "title": "新每日",
            "start": _fmt(new_start),
            "end": _fmt(new_start + timedelta(hours=1)),
            "rrule": "FREQ=DAILY",
        }
        t0 = time.monotonic()
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        elapsed = time.monotonic() - t0
        print(f"[A2 perf] 9 30 个 MINUTELY 旧日程: {elapsed * 1000:.2f} ms, truncated={truncated}")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT)
        self.assertTrue(truncated)

    def test_10_other_impossible_or_unbounded_rules(self) -> None:
        start = self._weekly_future_start()
        for rrule_text in (
            "FREQ=WEEKLY;BYMONTH=2;BYMONTHDAY=30",
            "FREQ=DAILY;BYSETPOS=2",
            "FREQ=DAILY;BYMONTHDAY=31;BYMONTH=4,6,9,11",
        ):
            with self.subTest(rrule=rrule_text):
                params = {
                    "title": "难展开规则",
                    "start": _fmt(start),
                    "end": _fmt(start + timedelta(hours=1)),
                    "rrule": rrule_text,
                }
                t0 = time.monotonic()
                conflicts, truncated = (
                    _calendar_conflicts.calendar_add_conflicts_with_status(
                        params
                    )
                )
                elapsed = time.monotonic() - t0
                print(
                    f"[A2 perf] 10 {rrule_text}: {elapsed * 1000:.2f} ms, "
                    f"truncated={truncated}"
                )
                self.assertLess(elapsed, PERF_ASSERT_LIMIT)
                self.assertTrue(truncated)
                self.assertIsInstance(conflicts, list)


class BaselineExtraTests(A2RruleCase):
    def setUp(self) -> None:
        super().setUp()
        clock_patch = mock.patch.object(
            _calendar_conflicts,
            "_now",
            return_value=datetime(2026, 12, 20, 12, 0, 0),
        )
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def test_11_three_day_duration_existing_overlaps_on_day_three(self) -> None:
        start = self._weekly_future_start()
        end_existing = start + timedelta(days=3)
        self.seed(
            [
                _event(
                    "evt_multi",
                    "三天值班",
                    _fmt(start),
                    _fmt(end_existing),
                    rrule="FREQ=WEEKLY;COUNT=4",
                )
            ]
        )
        # 新日程落在已有三天日程的第 3 天（开始 2 天后 23 小时处，距实例起点超过 1 天）
        new_start = start + timedelta(days=2, hours=23)
        params = {
            "title": "第 3 天会议",
            "start": _fmt(new_start),
            "end": _fmt(new_start + timedelta(hours=1)),
        }
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_multi")
        self.assertEqual(conflicts[0]["start"], _fmt(start))

    def test_12_high_freq_with_by_or_count_first_only_and_truncated(self) -> None:
        start = (datetime.now() - timedelta(days=30)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        params = {
            "title": "带 COUNT 的高频",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(minutes=1)),
            "rrule": "FREQ=MINUTELY;COUNT=100000",
        }
        t0 = time.monotonic()
        conflicts, truncated = (
            _calendar_conflicts.calendar_add_conflicts_with_status(params)
        )
        self.assertLess(time.monotonic() - t0, PERF_ASSERT_LIMIT)
        self.assertTrue(truncated)

        params["rrule"] = "FREQ=HOURLY;BYMINUTE=0,30"
        _, truncated2 = _calendar_conflicts.calendar_add_conflicts_with_status(
            params
        )
        self.assertTrue(truncated2)

    def test_13_preview_and_tool_result_surface_truncated(self) -> None:
        start = self._weekly_future_start()
        self.seed(
            [
                _event(
                    "evt_001",
                    "普通已有",
                    _fmt(start),
                    _fmt(start + timedelta(hours=1)),
                )
            ]
        )
        params = {
            "title": "不可能规则",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
            "rrule": "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
        }
        preview = approval_previews.build_approval_preview(
            "calendar_add", params
        )
        assert isinstance(preview, dict)
        self.assertIn(PARTIAL_NOTE, preview["conflicts"]["note"])

        added = calendar_tools.calendar_add(params)
        self.assertTrue(added["ok"], added)
        self.assertEqual(added["data"]["conflicts"].get("truncated"), True)

    def test_14_list_parked_only_refreshes_pending_and_budget(self) -> None:
        start = self._weekly_future_start()
        self.seed([])
        db_path = self.root / "daemon" / "events.db"
        params = {
            "title": "停放日程",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
        }
        row1 = parked_store.park_action(
            "calendar_add",
            params,
            session_id="s1",
            db_path=db_path,
            notify=False,
        )
        row2 = parked_store.park_action(
            "calendar_add",
            dict(params, title="已决定日程", start=_fmt(start + timedelta(days=1))),
            session_id="s1",
            db_path=db_path,
            notify=False,
        )
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "UPDATE parked_actions SET status = 'approved' WHERE id = ?",
                (row2["id"],),
            )
            conn.commit()
        finally:
            conn.close()
        self.seed(
            [
                _event(
                    "evt_new",
                    "后来加的会议",
                    _fmt(start + timedelta(minutes=15)),
                    _fmt(start + timedelta(minutes=45)),
                )
            ]
        )
        # 先直接取原始行（不走 public 现算）拿到「已存预览」count=0
        stored_full1 = parked_store.get_parked(
            row1["id"], db_path=db_path, public=False
        )
        assert stored_full1 is not None
        stored_preview = stored_full1["preview"]
        self.assertEqual(stored_preview["conflicts"]["count"], 0)

        listed = {
            item["id"]: item for item in parked_store.list_parked(db_path=db_path)
        }
        self.assertEqual(
            listed[row1["id"]]["preview"]["conflicts"]["count"], 1
        )
        self.assertEqual(
            listed[row2["id"]]["preview"]["conflicts"]["count"], 0
        )

        # 模拟 1 s 列表预算已耗尽：pending 行沿用已存预览并标 truncated
        refreshed = approval_previews.refresh_parked_conflicts(
            "calendar_add",
            stored_preview,
            params=params,
            deadline=time.monotonic() - 1,
        )
        self.assertEqual(refreshed["conflicts"]["count"], 0)
        self.assertTrue(refreshed["conflicts"].get("truncated"))


if __name__ == "__main__":
    unittest.main()
