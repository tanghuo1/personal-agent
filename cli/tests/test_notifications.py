"""H3 通知中心与外部推送测试。

全部用例只读写临时 ``DATA_DIR``；HTTP 推送用 ``unittest.mock`` 拦截，
邮件推送用假的 SMTP 类替换 ``smtplib``，不访问真实网络。
"""

from __future__ import annotations

import io
import json
import os
import smtplib
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from cli import notify as notify_module
from daemon import notifications, pushers
from tools import outbound_policy


def _mock_pusher_transport(
    seen: list[httpx.Request],
    *,
    status: int = 200,
    error: Exception | None = None,
):
    """把推送的 httpx 传输层替换为内存 MockTransport，并记录请求。"""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if error is not None:
            raise error
        return httpx.Response(status, json={})

    return patch.object(
        outbound_policy,
        "make_transport",
        return_value=httpx.MockTransport(handler),
    )


class _FakeSMTP:
    """记录 login / send_message 的假 SMTP_SSL。"""

    instances: list["_FakeSMTP"] = []

    def __init__(self, *args, **kwargs) -> None:
        self.init_args = args
        self.init_kwargs = kwargs
        self.login_calls: list[tuple[str, str]] = []
        self.sent: list[EmailMessage] = []
        self.quit_called = False
        _FakeSMTP.instances.append(self)

    def login(self, user: str, password: str):
        self.login_calls.append((user, password))
        return (235, b"ok")

    def send_message(self, message: EmailMessage):
        self.sent.append(message)
        return {}

    def quit(self):
        self.quit_called = True

    def close(self):
        pass


