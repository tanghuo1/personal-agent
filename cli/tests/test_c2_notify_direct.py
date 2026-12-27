"""第八轮 C2：通知直达——标题脱敏/去日程标题、action_ref 补齐与单条查询接口。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLI_ROOT = Path(__file__).resolve().parents[1]
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

from daemon import notifications as notifications_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon import parked_execute  # noqa: E402


class ParkedNotificationTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="c2-notify-")
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name)
        self.db_path = self.data / "daemon" / "events.db"
        env_patch = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data),
                "MAIL_ACCOUNTS": json.dumps(
                    [
                        {
                            "name": "tester",
                            "imap_host": "imap.example.com",
                            "smtp_host": "smtp.example.com",
                            "user": "me@example.com",
                            "pass": "secret",
                            "ssl": True,
                        }
                    ],
                    ensure_ascii=False,
                ),
                "NOTIFY_DESKTOP": "0",
                "PUSH_CHANNELS": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _park(self, tool: str, params: dict, **kwargs) -> dict:
        return parked_store.park_action(
            tool, params, db_path=self.db_path, **kwargs
        )

    def _only_notification(self) -> dict:
        notices = [
            item
            for item in notifications_store.list_notifications(limit=50)
            if item["source"] == "parked"
        ]
        self.assertEqual(len(notices), 1, notices)
        return notices[0]

    def test_mail_send_title_is_recipient_and_action_ref(self) -> None:
        row = self._park(
            "mail_send",
            {"to": "alice@example.com, bob@example.com", "subject": "周报", "body": "正文"},
        )
        notice = self._only_notification()
        self.assertEqual(notice["title"], "发邮件给 alice@example.com, bob@example.com")
        self.assertNotIn("有 1 件事等你批准", notice["title"])
        self.assertEqual(notice["action_label"], "查看")
        self.assertEqual(notice["action_ref"], row["id"])

    def test_mail_draft_trigger_title_recipient_redacted(self) -> None:
        from agent.logging_setup import redact_text

        secret = "superSecretToken9999"
        with mock.patch(
            "agent.secrets.known_secret_values", return_value=[secret]
        ):
            row = self._park(
                "mail_send",
                {
                    "to": f"client@example.com, {secret}@example.com",
                    "subject": "报价",
                    "body": "见附件",
                },
                trigger=parked_store.TRIGGER_DRAFT,
            )
            expected = redact_text("client@example.com, " + secret + "@example.com")
        notice = self._only_notification()
        self.assertNotEqual(expected, "client@example.com, " + secret + "@example.com")
        self.assertEqual(notice["title"], f"发邮件给 {expected}")
        self.assertNotIn(secret, notice["title"])
        self.assertNotIn(secret, notice["body"])
        self.assertEqual(notice["action_ref"], row["id"])

    def test_calendar_add_title_has_no_event_title_and_accept_invite_label(self) -> None:
        row = self._park(
            "calendar_add",
            {
                "title": "机密并购会议A7（内部代号）",
                "start": "2026-12-27T10:00",
                "end": "2026-12-27T11:00",
            },
        )
        notice = self._only_notification()
        self.assertEqual(notice["title"], "加日程")
        self.assertNotIn("机密并购会议A7", notice["title"])
        self.assertNotIn("机密并购会议A7", notice["body"])
        self.assertEqual(notice["action_ref"], row["id"])

        with mock.patch.object(
            parked_store, "_prepare_parked_params", return_value={}
        ):
            accept_row = parked_store.park_action(
                "calendar_accept_invite",
                {"uid": 1},
                db_path=self.db_path,
                preview={"kind": "calendar_accept_invite", "events": []},
            )
        notices = [
            item
            for item in notifications_store.list_notifications(limit=50)
            if item["source"] == "parked"
        ]
        newest = notices[0]
        self.assertEqual(newest["title"], "接受邀请")
        self.assertEqual(newest["action_ref"], accept_row["id"])

    def test_count_gt_1_body_shows_pending_count_and_keeps_latest_action_ref(self) -> None:
        first = self._park(
            "mail_send",
            {"to": "a@example.com", "subject": "s1", "body": "b1"},
            session_id="s-count",
        )
        second = self._park(
            "calendar_add",
            {"title": "评审", "start": "2026-12-27T14:00", "end": "2026-12-27T15:00"},
            session_id="s-count",
        )
        notices = notifications_store.list_notifications(limit=50)
        latest = notices[0]
        self.assertEqual(latest["action_ref"], second["id"])
        self.assertEqual(latest["title"], "加日程")
        self.assertIn("2", latest["body"])
        self.assertIn("待批准", latest["body"])
        # 处理掉最新一条后，第一条通知的 action_ref 仍指向已处理行（前端据此提示）。
        parked_store.reject_parked(second["id"], db_path=self.db_path)
        self.assertEqual(parked_store.get_parked(second["id"], db_path=self.db_path)["status"], "rejected")
        self.assertNotEqual(first["id"], second["id"])


class ParkedActionRefTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="c2-ref-")
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name)
        self.db_path = self.data / "daemon" / "events.db"
        env_patch = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data),
                "MAIL_ACCOUNTS": json.dumps(
                    [
                        {
                            "name": "tester",
                            "imap_host": "imap.example.com",
                            "smtp_host": "smtp.example.com",
                            "user": "me@example.com",
                            "pass": "secret",
                            "ssl": True,
                        }
                    ],
                    ensure_ascii=False,
                ),
                "NOTIFY_DESKTOP": "0",
                "PUSH_CHANNELS": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        parked_store.ensure_schema(self.db_path)
        notifications_store._ensure_schema(self.db_path)

    def _row(self, status: str = "approved") -> dict:
        return {
            "id": "park-row-1",
            "tool": "mail_send",
            "params": {"to": "a@example.com"},
            "status": status,
            "sessionId": None,
            "scheduleId": None,
        }

    def test_notify_result_carries_action_ref_and_handles_missing_id(self) -> None:
        with mock.patch(
            "daemon.notifications.add_notification"
        ) as add_mock:
            parked_execute._notify_result(
                self._row(), True, "已发送", db_path=self.db_path
            )
        self.assertTrue(add_mock.called)
        self.assertEqual(add_mock.call_args.kwargs.get("action_ref"), "park-row-1")

        # 空 id 不抛异常，action_ref 为 None。
        with mock.patch("daemon.notifications.add_notification") as add_mock2:
            parked_execute._notify_result(
                {"tool": "mail_send"}, False, "失败", db_path=self.db_path
            )
        self.assertTrue(add_mock2.called)
        self.assertIsNone(add_mock2.call_args.kwargs.get("action_ref"))

    def test_outdated_mail_previews_notification_keeps_action_ref(self) -> None:
        from daemon import parked_mail

        row = parked_store.park_action(
            "mail_send",
            {"to": "a@example.com", "subject": "旧预览", "body": "正文"},
            db_path=self.db_path,
            notify=False,
        )
        with parked_store._connection(self.db_path) as conn:
            conn.execute(
                "UPDATE parked_actions SET preview = ? WHERE id = ?",
                ('{"kind": "mail_send", "version": -1}', row["id"]),
            )
        with mock.patch(
            "agent.secrets.known_secret_values", return_value=["dummy"]
        ):
            outdated = parked_mail.fail_outdated_mail_previews(self.db_path)
        self.assertEqual(len(outdated), 1)
        with mock.patch("daemon.notifications.add_notification") as add_mock:
            parked_mail.notify_outdated_mail_previews(outdated, self.db_path)
        self.assertTrue(add_mock.called)
        self.assertEqual(add_mock.call_args.kwargs.get("action_ref"), row["id"])
        self.assertEqual(add_mock.call_args.kwargs.get("action_label"), "查看")

    def test_get_parked_endpoint_public_only_and_404(self) -> None:
        from starlette.testclient import TestClient
        from daemon.server import create_app

        app = create_app(
            {
                "data_dir": self.data,
                "web_dir": self.data / "no-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        headers = {"x-pa-token": app.state.daemon.token}
        db_path = app.state.store.db_path
        row = parked_store.park_action(
            "mail_send",
            {"to": "a@example.com", "subject": "标题", "body": "正文"},
            db_path=db_path,
            notify=False,
        )
        resp = client.get(f"/api/parked/{row['id']}", headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        item = resp.json().get("parked")
        self.assertIsInstance(item, dict)
        self.assertEqual(item["id"], row["id"])
        self.assertEqual(item["status"], "pending")
        self.assertNotIn("params", item)

        missing = client.get("/api/parked/does-not-exist", headers=headers)
        self.assertEqual(missing.status_code, 404)
        bad_token = client.get(f"/api/parked/{row['id']}", headers={"x-pa-token": "wrong"})
        self.assertIn(bad_token.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
