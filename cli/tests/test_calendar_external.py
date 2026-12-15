"""M7 外部日历：ICS URL 同步、合并只读视图、日历附件与接受邀请。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from agent import config as agent_config
from daemon.automation import AutomationRunner, KIND_CALENDAR_SYNC
from daemon.schedule import parse_cron
from tools import calendar_tools, mail_tools

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "app-specific-secret",
    "ssl": True,
}

ICS_A = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:dup@example.com
DTSTART:20261216T090000
DTEND:20261216T100000
SUMMARY:会议A
LOCATION:一楼
END:VEVENT
END:VCALENDAR
"""

ICS_B = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:dup@example.com
DTSTART:20261216T110000
DTEND:20261216T120000
SUMMARY:重复会议
END:VEVENT
BEGIN:VEVENT
UID:unique@example.com
DTSTART:20261217T140000
DTEND:20261217T150000
SUMMARY:会议B
END:VEVENT
END:VCALENDAR
"""

INVITE_ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:invite@example.com
DTSTART:20261218T100000
DTEND:20261218T110000
SUMMARY:邀请会议
LOCATION:线上
END:VEVENT
END:VCALENDAR
"""


class FakeIMAP:
    def __init__(self, messages: dict[int, bytes]):
        self.messages = messages

    def login(self, user, credential):
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command, *args):
        return ("OK", [b"ID completed"])

    def select(self, mailbox, readonly=False):
        return ("OK", [b"1"])

    def uid(self, command, *args):
        command = command.upper()
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages.get(uid, b"")
            meta = f"1 (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode("ascii")
            return ("OK", [(meta, raw), b")"])
        raise AssertionError(f"unexpected uid command: {command}")

    def logout(self):
        return ("BYE", [b"LOGOUT"])


class CalendarExternalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="calendar-external-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "MAIL_ACCOUNTS": json.dumps([ACCOUNT]),
                "CALENDAR_ICS_URLS": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_sync_two_urls_dedupes_uid_and_merges_into_calendar_list(self) -> None:
        urls = ("http://a.example/cal.ics", "http://b.example/cal.ics")
        with (
            patch.dict(
                os.environ,
                {"CALENDAR_ICS_URLS": ",".join(urls)},
                clear=False,
            ),
            patch(
                "tools.calendar_tools._fetch_ics_url",
                side_effect=lambda url: ICS_A if "a.example" in url else ICS_B,
            ) as fetch,
        ):
            result = calendar_tools.calendar_sync_external()
        self.assertTrue(result["ok"], result)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["data"]["count"], 2)
        self.assertEqual(result["data"]["skipped"], 1)

        external_path = self.data_dir / calendar_tools.EXTERNAL_EVENTS_FILENAME
        self.assertTrue(external_path.is_file())
        stored = json.loads(external_path.read_text(encoding="utf-8"))["events"]
        self.assertEqual(len(stored), 2)
        titles = [item["title"] for item in stored]
        self.assertEqual(titles, ["会议A", "会议B"])
        # 不写入用户 calendar.json
        self.assertFalse((self.data_dir / calendar_tools.CALENDAR_FILENAME).exists())

        listed = calendar_tools.calendar_list(
            {"from": "2026-12-16", "to": "2026-12-17"}
        )
        self.assertTrue(listed["ok"], listed)
        events = listed["data"]["events"]
        self.assertEqual(len(events), 2)
        self.assertTrue(all(item.get("source") == "external" for item in events))
        self.assertEqual([item["title"] for item in events], ["会议A", "会议B"])

    def test_automation_calendar_sync_task_runs_every_30_minutes(self) -> None:
        self.assertEqual(agent_config.get_calendar_sync_cron(), "*/30 * * * *")
        events: list[tuple[str, dict]] = []
        runner = AutomationRunner(
            cron_parser=parse_cron,
            now_fn=lambda: datetime(2026, 12, 15, 8, 30, 0).timestamp(),
            on_event=lambda kind, payload: events.append((kind, payload)),
            data_dir=self.data_dir,
            calendar_sync_cron="* * * * *",
        )
        fake_ok = {
            "ok": True,
            "data": {"urls": ["http://a"], "count": 1, "skipped": 0, "errors": []},
            "message": "ok",
        }
        with (
            patch.dict(
                os.environ,
                {"CALENDAR_ICS_URLS": "http://a.example/cal.ics"},
                clear=False,
            ),
            patch(
                "daemon.automation.calendar_sync_external",
                return_value=fake_ok,
            ) as sync,
        ):
            # 先初始化到点时间，再 tick。
            runner2 = AutomationRunner(
                cron_parser=parse_cron,
                now_fn=lambda: datetime(2026, 12, 15, 8, 29, 30).timestamp(),
                on_event=lambda kind, payload: events.append((kind, payload)),
                data_dir=self.data_dir,
                calendar_sync_cron="* * * * *",
                briefing_cron="0 0 30 2 *",
                watch_check_cron="0 0 30 2 *",
                gateway_check_cron="0 0 30 2 *",
            )
            runner2._now_fn = lambda: datetime(2026, 12, 15, 8, 30, 0).timestamp()
            asyncio.run(runner2.tick())
        sync.assert_called_once()
        self.assertTrue(any(kind == KIND_CALENDAR_SYNC for kind, _ in events))
        del runner

    def test_mail_read_marks_text_calendar_attachment_mime_type(self) -> None:
        message = EmailMessage()
        message["From"] = "organizer@example.com"
        message["To"] = "tester@qq.com"
        message["Subject"] = "会议邀请"
        message.set_content("请查收邀请")
        message.add_attachment(
            INVITE_ICS.encode("utf-8"),
            maintype="text",
            subtype="calendar",
            filename="invite.ics",
        )
        fake = FakeIMAP({12: message.as_bytes()})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = mail_tools.mail_read({"uid": 12})
        self.assertTrue(result["ok"], result)
        attachments = result["data"]["attachments"]
        self.assertTrue(attachments)
        self.assertEqual(attachments[0]["mimeType"], "text/calendar")
        self.assertEqual(attachments[0]["filename"], "invite.ics")

    def test_calendar_accept_invite_imports_ics_into_calendar_json(self) -> None:
        message = EmailMessage()
        message["From"] = "organizer@example.com"
        message["To"] = "tester@qq.com"
        message["Subject"] = "会议邀请"
        message.set_content("请查收邀请")
        message.add_attachment(
            INVITE_ICS.encode("utf-8"),
            maintype="text",
            subtype="calendar",
            filename="invite.ics",
        )
        fake = FakeIMAP({12: message.as_bytes()})
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            result = calendar_tools.calendar_accept_invite({"uid": 12})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["imported"], 1)

        stored = json.loads(
            (self.data_dir / calendar_tools.CALENDAR_FILENAME).read_text(
                encoding="utf-8"
            )
        )["events"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["title"], "邀请会议")
        self.assertEqual(stored[0]["start"], "2026-12-18T10:00:00")
        self.assertEqual(stored[0]["uid"], "invite@example.com")

        # 再次接受同一封邀请按 UID 去重。
        with patch.object(mail_tools, "_open_imap", return_value=fake):
            again = calendar_tools.calendar_accept_invite({"uid": 12})
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["data"]["imported"], 0)
        self.assertEqual(again["data"]["skipped"], 1)

    def test_registry_permission_for_accept_invite(self) -> None:
        from tools import registry

        spec = registry.TOOL_REGISTRY["calendar_accept_invite"]
        self.assertIs(spec.mutating, True)
        self.assertIs(spec.confirm_required, True)


if __name__ == "__main__":
    unittest.main()