class NotificationCase(unittest.TestCase):
    """为每个用例准备独立临时 DATA_DIR，并清空推送/免打扰配置。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-notifications-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = {
            "DATA_DIR": self._tmp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "BARK_KEY": "",
            "NTFY_TOPIC": "",
            "FEISHU_WEBHOOK_URL": "",
            "MAIL_ACCOUNTS": "",
            "NOTIFY_DESKTOP": "0",
            "OUTBOUND_PROXY": "",
        }
        patcher = patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        _FakeSMTP.instances.clear()

    @property
    def db_path(self) -> Path:
        return self.root / "daemon" / "events.db"


# ---------------------------------------------------------------------------
# 1. 通知表 CRUD
# ---------------------------------------------------------------------------
class NotificationStoreTests(NotificationCase):
    def test_add_list_unread_and_mark_read(self) -> None:
        self.assertEqual(notifications.unread_count(), 0)

        first = notifications.add_notification("标题一", "正文一", "test", "s1")
        second = notifications.add_notification("标题二", "正文二", "watch")

        self.assertTrue(first["id"])
        self.assertFalse(first["read"])
        self.assertEqual(notifications.unread_count(), 2)

        listed = notifications.list_notifications()
        self.assertEqual(len(listed), 2)
        self.assertEqual({item["id"] for item in listed}, {first["id"], second["id"]})
        self.assertEqual(listed[0]["source"], "watch")  # 最新在前
        self.assertIsNone(listed[0]["session_id"])

        unread = notifications.list_notifications(unread_only=True)
        self.assertEqual(len(unread), 2)

        self.assertTrue(notifications.mark_read(first["id"]))
        self.assertEqual(notifications.unread_count(), 1)
        self.assertEqual(
            [item["id"] for item in notifications.list_notifications(unread_only=True)],
            [second["id"]],
        )
        self.assertFalse(notifications.mark_read("missing"))

        limited = notifications.list_notifications(limit=1)
        self.assertEqual(len(limited), 1)

    def test_table_lives_in_events_db(self) -> None:
        notifications.add_notification("t", "b", "src")
        self.assertTrue(self.db_path.exists())


# ---------------------------------------------------------------------------
# 2. notify() 同步写表
# ---------------------------------------------------------------------------
class NotifyWritesStoreTests(NotificationCase):
    def test_notify_writes_notification_row(self) -> None:
        with patch.object(notify_module, "notify_windows", return_value=True) as win, patch.object(
            notify_module, "notify_linux", return_value=True
        ) as lin, patch.object(notify_module, "notify_macos", return_value=True) as mac:
            with patch.dict(os.environ, {"NOTIFY_DESKTOP": "1"}):
                sent = notify_module.notify("任务完成", "后台任务已结束")
        self.assertTrue(sent)
        self.assertTrue(win.called or lin.called or mac.called)

        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "任务完成")
        self.assertEqual(rows[0]["body"], "后台任务已结束")
        self.assertEqual(rows[0]["source"], "toast")
        self.assertEqual(notifications.unread_count(), 1)

    def test_notify_disabled_still_records(self) -> None:
        with patch.object(
            notify_module, "notify_windows", side_effect=AssertionError("不应调用")
        ):
            self.assertFalse(notify_module.notify("关闭时也记录", "正文"))
        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "关闭时也记录")


# ---------------------------------------------------------------------------
# 3. 四个推送渠道
# ---------------------------------------------------------------------------
class PusherTests(NotificationCase):
    def test_bark_pusher(self) -> None:
        seen: list[httpx.Request] = []
        with patch.dict(os.environ, {"BARK_KEY": "my-key"}):
            with _mock_pusher_transport(seen):
                ok = pushers.BarkPusher().send("标题", "正文")
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "POST")
        self.assertIn("https://api.day.app/my-key/", str(request.url))
        self.assertIn("%E6%A0%87%E9%A2%98", str(request.url))  # 标题
        self.assertIn("%E6%AD%A3%E6%96%87", str(request.url))  # 正文
        self.assertEqual(request.content, b"")

    def test_bark_pusher_without_key_returns_false(self) -> None:
        seen: list[httpx.Request] = []
        with _mock_pusher_transport(seen):
            self.assertFalse(pushers.BarkPusher().send("t", "b"))
        self.assertEqual(seen, [])

    def test_ntfy_pusher(self) -> None:
        seen: list[httpx.Request] = []
        with patch.dict(os.environ, {"NTFY_TOPIC": "my-topic"}):
            with _mock_pusher_transport(seen):
                ok = pushers.NtfyPusher().send("标题", "正文内容")
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), "https://ntfy.sh/my-topic")
        self.assertEqual(request.content.decode("utf-8"), "正文内容")
        self.assertEqual(request.headers.get("title"), "标题")

    def test_feishu_webhook_pusher(self) -> None:
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
        seen: list[httpx.Request] = []
        with patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": url}):
            with _mock_pusher_transport(seen):
                ok = pushers.FeishuWebhookPusher().send("标题", "正文")
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), url)
        payload = json.loads(request.content.decode("utf-8"))
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(payload["content"]["text"], "标题\n正文")

    def test_email_pusher_uses_first_account_and_smtplib(self) -> None:
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "user": "me@qq.com",
            "pass": "hunter2xyz",
            "ssl": True,
        }
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": json.dumps([account])}):
            with patch.object(smtplib, "SMTP_SSL", _FakeSMTP):
                ok = pushers.EmailPusher().send("提醒", "该喝水了")
        self.assertTrue(ok)
        self.assertEqual(len(_FakeSMTP.instances), 1)
        conn = _FakeSMTP.instances[0]
        self.assertEqual(conn.login_calls, [("me@qq.com", "hunter2xyz")])
        self.assertEqual(len(conn.sent), 1)
        message = conn.sent[0]
        self.assertEqual(message["To"], "me@qq.com")
        self.assertEqual(message["Subject"], "提醒")
        self.assertIn("该喝水了", message.get_content())

    def test_email_pusher_without_account_returns_false(self) -> None:
        self.assertFalse(pushers.EmailPusher().send("t", "b"))

    def test_http_error_returns_false(self) -> None:
        seen: list[httpx.Request] = []
        with patch.dict(os.environ, {"BARK_KEY": "k"}):
            with _mock_pusher_transport(
                seen, error=httpx.ConnectError("network down")
            ):
                self.assertFalse(pushers.BarkPusher().send("t", "b"))
        self.assertEqual(len(seen), 1)


# ---------------------------------------------------------------------------
# 4. PUSH_CHANNELS 空 = 不推送；配置后按渠道推送
# ---------------------------------------------------------------------------
class PushDispatchTests(NotificationCase):
    def test_empty_channels_does_not_push(self) -> None:
        with patch.dict(
            os.environ,
            {"PUSH_CHANNELS": "", "BARK_KEY": "k", "NTFY_TOPIC": "t"},
        ):
            with patch.object(pushers, "_http_post") as fake:
                notifications.add_notification("标题", "正文", "test")
                self.assertEqual(pushers.dispatch_push("标题", "正文"), [])
        fake.assert_not_called()

    def test_configured_channels_dispatch(self) -> None:
        seen: list[httpx.Request] = []
        with patch.dict(
            os.environ,
            {
                "PUSH_CHANNELS": "bark, ntfy",
                "BARK_KEY": "k",
                "NTFY_TOPIC": "topic",
            },
        ):
            with _mock_pusher_transport(seen):
                delivered = pushers.dispatch_push("标题", "正文")
        self.assertEqual(delivered, ["bark", "ntfy"])
        self.assertEqual(len(seen), 2)


# ---------------------------------------------------------------------------
# 5. 免打扰时段
# ---------------------------------------------------------------------------
class QuietHoursTests(NotificationCase):
    def test_quiet_hours_overnight_window(self) -> None:
        from datetime import datetime, time as dt_time

        with patch.dict(os.environ, {"QUIET_HOURS": "23:00-08:00"}):
            self.assertTrue(pushers.in_quiet_hours(dt_time(23, 30)))
            self.assertTrue(pushers.in_quiet_hours(datetime(2026, 12, 15, 23, 30)))
            self.assertTrue(pushers.in_quiet_hours(datetime(2026, 12, 15, 7, 59)))
            self.assertFalse(pushers.in_quiet_hours(dt_time(12, 0)))
            self.assertFalse(pushers.in_quiet_hours(datetime(2026, 12, 15, 8, 0)))
            self.assertFalse(pushers.in_quiet_hours(datetime(2026, 12, 15, 22, 59)))

    def test_quiet_hours_disabled_by_default(self) -> None:
        from datetime import datetime

        self.assertFalse(pushers.in_quiet_hours(datetime(2026, 12, 15, 23, 30)))

    def test_quiet_hours_same_day_window_and_invalid(self) -> None:
        from datetime import datetime

        with patch.dict(os.environ, {"QUIET_HOURS": "01:00-06:00"}):
            self.assertTrue(pushers.in_quiet_hours(datetime(2026, 12, 15, 3, 0)))
            self.assertFalse(pushers.in_quiet_hours(datetime(2026, 12, 15, 12, 0)))
        with patch.dict(os.environ, {"QUIET_HOURS": "bad"}):
            self.assertFalse(pushers.in_quiet_hours(datetime(2026, 12, 15, 3, 0)))

    def test_quiet_hours_suppresses_push_but_still_stores(self) -> None:
        with patch.dict(
            os.environ,
            {
                "QUIET_HOURS": "00:00-23:59",
                "PUSH_CHANNELS": "bark",
                "BARK_KEY": "k",
            },
        ):
            with patch.object(pushers, "_http_post") as fake:
                row = notifications.add_notification("夜间通知", "正文", "test")
        self.assertTrue(row["id"])
        fake.assert_not_called()
        self.assertEqual(
            [item["id"] for item in notifications.list_notifications()], [row["id"]]
        )

    def test_in_quiet_hours_exported_from_notifications(self) -> None:
        from datetime import time as dt_time

        with patch.dict(os.environ, {"QUIET_HOURS": "23:00-08:00"}):
            self.assertTrue(notifications.in_quiet_hours(dt_time(23, 30)))
            self.assertFalse(notifications.in_quiet_hours(dt_time(12, 0)))


if __name__ == "__main__":
    unittest.main()
