"""M6 日历 ICS 导入导出与 RRULE 展开测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent import config
from tools import calendar_tools


ICS_TWO_EVENTS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Test//Test//EN\r
BEGIN:VEVENT\r
UID:uid-shanghai-1\r
DTSTART;TZID=Asia/Shanghai:20261215T090000\r
DTEND;TZID=Asia/Shanghai:20261215T100000\r
SUMMARY:上海会议\r
LOCATION:三楼会议室\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:uid-utc-2\r
DTSTART:20261216T013000Z\r
DTEND:20261216T023000Z\r
SUMMARY:UTC 会议\r
END:VEVENT\r
END:VCALENDAR\r
"""

ICS_WEEKLY = """BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VEVENT\r
UID:uid-weekly-1\r
DTSTART:20260105T090000\r
DTEND:20260105T100000\r
SUMMARY:每周例会\r
LOCATION:A 座\r
RRULE:FREQ=WEEKLY;COUNT=3\r
END:VEVENT\r
END:VCALENDAR\r
"""


class CalendarIcsCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-calendar-ics-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        # R3：ICS 导入导出受工作区限制；把安全根切到临时目录。
        root_patch = patch.object(config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    @property
    def calendar_file(self) -> Path:
        return self.root / calendar_tools.CALENDAR_FILENAME

    def stored_events(self) -> list[dict]:
        return json.loads(self.calendar_file.read_text(encoding="utf-8"))["events"]


class CalendarImportTests(CalendarIcsCase):
    def test_import_two_events_and_dedupe_by_uid(self) -> None:
        ics_path = self.root / "input.ics"
        ics_path.write_text(ICS_TWO_EVENTS, encoding="utf-8")

        result = calendar_tools.calendar_import_ics(str(ics_path))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["imported"], 2)
        self.assertEqual(result["data"]["skipped"], 0)

        events = self.stored_events()
        self.assertEqual(len(events), 2)
        by_uid = {item["uid"]: item for item in events}
        self.assertIn("uid-shanghai-1", by_uid)
        self.assertIn("uid-utc-2", by_uid)
        self.assertEqual(by_uid["uid-shanghai-1"]["title"], "上海会议")
        self.assertEqual(by_uid["uid-shanghai-1"]["location"], "三楼会议室")

        # 再次导入同一文件：按 UID 去重，不重复添加。
        again = calendar_tools.calendar_import_ics(str(ics_path))
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["data"]["imported"], 0)
        self.assertEqual(again["data"]["skipped"], 2)
        self.assertEqual(len(self.stored_events()), 2)

    def test_tzid_and_utc_dtstart_are_converted_correctly(self) -> None:
        ics_path = self.root / "times.ics"
        ics_path.write_text(ICS_TWO_EVENTS, encoding="utf-8")
        result = calendar_tools.calendar_import_ics(str(ics_path))
        self.assertTrue(result["ok"], result)
        by_uid = {item["uid"]: item for item in self.stored_events()}

        shanghai = datetime(2026, 12, 15, 9, 0, tzinfo=timezone(timedelta(hours=8)))
        expected_shanghai = shanghai.astimezone().replace(tzinfo=None).isoformat(
            timespec="seconds"
        )
        self.assertEqual(by_uid["uid-shanghai-1"]["start"], expected_shanghai)
        self.assertEqual(by_uid["uid-shanghai-1"]["end"], shanghai.replace(hour=10).astimezone().replace(tzinfo=None).isoformat(timespec="seconds"))

        utc_start = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)
        expected_utc = utc_start.astimezone().replace(tzinfo=None).isoformat(
            timespec="seconds"
        )
        self.assertEqual(by_uid["uid-utc-2"]["start"], expected_utc)

    def test_import_rrule_field_is_stored(self) -> None:
        ics_path = self.root / "weekly.ics"
        ics_path.write_text(ICS_WEEKLY, encoding="utf-8")
        result = calendar_tools.calendar_import_ics(str(ics_path))
        self.assertTrue(result["ok"], result)
        event = self.stored_events()[0]
        self.assertEqual(event["rrule"], "FREQ=WEEKLY;COUNT=3")
        self.assertEqual(event["uid"], "uid-weekly-1")

    def test_missing_file_fails_readably(self) -> None:
        result = calendar_tools.calendar_import_ics(str(self.root / "missing.ics"))
        self.assertFalse(result["ok"])
        self.assertIn("读取 ICS 文件失败", result["message"])


class CalendarExportTests(CalendarIcsCase):
    def test_rrule_event_expands_to_three_occurrences(self) -> None:
        ics_path = self.root / "weekly.ics"
        ics_path.write_text(ICS_WEEKLY, encoding="utf-8")
        self.assertTrue(calendar_tools.calendar_import_ics(str(ics_path))["ok"])

        out_path = self.root / "out.ics"
        result = calendar_tools.calendar_export_ics(
            str(out_path), from_="2026-01-01", to="2026-02-01"
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["count"], 3)

        text = out_path.read_text(encoding="utf-8")
        self.assertEqual(text.count("BEGIN:VEVENT"), 3)
        self.assertIn("DTSTART:20260105T090000", text)
        self.assertIn("DTSTART:20260112T090000", text)
        self.assertIn("DTSTART:20260119T090000", text)
        self.assertIn("SUMMARY:每周例会", text)

    def test_export_filters_non_recurring_by_range_and_roundtrips(self) -> None:
        calendar_tools.calendar_add(
            {
                "title": "范围内",
                "start": "2026-03-02T09:00",
                "end": "2026-03-02T10:00",
                "location": "A,B; C",
            }
        )
        calendar_tools.calendar_add(
            {"title": "范围外", "start": "2026-04-02T09:00"}
        )
        out_path = self.root / "range.ics"
        result = calendar_tools.calendar_export_ics(
            {"path": str(out_path), "from": "2026-03-01", "to": "2026-03-31"}
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["count"], 1)
        text = out_path.read_text(encoding="utf-8")
        self.assertIn("BEGIN:VEVENT", text)
        self.assertIn("范围内", text)
        self.assertNotIn("范围外", text)
        self.assertIn("LOCATION:A\\,B\\; C", text)

        # 导出文件可被重新导入到空日历。
        self.calendar_file.unlink()
        imported = calendar_tools.calendar_import_ics(str(out_path))
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["data"]["imported"], 1)
        events = self.stored_events()
        self.assertEqual(events[0]["title"], "范围内")
        self.assertEqual(events[0]["location"], "A,B; C")

    def test_calendar_add_stores_rrule_field(self) -> None:
        result = calendar_tools.calendar_add(
            {
                "title": "每天提醒",
                "start": "2026-05-01T08:00",
                "rrule": "FREQ=DAILY;COUNT=2",
            }
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["rrule"], "FREQ=DAILY;COUNT=2")
        self.assertEqual(self.stored_events()[0]["rrule"], "FREQ=DAILY;COUNT=2")


if __name__ == "__main__":
    unittest.main()
