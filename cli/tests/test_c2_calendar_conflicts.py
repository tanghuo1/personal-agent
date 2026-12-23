"""C2：日程冲突提示（只读重叠查询、预览与返回给模型的结果）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from daemon import parked as parked_store
from tools import approval_previews, calendar_tools

SECRET_TITLE = "外部邀请 sk-" + "A" * 24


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


class CalendarConflictCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c2-conflicts-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root), "PERMISSION_MODE": "auto"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def seed(self, events: list[dict]) -> None:
        (self.root / calendar_tools.CALENDAR_FILENAME).write_text(
            json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8"
        )

    def seed_external(self, events: list[dict]) -> None:
        (self.root / calendar_tools.EXTERNAL_EVENTS_FILENAME).write_text(
            json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8"
        )


class OverlapQueryTests(CalendarConflictCase):
    def test_no_overlap_returns_empty(self) -> None:
        self.seed([_event("evt_001", "早会", "2026-12-15T09:00:00", "2026-12-15T10:00:00")])
        result = calendar_tools._overlapping_events(
            datetime(2026, 12, 15, 10, 0), datetime(2026, 12, 15, 11, 0)
        )
        self.assertEqual(result, [])

    def test_partial_overlap_is_reported(self) -> None:
        self.seed([_event("evt_001", "早会", "2026-12-15T09:00:00", "2026-12-15T10:30:00")])
        result = calendar_tools._overlapping_events(
            datetime(2026, 12, 15, 10, 0), datetime(2026, 12, 15, 11, 0)
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "早会")
        self.assertEqual(result[0]["start"], "2026-12-15T09:00:00")
        self.assertEqual(result[0]["end"], "2026-12-15T10:30:00")

    def test_existing_event_starts_earlier_but_still_covers_new(self) -> None:
        self.seed([_event("evt_001", "全天培训", "2026-12-15T09:00:00", "2026-12-15T12:00:00")])
        result = calendar_tools._overlapping_events(
            datetime(2026, 12, 15, 10, 0), datetime(2026, 12, 15, 11, 0)
        )
        self.assertEqual([item["id"] for item in result], ["evt_001"])

    def test_all_day_event_overlaps_timed_event(self) -> None:
        # 全天日程缺 end 时按当天结束；有时间的新日程落在当天内即重叠。
        self.seed(
            [
                _event(
                    "evt_001",
                    "全天会议",
                    "2026-12-15T00:00:00",
                    None,
                    all_day=True,
                )
            ]
        )
        timed = calendar_tools._overlapping_events(
            datetime(2026, 12, 15, 14, 0), datetime(2026, 12, 15, 15, 0)
        )
        self.assertEqual([item["id"] for item in timed], ["evt_001"])

        # 反向：新增全天日程覆盖已有有时间日程。
        self.seed([])
        self.seed(
            [
                _event(
                    "evt_001",
                    "客户电话",
                    "2026-12-16T09:00:00",
                    "2026-12-16T10:00:00",
                )
            ]
        )
        added = calendar_tools.calendar_add({"title": "团建", "start": "2026-12-16"})
        self.assertTrue(added["ok"], added)
        self.assertEqual(added["data"]["conflicts"]["count"], 1)

    def test_external_subscription_event_overlap(self) -> None:
        self.seed_external(
            [
                _event(
                    "ext_001",
                    "订阅会议",
                    "2026-12-15T09:30:00",
                    "2026-12-15T10:30:00",
                )
            ]
        )
        result = calendar_tools._overlapping_events(
            datetime(2026, 12, 15, 10, 0), datetime(2026, 12, 15, 11, 0)
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source"], "external")
        self.assertEqual(result[0]["title"], "订阅会议")

    def test_recurring_event_single_instance_overlap(self) -> None:
        self.seed(
            [
                _event(
                    "evt_001",
                    "每周例会",
                    "2026-01-05T09:00:00",
                    "2026-01-05T10:00:00",
                    rrule="FREQ=WEEKLY;COUNT=3",
                )
            ]
        )
        hit = calendar_tools._overlapping_events(
            datetime(2026, 1, 12, 9, 30), datetime(2026, 1, 12, 10, 30)
        )
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["start"], "2026-01-12T09:00:00")
        self.assertEqual(hit[0]["end"], "2026-01-12T10:00:00")

        miss = calendar_tools._overlapping_events(
            datetime(2026, 1, 13, 9, 0), datetime(2026, 1, 13, 10, 0)
        )
        self.assertEqual(miss, [])

    def test_multi_day_recurring_event_crosses_window(self) -> None:
        # 每次持续 3 天，查询只覆盖尾段；窗口需向前放宽「时长 + 1 天」。
        self.seed(
            [
                _event(
                    "evt_001",
                    "跨天值班",
                    "2026-12-01T09:00:00",
                    "2026-12-04T09:00:00",
                    rrule="FREQ=WEEKLY;COUNT=2",
                )
            ]
        )
        result = calendar_tools._overlapping_events(
            datetime(2026, 12, 4, 8, 0), datetime(2026, 12, 4, 9, 0)
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["start"], "2026-12-01T09:00:00")
        self.assertEqual(result[0]["end"], "2026-12-04T09:00:00")

    def test_new_event_does_not_overlap_itself(self) -> None:
        added = calendar_tools.calendar_add(
            {
                "title": "新日程",
                "start": "2026-12-15T09:00",
                "end": "2026-12-15T10:00",
            }
        )
        self.assertTrue(added["ok"], added)
        self.assertEqual(added["data"]["conflicts"]["count"], 0)
        self.assertEqual(
            calendar_tools._overlapping_events(
                datetime(2026, 12, 15, 9, 0),
                datetime(2026, 12, 15, 10, 0),
                exclude_ids=["evt_001"],
            ),
            [],
        )

    def test_recurring_only_expands_instances_within_query_range(self) -> None:
        self.seed(
            [
                _event(
                    "evt_001",
                    "每日站会",
                    "2026-01-01T09:00:00",
                    "2026-01-01T10:00:00",
                    rrule="FREQ=DAILY",
                )
            ]
        )
        one = calendar_tools._overlapping_events(
            datetime(2026, 1, 5, 9, 0), datetime(2026, 1, 5, 10, 0)
        )
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["start"], "2026-01-05T09:00:00")

        two = calendar_tools._overlapping_events(
            datetime(2026, 1, 5, 0, 0), datetime(2026, 1, 6, 23, 59)
        )
        self.assertEqual(
            [item["start"] for item in two],
            ["2026-01-05T09:00:00", "2026-01-06T09:00:00"],
        )


class CalendarAddResultTests(CalendarConflictCase):
    def test_result_conflicts_have_count_and_times_without_existing_titles(self) -> None:
        self.seed(
            [
                _event(
                    "evt_001",
                    SECRET_TITLE,
                    "2026-12-15T09:00:00",
                    "2026-12-15T10:00:00",
                )
            ]
        )
        result = calendar_tools.calendar_add(
            {
                "title": "新日程",
                "start": "2026-12-15T09:30",
                "end": "2026-12-15T10:30",
            }
        )
        self.assertTrue(result["ok"], result)
        conflicts = result["data"]["conflicts"]
        self.assertEqual(conflicts["count"], 1)
        self.assertEqual(
            conflicts["events"],
            [{"start": "2026-12-15T09:00:00", "end": "2026-12-15T10:00:00"}],
        )
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(SECRET_TITLE, dumped)
        self.assertNotIn("外部邀请", dumped)
        # 冲突只是提示，不阻止创建。
        self.assertEqual(len(calendar_tools.calendar_list({"from": "2026-12-15", "to": "2026-12-15"})["data"]["events"]), 2)


class ConflictPreviewTests(CalendarConflictCase):
    def test_calendar_add_preview_shows_redacted_titles_and_refreshes_at_display(self) -> None:
        self.seed(
            [
                _event(
                    "evt_001",
                    SECRET_TITLE,
                    "2026-12-15T09:00:00",
                    "2026-12-15T10:00:00",
                )
            ]
        )
        params = {
            "title": "项目评审",
            "start": "2026-12-15T09:30",
            "end": "2026-12-15T10:30",
        }
        preview = approval_previews.build_approval_preview("calendar_add", params)
        assert isinstance(preview, dict)
        self.assertEqual(preview["conflicts"]["count"], 1)
        title = preview["conflicts"]["events"][0]["title"]
        self.assertIn("外部邀请", title)
        self.assertIn("***", title)
        self.assertNotIn("sk-" + "A" * 24, title)
        self.assertEqual(preview["conflicts"]["events"][0]["start"], "2026-12-15T09:00:00")

        # 停放后日历变化：列表与公开读取在显示时现算，不写回数据库。
        self.seed([])
        db_path = self.root / "daemon" / "events.db"
        row = parked_store.park_action(
            "calendar_add",
            params,
            session_id="s1",
            db_path=db_path,
            notify=False,
        )
        self.assertEqual(row["preview"]["conflicts"]["count"], 0)
        self.seed(
            [
                _event(
                    "evt_009",
                    SECRET_TITLE,
                    "2026-12-15T09:00:00",
                    "2026-12-15T10:00:00",
                )
            ]
        )
        listed = parked_store.list_parked(db_path=db_path)
        self.assertEqual(listed[0]["preview"]["conflicts"]["count"], 1)
        self.assertNotIn("sk-" + "A" * 24, listed[0]["preview"]["conflicts"]["events"][0]["title"])
        fetched = parked_store.get_parked(row["id"], db_path=db_path, public=True)
        self.assertEqual(fetched["preview"]["conflicts"]["count"], 1)
        stored = parked_store.get_parked(row["id"], db_path=db_path)
        self.assertEqual(stored["preview"]["conflicts"]["count"], 0)

    def test_accept_invite_preview_conflicts_exclude_same_uid_and_redact(self) -> None:
        snapshot = {
            "events": [
                {
                    "uid": "invite-1@example.com",
                    "title": "邀请会议",
                    "start": "2026-12-18T10:00:00",
                    "end": "2026-12-18T11:00:00",
                    "all_day": False,
                    "location": "",
                    "rrule": "",
                    "note": "",
                }
            ],
            "organizer": "organizer@example.com",
            "source": {
                "account": "tester",
                "uid": 1,
                "folder": "INBOX",
                "from": "组织者 <organizer@example.com>",
                "subject": "会议邀请",
            },
        }
        self.seed(
            [
                _event(
                    "evt_001",
                    SECRET_TITLE,
                    "2026-12-18T10:00:00",
                    "2026-12-18T10:30:00",
                    uid="invite-1@example.com",
                ),
                _event(
                    "evt_002",
                    SECRET_TITLE + "2",
                    "2026-12-18T10:15:00",
                    "2026-12-18T10:45:00",
                    uid="other@example.com",
                ),
            ]
        )
        parked_preview = approval_previews.build_parked_preview(
            "calendar_accept_invite",
            {"uid": 1},
            context={"snapshot": snapshot},
        )
        assert isinstance(parked_preview, dict)
        self.assertEqual(parked_preview["conflicts"]["count"], 1)
        title = parked_preview["conflicts"]["events"][0]["title"]
        self.assertIn("***", title)
        self.assertNotIn("sk-" + "A" * 24, title)

        with mock.patch(
            "tools._calendar_external.read_invite_snapshot", return_value=snapshot
        ):
            live = approval_previews.build_approval_preview(
                "calendar_accept_invite", {"uid": 1}
            )
        assert isinstance(live, dict)
        self.assertEqual(live["conflicts"]["count"], 1)
        self.assertIn("***", live["conflicts"]["events"][0]["title"])
        self.assertNotIn("sk-" + "A" * 24, live["conflicts"]["events"][0]["title"])

    def test_accept_invite_parked_preview_refreshes_conflicts_at_display(self) -> None:
        snapshot = {
            "events": [
                {
                    "uid": "invite-9@example.com",
                    "title": "邀请会议",
                    "start": "2026-12-18T10:00:00",
                    "end": "2026-12-18T11:00:00",
                    "all_day": False,
                    "location": "",
                    "rrule": "",
                    "note": "",
                }
            ],
            "organizer": "",
            "source": {
                "account": "tester",
                "uid": 9,
                "folder": "INBOX",
                "from": "",
                "subject": "",
            },
        }
        db_path = self.root / "daemon" / "events.db"
        with mock.patch(
            "tools._calendar_external.read_invite_snapshot", return_value=snapshot
        ):
            row = parked_store.park_action(
                "calendar_accept_invite",
                {"uid": 9},
                session_id="s1",
                db_path=db_path,
                notify=False,
            )
        self.assertEqual(row["preview"]["conflicts"]["count"], 0)
        self.seed(
            [
                _event(
                    "evt_001",
                    SECRET_TITLE,
                    "2026-12-18T10:30:00",
                    "2026-12-18T11:30:00",
                )
            ]
        )
        listed = parked_store.list_parked(db_path=db_path)
        self.assertEqual(listed[0]["preview"]["conflicts"]["count"], 1)
        self.assertNotIn("sk-" + "A" * 24, listed[0]["preview"]["conflicts"]["events"][0]["title"])
        stored = parked_store.get_parked(row["id"], db_path=db_path)
        self.assertEqual(stored["preview"]["conflicts"]["count"], 0)


class CliConflictPrintTests(CalendarConflictCase):
    def test_cli_preview_prints_conflict_count_and_redacted_title(self) -> None:
        from types import SimpleNamespace

        from cli import app as cli_app

        self.seed(
            [
                _event(
                    "evt_001",
                    SECRET_TITLE,
                    "2026-12-15T09:00:00",
                    "2026-12-15T10:00:00",
                )
            ]
        )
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
                    "start": "2026-12-15T09:30",
                    "end": "2026-12-15T10:30",
                },
                {"data": {"needs_confirmation": True}},
            )
        self.assertEqual(decision, "deny")
        rendered = "\n".join(outputs)
        self.assertIn("与 1 个日程时间重叠", rendered)
        self.assertIn("***", rendered)
        self.assertIn("2026-12-15T09:00:00", rendered)
        self.assertNotIn("sk-" + "A" * 24, rendered)


if __name__ == "__main__":
    unittest.main()
