"""A4：新日程 RRULE 展开查冲突、90 天窗口、200 上限与零冲突不显示。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tools import _calendar_conflicts, approval_previews, calendar_tools

WEEKDAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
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


def _future_start() -> datetime:
    """一个明确在现在之后、无微秒的起点，避免测试受运行时刻影响。"""
    return (datetime.now() + timedelta(hours=1)).replace(
        minute=0, second=0, microsecond=0
    )


class A4ConflictCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a4-conflicts-")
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


class NewEventRruleConflictTests(A4ConflictCase):
    def test_weekly_twice_new_event_second_occurrence_overlaps(self) -> None:
        start = _future_start().replace(hour=9)
        end = start + timedelta(hours=1)
        second = start + timedelta(days=3)
        byday = (
            f"{WEEKDAY_CODES[start.weekday()]},{WEEKDAY_CODES[second.weekday()]}"
        )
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
            "title": "每周两次",
            "start": _fmt(start),
            "end": _fmt(end),
            "rrule": f"FREQ=WEEKLY;BYDAY={byday};COUNT=4",
        }
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_001")
        self.assertEqual(
            conflicts[0]["start"], _fmt(second + timedelta(minutes=30))
        )

        added = calendar_tools.calendar_add(params)
        self.assertTrue(added["ok"], added)
        self.assertEqual(added["data"]["conflicts"]["count"], 1)

    def test_weekly_invite_starting_year_ago_overlaps_next_occurrence(self) -> None:
        now = datetime.now().replace(microsecond=0)
        invite_start = (now - timedelta(days=365)).replace(
            hour=10, minute=0, second=0
        )
        step = timedelta(days=7)
        steps = int((now - invite_start).total_seconds() // step.total_seconds()) + 1
        next_occurrence = invite_start + step * steps
        self.assertGreater(next_occurrence, now)
        existing_start = next_occurrence + timedelta(minutes=30)
        existing_end = next_occurrence + timedelta(minutes=90)
        self.seed(
            [
                _event(
                    "evt_001",
                    "下周已有会议",
                    _fmt(existing_start),
                    _fmt(existing_end),
                )
            ]
        )
        invite_event = {
            "uid": "invite-weekly@example.com",
            "title": "每周邀请",
            "start": _fmt(invite_start),
            "end": _fmt(invite_start + timedelta(hours=1)),
            "all_day": False,
            "location": "",
            "note": "",
            "rrule": "FREQ=WEEKLY",
        }
        conflicts = calendar_tools.invite_conflicts([invite_event])
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["start"], _fmt(existing_start))
        self.assertEqual(conflicts[0]["end"], _fmt(existing_end))

    def test_accept_invite_preview_with_rrule_expands_occurrences(self) -> None:
        start = _future_start().replace(hour=9)
        end = start + timedelta(hours=1)
        second = start + timedelta(days=3)
        byday = (
            f"{WEEKDAY_CODES[start.weekday()]},{WEEKDAY_CODES[second.weekday()]}"
        )
        self.seed(
            [
                _event(
                    "evt_001",
                    "已有日程",
                    _fmt(second + timedelta(minutes=30)),
                    _fmt(second + timedelta(minutes=90)),
                    uid="existing@example.com",
                )
            ]
        )
        snapshot = {
            "events": [
                {
                    "uid": "invite-rrule@example.com",
                    "title": "重复邀请",
                    "start": _fmt(start),
                    "end": _fmt(end),
                    "all_day": False,
                    "location": "",
                    "rrule": f"FREQ=WEEKLY;BYDAY={byday};COUNT=4",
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
        parked = approval_previews.build_parked_preview(
            "calendar_accept_invite",
            {"uid": 1},
            context={"snapshot": snapshot},
        )
        assert isinstance(parked, dict)
        self.assertEqual(parked["conflicts"]["count"], 1, parked["conflicts"])
        self.assertEqual(
            parked["conflicts"]["events"][0]["start"],
            _fmt(second + timedelta(minutes=30)),
        )
        self.assertEqual(parked["conflicts"]["note"], HORIZON_NOTE)

        with mock.patch(
            "tools._calendar_external.read_invite_snapshot", return_value=snapshot
        ):
            live = approval_previews.build_approval_preview(
                "calendar_accept_invite", {"uid": 1}
            )
        assert isinstance(live, dict)
        self.assertEqual(live["conflicts"]["count"], 1, live["conflicts"])

    def test_overlap_beyond_90_day_horizon_not_counted(self) -> None:
        start = _future_start()
        end = start + timedelta(hours=1)
        params = {
            "title": "每日会议",
            "start": _fmt(start),
            "end": _fmt(end),
            "rrule": "FREQ=DAILY",
        }
        beyond = start + timedelta(days=95)
        self.seed(
            [
                _event(
                    "evt_001",
                    "90 天外",
                    _fmt(beyond + timedelta(minutes=30)),
                    _fmt(beyond + timedelta(minutes=90)),
                )
            ]
        )
        self.assertEqual(calendar_tools.calendar_add_conflicts(params), [])

        inside = start + timedelta(days=89)
        self.seed(
            [
                _event(
                    "evt_002",
                    "90 天内",
                    _fmt(inside + timedelta(minutes=30)),
                    _fmt(inside + timedelta(minutes=90)),
                )
            ]
        )
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_002")

    def test_recurring_expansion_caps_at_200_occurrences(self) -> None:
        start = _future_start()
        end = start + timedelta(seconds=1)
        params = {
            "title": "每秒一次",
            "start": _fmt(start),
            "end": _fmt(end),
            "rrule": "FREQ=SECONDLY",
        }
        # 第 201 个实例（start + 200 秒）不在展开范围内。
        beyond = start + timedelta(seconds=200)
        self.seed(
            [
                _event(
                    "evt_001",
                    "第 201 个",
                    _fmt(beyond),
                    _fmt(beyond + timedelta(seconds=1)),
                )
            ]
        )
        self.assertEqual(calendar_tools.calendar_add_conflicts(params), [])

        # 第 200 个实例（start + 199 秒）仍在范围内。
        last = start + timedelta(seconds=199)
        self.seed(
            [
                _event(
                    "evt_002",
                    "第 200 个",
                    _fmt(last),
                    _fmt(last + timedelta(seconds=1)),
                )
            ]
        )
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_002")

    def test_secondly_rrule_returns_within_one_second(self) -> None:
        start = _future_start()
        params = {
            "title": "每秒一次",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(seconds=1)),
            "rrule": "FREQ=SECONDLY",
        }
        began = time.perf_counter()
        conflicts = calendar_tools.calendar_add_conflicts(params)
        elapsed = time.perf_counter() - began
        self.assertEqual(conflicts, [])
        self.assertLess(elapsed, 1.0, f"展开耗时 {elapsed:.3f}s")

    def test_existing_events_loaded_once_for_recurring_new_event(self) -> None:
        start = _future_start()
        params = {
            "title": "每日会议",
            "start": _fmt(start),
            "end": _fmt(start + timedelta(hours=1)),
            "rrule": "FREQ=DAILY",
        }
        with (
            mock.patch.object(
                _calendar_conflicts,
                "_load_events",
                wraps=_calendar_conflicts._load_events,
            ) as load_local,
            mock.patch.object(
                _calendar_conflicts,
                "_load_external_events",
                wraps=_calendar_conflicts._load_external_events,
            ) as load_external,
        ):
            calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(load_local.call_count, 1)
        self.assertEqual(load_external.call_count, 1)

    def test_conflicts_dedup_by_existing_event_show_first_instance(self) -> None:
        start = _future_start().replace(hour=9)
        end = start + timedelta(hours=1)
        second = start + timedelta(days=7)
        third = start + timedelta(days=14)
        existing_start = second.replace(hour=8)
        self.seed(
            [
                _event(
                    "evt_001",
                    "每日值班",
                    _fmt(existing_start),
                    _fmt(existing_start + timedelta(hours=2)),
                    rrule="FREQ=DAILY;COUNT=8",
                )
            ]
        )
        params = {
            "title": "每周会议",
            "start": _fmt(start),
            "end": _fmt(end),
            "rrule": "FREQ=WEEKLY",
        }
        conflicts = calendar_tools.calendar_add_conflicts(params)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertEqual(conflicts[0]["id"], "evt_001")
        self.assertEqual(conflicts[0]["start"], _fmt(existing_start))
        self.assertEqual(
            conflicts[0]["end"], _fmt(existing_start + timedelta(hours=2))
        )
        # 第三次新实例同样重叠同一已有日程，去重后仍只算一条。
        third_conflicts = calendar_tools._overlapping_events(
            third, third + timedelta(hours=1)
        )
        self.assertEqual([item["id"] for item in third_conflicts], ["evt_001"])


class ConflictDisplayTests(A4ConflictCase):
    def test_preview_mentions_90_day_window_and_cli_prints_it(self) -> None:
        from cli.app_approval import _print_calendar_conflicts

        start = _future_start()
        end = start + timedelta(hours=1)
        self.seed(
            [
                _event(
                    "evt_001",
                    "已有会议",
                    _fmt(start + timedelta(minutes=30)),
                    _fmt(start + timedelta(minutes=90)),
                )
            ]
        )
        preview = approval_previews.build_approval_preview(
            "calendar_add",
            {
                "title": "评审",
                "start": _fmt(start),
                "end": _fmt(end),
                "rrule": "FREQ=WEEKLY",
            },
        )
        assert isinstance(preview, dict)
        self.assertEqual(preview["conflicts"]["count"], 1)
        self.assertEqual(preview["conflicts"]["note"], HORIZON_NOTE)

        outputs: list[str] = []
        with mock.patch(
            "builtins.print",
            side_effect=lambda *args, **kwargs: outputs.append(
                " ".join(str(arg) for arg in args)
            ),
        ):
            _print_calendar_conflicts(preview)
        rendered = "\n".join(outputs)
        self.assertIn("与 1 个日程时间重叠", rendered)
        self.assertIn(HORIZON_NOTE, rendered)

    def test_cli_hides_conflict_section_when_count_is_zero(self) -> None:
        from cli.app_approval import _print_calendar_conflicts

        outputs: list[str] = []
        with mock.patch(
            "builtins.print",
            side_effect=lambda *args, **kwargs: outputs.append(
                " ".join(str(arg) for arg in args)
            ),
        ):
            _print_calendar_conflicts(
                {"conflicts": {"count": 0, "events": [], "note": HORIZON_NOTE}}
            )
        rendered = "\n".join(outputs)
        self.assertNotIn("个日程时间重叠", rendered)
        self.assertNotIn(HORIZON_NOTE, rendered)


if __name__ == "__main__":
    unittest.main()
