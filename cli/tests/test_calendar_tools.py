"""阶段 D′ D2 本地日历工具测试。

所有用例只读写临时 ``DATA_DIR``，不访问任何在线服务。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tools import calendar_tools


class CalendarCase(unittest.TestCase):
    """为每个用例准备独立的临时数据目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-calendar-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    @property
    def calendar_file(self) -> Path:
        return self.root / calendar_tools.CALENDAR_FILENAME

    def seed(self, events: list[dict]) -> None:
        self.calendar_file.write_text(
            json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8"
        )

    def stored_events(self) -> list[dict]:
        return json.loads(self.calendar_file.read_text(encoding="utf-8"))["events"]


def _event(
    event_id: str,
    title: str,
    start: str,
    *,
    end: str | None = None,
    all_day: bool = False,
    location: str = "",
    note: str = "",
    reminded: bool = False,
) -> dict:
    return {
        "id": event_id,
        "title": title,
        "start": start,
        "end": end or start,
        "all_day": all_day,
        "location": location,
        "note": note,
        "created_at": "2026-12-01T00:00:00",
        "reminded": reminded,
    }


# ---------------------------------------------------------------------------
# 1. calendar_add
# ---------------------------------------------------------------------------
class CalendarAddTests(CalendarCase):
    def test_date_only_start_becomes_all_day(self) -> None:
        """start 只有日期时自动 all_day，end 落在当天结束。"""
        result = calendar_tools.calendar_add({"title": "年会", "start": "2026-12-15"})

        self.assertTrue(result["ok"], result)
        event = result["data"]
        self.assertEqual(event["id"], "evt_001")
        self.assertEqual(event["title"], "年会")
        self.assertTrue(event["all_day"])
        self.assertEqual(event["start"], "2026-12-15T00:00:00")
        self.assertEqual(event["end"], "2026-12-15T23:59:59")
        self.assertFalse(event["reminded"])
        self.assertTrue(event["created_at"])

        stored = self.stored_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["title"], "年会")
        payload = json.loads(self.calendar_file.read_text(encoding="utf-8"))
        self.assertIn("events", payload)

    def test_missing_end_defaults_to_one_hour(self) -> None:
        """有时间的事件缺 end 时自动补 1 小时，附带 location / note。"""
        result = calendar_tools.calendar_add(
            {
                "title": "周会",
                "start": "2026-12-15T09:00",
                "location": "三楼会议室",
                "note": "带电脑",
            }
        )

        self.assertTrue(result["ok"], result)
        event = result["data"]
        self.assertFalse(event["all_day"])
        self.assertEqual(event["start"], "2026-12-15T09:00:00")
        self.assertEqual(event["end"], "2026-12-15T10:00:00")
        self.assertEqual(event["location"], "三楼会议室")
        self.assertEqual(event["note"], "带电脑")

    def test_explicit_date_only_end_covers_whole_day(self) -> None:
        result = calendar_tools.calendar_add(
            {"title": "出差", "start": "2026-12-15", "end": "2026-12-16"}
        )

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["end"], "2026-12-16T23:59:59")

    def test_end_before_start_fails(self) -> None:
        result = calendar_tools.calendar_add(
            {"title": "错误日程", "start": "2026-12-15T10:00", "end": "2026-12-15T09:00"}
        )

        self.assertFalse(result["ok"])
        self.assertIn("早于", result["message"])
        self.assertFalse(self.calendar_file.exists(), "校验失败不应写入日历文件")

    def test_invalid_input_fails(self) -> None:
        cases = [
            ({"start": "2026-12-15"}, "title"),
            ({"title": "x", "start": "2026/12/15"}, "无法解析"),
            ({"title": "x", "start": "2026-12-15", "all_day": "yes"}, "all_day"),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                result = calendar_tools.calendar_add(params)
                self.assertFalse(result["ok"])
                self.assertIn(expected, result["message"])

    def test_ids_increment(self) -> None:
        calendar_tools.calendar_add({"title": "一", "start": "2026-12-15T09:00"})
        second = calendar_tools.calendar_add({"title": "二", "start": "2026-12-16T09:00"})

        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["id"], "evt_002")


# ---------------------------------------------------------------------------
# 2. calendar_list
# ---------------------------------------------------------------------------
class CalendarListTests(CalendarCase):
    def _seed_week(self) -> None:
        today = datetime(2026, 12, 15, 12, 0, 0)
        self._today = today
        self.seed(
            [
                _event("evt_010", "昨天", "2026-12-14T09:00:00"),
                _event("evt_011", "今天", "2026-12-15T09:00:00", location="A"),
                _event("evt_012", "三天后", "2026-12-18T09:00:00"),
                _event("evt_013", "十天后", "2026-12-25T09:00:00"),
                _event("evt_bad", "坏数据", "not-a-date"),
            ]
        )

    def test_default_range_is_today_to_seven_days_sorted(self) -> None:
        """默认范围：今天 00:00 到 +7 天；按 start 升序；坏条目跳过。"""
        self._seed_week()
        with patch.object(calendar_tools, "_now", return_value=self._today):
            with self.assertLogs("tools.calendar_tools", level="WARNING") as logs:
                result = calendar_tools.calendar_list({})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(
            [item["id"] for item in data["events"]], ["evt_011", "evt_012"]
        )
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["from"], "2026-12-15T00:00:00")
        self.assertEqual(data["to"], "2026-12-22T00:00:00")
        self.assertTrue(any("evt_bad" in line for line in logs.output))

    def test_custom_range_includes_whole_end_day(self) -> None:
        self.seed(
            [
                _event("evt_001", "14 号", "2026-12-14T23:00:00"),
                _event("evt_002", "15 号", "2026-12-15T08:00:00"),
                _event("evt_003", "16 号", "2026-12-16T23:30:00"),
                _event("evt_004", "17 号", "2026-12-17T08:00:00"),
            ]
        )
        result = calendar_tools.calendar_list(
            {"from": "2026-12-15", "to": "2026-12-16"}
        )

        self.assertTrue(result["ok"], result)
        self.assertEqual(
            [item["id"] for item in result["data"]["events"]], ["evt_002", "evt_003"]
        )

    def test_limit_and_output_fields(self) -> None:
        self.seed(
            [
                _event("evt_001", "一", "2026-12-15T09:00:00", location="A"),
                _event("evt_002", "二", "2026-12-15T10:00:00"),
                _event("evt_003", "三", "2026-12-15T11:00:00"),
            ]
        )
        result = calendar_tools.calendar_list(
            {"from": "2026-12-15", "to": "2026-12-15", "limit": 2}
        )

        self.assertTrue(result["ok"], result)
        events = result["data"]["events"]
        self.assertEqual([item["id"] for item in events], ["evt_001", "evt_002"])
        self.assertEqual(
            set(events[0]),
            {"id", "title", "start", "end", "all_day", "location"},
        )

    def test_reversed_range_fails(self) -> None:
        result = calendar_tools.calendar_list(
            {"from": "2026-12-20", "to": "2026-12-15"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("不能早于", result["message"])

    def test_invalid_bound_fails(self) -> None:
        result = calendar_tools.calendar_list({"from": "12/15/2026"})
        self.assertFalse(result["ok"])
        self.assertIn("无法解析", result["message"])


# ---------------------------------------------------------------------------
# 3. calendar_today
# ---------------------------------------------------------------------------
class CalendarTodayTests(CalendarCase):
    def test_returns_only_todays_events_with_summary(self) -> None:
        self.seed(
            [
                _event("evt_001", "上午会", "2026-12-15T08:00:00", end="2026-12-15T09:00:00"),
                _event("evt_002", "晚上会", "2026-12-15T20:00:00", end="2026-12-15T21:00:00"),
                _event("evt_003", "明天", "2026-12-16T09:00:00"),
                _event("evt_004", "昨天", "2026-12-14T09:00:00"),
            ]
        )
        fixed_now = datetime(2026, 12, 15, 10, 0, 0)
        with patch.object(calendar_tools, "_now", return_value=fixed_now):
            result = calendar_tools.calendar_today({})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["date"], "2026-12-15")
        self.assertEqual([item["id"] for item in data["events"]], ["evt_001", "evt_002"])
        self.assertEqual(data["count"], 2)
        # 上午会 09:00 已结束，晚上会仍未开始。
        self.assertEqual(data["remaining"], 1)
        self.assertEqual(data["summary"], "现在是 10:00，今天还有 1 件")

    def test_empty_day(self) -> None:
        with patch.object(
            calendar_tools, "_now", return_value=datetime(2026, 12, 15, 0, 5, 0)
        ):
            result = calendar_tools.calendar_today({})

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["events"], [])
        self.assertEqual(result["data"]["summary"], "现在是 00:05，今天还有 0 件")


# ---------------------------------------------------------------------------
# 4. calendar_remove
# ---------------------------------------------------------------------------
class CalendarRemoveTests(CalendarCase):
    def test_remove_deletes_and_list_no_longer_contains(self) -> None:
        self.seed(
            [
                _event("evt_001", "要删", "2026-12-15T09:00:00"),
                _event("evt_002", "保留", "2026-12-15T10:00:00"),
            ]
        )
        result = calendar_tools.calendar_remove({"id": "evt_001"})

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["id"], "evt_001")
        self.assertEqual([item["id"] for item in self.stored_events()], ["evt_002"])

        listed = calendar_tools.calendar_list(
            {"from": "2026-12-15", "to": "2026-12-15"}
        )
        self.assertNotIn("evt_001", [item["id"] for item in listed["data"]["events"]])

    def test_remove_missing_id_fails(self) -> None:
        self.seed([_event("evt_001", "保留", "2026-12-15T09:00:00")])
        result = calendar_tools.calendar_remove({"id": "evt_999"})

        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])
        self.assertEqual(len(self.stored_events()), 1)

    def test_remove_requires_id(self) -> None:
        result = calendar_tools.calendar_remove({"id": "  "})
        self.assertFalse(result["ok"])
        self.assertIn("非空", result["message"])


# ---------------------------------------------------------------------------
# 5. calendar_remind_due
# ---------------------------------------------------------------------------
class CalendarRemindDueTests(CalendarCase):
    def _seed(self) -> None:
        self.seed(
            [
                _event("evt_001", "窗口内", "2026-12-15T09:10:00"),
                _event("evt_002", "已提醒", "2026-12-15T09:15:00", reminded=True),
                _event("evt_003", "窗口外", "2026-12-15T09:40:00"),
                _event("evt_004", "已开始", "2026-12-15T08:55:00"),
                _event("evt_005", "全天", "2026-12-15T00:00:00", all_day=True),
                _event("evt_006", "边界", "2026-12-15T09:30:00"),
            ]
        )

    def test_hits_window_skips_reminded_and_outside(self) -> None:
        self._seed()
        result = calendar_tools.calendar_remind_due(
            {"now": "2026-12-15T09:00:00", "window_minutes": 30}
        )

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["now"], "2026-12-15T09:00:00")
        self.assertEqual(data["window_minutes"], 30)
        self.assertEqual([item["id"] for item in data["events"]], ["evt_001", "evt_006"])
        self.assertEqual(data["count"], 2)
        # 只读：reminded 字段保持不变。
        self.assertFalse(self.stored_events()[0]["reminded"])

    def test_custom_window_and_invalid_params(self) -> None:
        self._seed()
        wide = calendar_tools.calendar_remind_due(
            {"now": "2026-12-15T09:00:00", "window_minutes": 60}
        )
        self.assertEqual(
            [item["id"] for item in wide["data"]["events"]],
            ["evt_001", "evt_006", "evt_003"],
        )

        for params, expected in (
            ({"now": "bad-time"}, "无法解析"),
            ({"now": "2026-12-15T09:00:00", "window_minutes": 0}, "正整数"),
        ):
            with self.subTest(params=params):
                result = calendar_tools.calendar_remind_due(params)
                self.assertFalse(result["ok"])
                self.assertIn(expected, result["message"])


# ---------------------------------------------------------------------------
# 注册表接线
# ---------------------------------------------------------------------------
class CalendarRegistryTests(unittest.TestCase):
    def test_permission_flags(self) -> None:
        from tools import registry

        for name in ("calendar_list", "calendar_today", "calendar_remind_due"):
            with self.subTest(tool=name):
                spec = registry.TOOL_REGISTRY[name]
                self.assertIs(spec.mutating, False)
                self.assertIs(spec.confirm_required, False)
        add = registry.TOOL_REGISTRY["calendar_add"]
        self.assertIs(add.mutating, True)
        self.assertIs(add.confirm_required, False)
        remove = registry.TOOL_REGISTRY["calendar_remove"]
        self.assertIs(remove.mutating, True)
        self.assertIs(remove.confirm_required, True)

    def test_visibility_and_plan_mode_filtering(self) -> None:
        from tools import registry

        names = {item["function"]["name"] for item in registry.get_tool_schemas()}
        expected = {
            "calendar_add",
            "calendar_list",
            "calendar_today",
            "calendar_remove",
            "calendar_remind_due",
        }
        self.assertTrue(expected <= names)
        for name in expected:
            self.assertTrue(callable(registry.get_handler(name)))

        plan = {
            item["function"]["name"] for item in registry.get_tool_schemas(mode="plan")
        }
        self.assertNotIn("calendar_add", plan)
        self.assertNotIn("calendar_remove", plan)
        self.assertIn("calendar_list", plan)
        self.assertIn("calendar_today", plan)
        self.assertIn("calendar_remind_due", plan)


if __name__ == "__main__":
    unittest.main()
