"""第七轮 C1：待批准「改完再批」（编辑接口、白名单、打码保护、留痕与并发）。

外部边界（IMAP 服务器、SMTP 服务器）用假连接/假 SMTP 替代；被测的
编辑服务、数据库迁移、去重、附件摘要校验与工具执行逻辑全部走真实代码。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon import parked_edit  # noqa: E402
from daemon import mail_queue as mail_queue_store  # noqa: E402
from daemon.server import create_app  # noqa: E402
from tools import contact_tools, mail_tools, registry  # noqa: E402

ACCOUNT = {
    "name": "tester",
    "imap_host": "imap.example.com",
    "smtp_host": "smtp.example.com",
    "user": "me@example.com",
    "pass": "secret",
    "ssl": True,
}
_FAKE_API_KEY = "sk" + "-" + "K" * 24
FIXTURE_028_DIR = (
    Path(__file__).resolve().parent / "fixtures" / "datadirs" / "0.1.28"
)


def _original_bytes(subject: str = "原信主题") -> bytes:
    message = EmailMessage()
    message["From"] = "Boss <boss@example.test>"
    message["To"] = "me@example.com"
    message["Subject"] = subject
    message["Message-ID"] = "<orig-edit-1@example.test>"
    message.set_content("原信正文")
    return message.as_bytes()


class _FakeIMAP:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.logins = 0

    def login(self, user, password):
        self.logins += 1
        return ("OK", [b"ok"])

    def select(self, mailbox, readonly=True):
        return ("OK", [b"1"])

    def uid(self, command, *args):
        meta = b"1 (UID 9 FLAGS () BODY[] {%d}" % len(self.raw)
        return ("OK", [(meta, self.raw), b")"])

    def logout(self):
        return ("BYE", [b"ok"])


class _FakeSMTP:
    def __init__(self) -> None:
        self.sent: list = []

    def login(self, user, credential):
        return ("235", b"ok")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [b"bye"])

    def close(self):
        return None


class _ParkedEditBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c1-parked-edit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir()
        self.data.mkdir()
        env = {
            "DATA_DIR": str(self.data),
            "PERMISSION_MODE": "auto",
            "AGENT_WORKSPACE": "",
            "PERSONAL_AGENT_WORKSPACE": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "MAIL_ACCOUNTS": json.dumps([ACCOUNT], ensure_ascii=False),
            "MAIL_SEND_DELAY_SECONDS": "0",
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "MEMORY_AUTOEXTRACT_ENABLED": "0",
            "NO_COLOR": "1",
        }
        env_patch = mock.patch.dict(os.environ, env, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for target, attr, value in (
            (config, "PROJECT_ROOT", self.workspace),
            (config, "workspace_root", lambda: self.workspace),
            (config, "workspace_base", lambda: self.workspace),
            (config, "workspace_unrestricted", lambda: False),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)
        self.db_path = self.data / "daemon" / "events.db"

    def _client(self, **overrides) -> tuple:
        app = create_app(
            {
                "data_dir": self.data,
                "web_dir": self.data / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
                **overrides,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        headers = {"x-pa-token": app.state.daemon.token}
        return app, client, headers

    def _park_mail(self, **extra) -> dict:
        params = {
            "to": "known@example.com",
            "subject": "原邮件主题",
            "body": "原邮件正文",
        }
        params.update(extra)
        return parked_store.park_action(
            "mail_send",
            params,
            session_id="s-mail-edit",
            turn_id="t-mail-edit",
            trigger="guard",
            db_path=self.db_path,
        )

    def _park_calendar(self, session_id: str = "s-cal-edit", **extra) -> dict:
        params = {
            "title": "产品评审",
            "start": "2027-01-06T10:00",
            "end": "2027-01-06T11:00",
            "location": "会议室 A",
            "note": "带周报",
            "rrule": "FREQ=WEEKLY;COUNT=3",
        }
        params.update(extra)
        return parked_store.park_action(
            "calendar_add",
            params,
            session_id=session_id,
            turn_id="t-cal-edit",
            trigger="guard",
            db_path=self.db_path,
        )

    def _edit(self, client, headers, row_id: str, body: dict):
        return client.post(f"/api/parked/{row_id}/edit", json=body, headers=headers)

    def _raw_row(self, row_id: str) -> sqlite3.Row | None:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(
                "SELECT * FROM parked_actions WHERE id = ?", (row_id,)
            ).fetchone()
        finally:
            connection.close()


class MailEditTests(_ParkedEditBase):
    def test_settable_fields_update_preview_and_approve_uses_edited_values(self) -> None:
        _app, client, headers = self._client()
        row = self._park_mail()
        resp = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 0, "set": {"subject": "新主题", "body": "新正文"}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["parked"]["preview"]["subject"], "新主题")
        self.assertEqual(body["parked"]["preview"]["body"], "新正文")
        self.assertEqual(body["parked"]["preview"]["version"], 3)
        self.assertEqual(body["parked"]["preview"]["editCount"], 1)
        self.assertEqual(body["parked"]["preview"]["editable"], ["to", "subject", "body"])

        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            approved = client.post(
                f"/api/parked/{row['id']}/approve", headers=headers
            )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(len(smtp.sent), 1, smtp.sent)
        sent = smtp.sent[0]
        self.assertEqual(sent["Subject"], "新主题")
        self.assertIn("新正文", sent.get_content())
        raw = self._raw_row(row["id"])
        self.assertEqual(raw["status"], "executed")

        actions = actions_store.list_actions(db_path=self.db_path)
        self.assertEqual(len(actions), 1, actions)
        self.assertTrue(actions[0]["summary"].startswith("[待批准·已修改]"), actions[0])
        self.assertFalse(actions[0]["summary"].startswith("[待批准] [待批准"), actions[0])

    def test_masked_fields_not_editable_and_body_with_secret_keeps_body_when_only_subject_edited(self) -> None:
        # 正文含假密钥：body 不可改，但只改主题后批准发出的正文必须与原文一致。
        original_body = f"密钥是 {_FAKE_API_KEY} 请保密"
        row = self._park_mail(body=original_body, subject="含密钥主题")
        self.assertNotIn("body", row["preview"]["editable"])
        self.assertIn("subject", row["preview"]["editable"])
        self.assertNotIn(_FAKE_API_KEY, json.dumps(row["preview"], ensure_ascii=False))
        self.assertIn("***", row["preview"]["body"])

        _app, client, headers = self._client()
        bad = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"body": "洗掉密钥"}}
        )
        self.assertEqual(bad.status_code, 400, bad.text)

        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            ok = self._edit(
                client, headers, row["id"], {"editCount": 0, "set": {"subject": "改后主题"}}
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            approved = client.post(
                f"/api/parked/{row['id']}/approve", headers=headers
            )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(len(smtp.sent), 1)
        sent_text = smtp.sent[0].get_content()
        self.assertIn(original_body, sent_text)
        self.assertNotIn("***", sent_text)
        raw = self._raw_row(row["id"])
        stored = json.loads(raw["original_params"])
        self.assertEqual(stored["body"], original_body)
        self.assertEqual(stored["subject"], "含密钥主题")

        # 同样验证收件人含打码内容时 to 不在 editable。
        row2 = self._park_mail(to=f"{_FAKE_API_KEY}@example.test")
        self.assertNotIn("to", row2["preview"]["editable"])
        # 用打码敏感词模拟含打码内容的主题字段：
        row3 = self._park_mail(subject="note PASSWORD=topsecret99 here")
        self.assertNotIn("subject", row3["preview"]["editable"])
        self.assertIn("to", row3["preview"]["editable"])
        bad2 = self._edit(
            client, headers, row3["id"], {"editCount": 0, "set": {"subject": "覆盖"}}
        )
        self.assertEqual(bad2.status_code, 400, bad2.text)

    def test_html_body_requires_removal_when_editing_body_and_cannot_rewrite_html(self) -> None:
        _app, client, headers = self._client()
        row = self._park_mail(body="纯文本", html_body="<p>旧 HTML</p>")
        self.assertIn("htmlText", row["preview"])

        fail_resp = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"body": "新纯文本"}}
        )
        self.assertEqual(fail_resp.status_code, 400, fail_resp.text)
        unchanged = self._raw_row(row["id"])
        self.assertEqual(unchanged["params"], json.dumps(row["params"], ensure_ascii=False))

        rewrite_html = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 0, "set": {"html_body": "<p>恶意新 HTML</p>"}},
        )
        self.assertEqual(rewrite_html.status_code, 400, rewrite_html.text)

        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            ok = self._edit(
                client,
                headers,
                row["id"],
                {
                    "editCount": 0,
                    "set": {"body": "新纯文本"},
                    "remove": {"html_body": True},
                },
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertNotIn("htmlText", ok.json()["parked"]["preview"])
            approved = client.post(
                f"/api/parked/{row['id']}/approve", headers=headers
            )
            self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(len(smtp.sent), 1)
        raw_mime = smtp.sent[0].as_string()
        self.assertIn("新纯文本", smtp.sent[0].get_content())
        self.assertNotIn("旧 HTML", raw_mime)

    def test_remove_attachments_by_index_preserves_digests_and_detects_swapped_file(self) -> None:
        (self.workspace / "docs").mkdir(parents=True, exist_ok=True)
        (self.workspace / "docs" / "a.txt").write_bytes(b"content-A")
        (self.workspace / "docs" / "b.txt").write_bytes(b"content-B")
        _app, client, headers = self._client()
        row = self._park_mail(attachments=["docs/a.txt", "docs/b.txt"])
        self.assertEqual(len(row["preview"]["attachmentDetails"]), 2)

        # 越界下标返回 400
        bad_idx = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 0, "remove": {"attachments": [5]}},
        )
        self.assertEqual(bad_idx.status_code, 400, bad_idx.text)

        # 停放后篡改附件 A，删除附件 B（下标 1），保留 A 原 sha256 → 批准失败、0 封
        (self.workspace / "docs" / "a.txt").write_bytes(b"TAMPERED-A")
        ok = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 0, "remove": {"attachments": [1]}},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        details = ok.json()["parked"]["preview"]["attachmentDetails"]
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["name"], "a.txt")

        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            approved = client.post(
                f"/api/parked/{row['id']}/approve", headers=headers
            )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertFalse(approved.json()["ok"])
        self.assertEqual(approved.json()["parked"]["status"], "failed")
        self.assertEqual(smtp.sent, [])
        # 原始摘要未被洗白：库里 A 的 sha256 仍是停放时算的
        digests = json.loads(self._raw_row(row["id"])["attachments_sha256"])
        self.assertEqual(len(digests), 1)
        import hashlib

        self.assertEqual(
            digests[0]["sha256"], hashlib.sha256(b"content-A").hexdigest()
        )

    def test_reply_to_uid_mail_edits_subject_while_imap_down_and_keeps_name_mapping(self) -> None:
        contact_tools.upsert_contact("张三", "zhangsan@example.test")
        fake_imap = _FakeIMAP(_original_bytes("季度汇报"))
        with mock.patch.object(mail_tools, "_open_imap", return_value=fake_imap):
            row = self._park_mail(
                to="张三, known@example.com",
                reply_to_uid=9,
                subject="",
            )
        self.assertEqual(row["params"]["subject"], "Re: 季度汇报")
        row_clean = parked_store.get_parked(row["id"], db_path=self.db_path, public=False)
        orig_recips = row_clean["preview"]["recipients"]
        self.assertEqual(orig_recips[0]["resolvedFrom"], "张三")
        self.assertEqual(orig_recips[0]["address"], "zhangsan@example.test")

        _app, client, headers = self._client()
        # IMAP 全程抛错：改主题仍应成功且不触发 IMAP，未改动的收件人仍显示「名字 → 地址」
        with mock.patch("tools._mail_core._open_imap", side_effect=RuntimeError("IMAP connection refused")):
            resp = self._edit(
                client,
                headers,
                row["id"],
                {"editCount": 0, "set": {"subject": "改后回复主题"}},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        preview = resp.json()["parked"]["preview"]
        self.assertEqual(preview["subject"], "改后回复主题")
        self.assertEqual(preview["replyToUid"], 9)
        self.assertEqual(preview["replyFrom"], "Boss <boss@example.test>")
        self.assertEqual(preview["replySubject"], "季度汇报")
        self.assertEqual(preview["recipients"], orig_recips)
        self.assertEqual(preview["recipients"][0]["resolvedFrom"], "张三")
        self.assertEqual(preview["account"], row_clean["preview"]["account"])
        # 账户、reply_to_uid 未变
        self.assertEqual(self._raw_row(row["id"])["params"] and json.loads(self._raw_row(row["id"])["params"])["reply_to_uid"], 9)

    def test_change_to_contact_name_resolves_address_and_shows_name_arrow(self) -> None:
        contact_tools.upsert_contact("李四", "lisi@example.test")
        contact_tools.upsert_contact("王五", "wangwu@example.test")
        _app, client, headers = self._client()
        row = self._park_mail(to="lisi@example.test")
        resp = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"to": "王五, boss@example.test"}}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        recips = resp.json()["parked"]["preview"]["recipients"]
        self.assertEqual(recips[0]["address"], "wangwu@example.test")
        self.assertEqual(recips[0]["resolvedFrom"], "王五")
        self.assertEqual(recips[1]["address"], "boss@example.test")

        # 改出无法解析的收件人返回 400 且行不变
        before = self._raw_row(row["id"])
        bad = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 1, "set": {"to": "不存在的联系人名字XYZ"}},
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        after = self._raw_row(row["id"])
        self.assertEqual(after["params"], before["params"])
        self.assertEqual(after["edit_count"], before["edit_count"])

    def test_old_mail_without_context_has_empty_editable_and_cannot_edit(self) -> None:
        row = self._park_mail()
        # 模拟 0.1.32/0.1.33 停放的 mail_send 行：snapshot = {}
        connection = sqlite3.connect(str(self.db_path))
        try:
            with connection:
                connection.execute(
                    "UPDATE parked_actions SET snapshot = '{}' WHERE id = ?",
                    (row["id"],),
                )
        finally:
            connection.close()
        listed = parked_store.get_parked(row["id"], db_path=self.db_path, public=True)
        self.assertEqual(listed["preview"]["editable"], [])
        _app, client, headers = self._client()
        resp = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"subject": "x"}}
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self._raw_row(row["id"])["params"], json.dumps(row["params"], ensure_ascii=False))


class FieldGuardAndStateTests(_ParkedEditBase):
    def test_immutable_fields_new_attachments_and_account_reply_forbidden(self) -> None:
        _app, client, headers = self._client()
        row = self._park_mail(account="tester")
        for key, value in (
            ("account", "other"),
            ("reply_to_uid", 99),
            ("attachments", ["docs/new.txt"]),
            ("html_body", "<b>x</b>"),
            ("confirm", True),
            ("tool", "run_shell"),
        ):
            with self.subTest(key=key):
                resp = self._edit(
                    client, headers, row["id"], {"editCount": 0, "set": {key: value}}
                )
                self.assertEqual(resp.status_code, 400, resp.text)

        # 顶层多余键、remove 不可删字段、空 set/remove 都 400
        self.assertEqual(
            self._edit(client, headers, row["id"], {"editCount": 0, "set": {"subject": "a"}, "extra": 1}).status_code,
            400,
        )
        self.assertEqual(
            self._edit(client, headers, row["id"], {"editCount": 0, "remove": {"subject": True}}).status_code,
            400,
        )
        self.assertEqual(
            self._edit(client, headers, row["id"], {"editCount": 0}).status_code,
            400,
        )

        # calendar_accept_invite 不可改：editable 为空，改任何字段 400
        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(
                    "UPDATE parked_actions SET tool = 'calendar_accept_invite' WHERE id = ?",
                    (row["id"],),
                )
        finally:
            conn.close()
        listed = parked_store.get_parked(row["id"], db_path=self.db_path, public=True)
        self.assertEqual(listed["preview"]["editable"], [])
        resp = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"title": "x"}}
        )
        self.assertEqual(resp.status_code, 400, resp.text)

    def test_non_pending_and_expired_return_409_and_edit_count_conflict(self) -> None:
        _app, client, headers = self._client()
        row = self._park_calendar()
        wrong_count = self._edit(
            client, headers, row["id"], {"editCount": 3, "set": {"title": "x"}}
        )
        self.assertEqual(wrong_count.status_code, 409, wrong_count.text)

        for status in ("approved", "rejected", "executed", "failed", "expired"):
            r = self._park_calendar(session_id=f"s-{status}")
            connection = sqlite3.connect(str(self.db_path))
            try:
                with connection:
                    connection.execute(
                        "UPDATE parked_actions SET status = ? WHERE id = ?",
                        (status, r["id"]),
                    )
            finally:
                connection.close()
            resp = self._edit(
                client, headers, r["id"], {"editCount": 0, "set": {"title": "x"}}
            )
            self.assertEqual(resp.status_code, 409, (status, resp.text))

        # 已过期的 pending 行：返回 409 且不变 pending
        expired = self._park_calendar(session_id="s-exp-pending")
        past = time.time() - 100
        connection = sqlite3.connect(str(self.db_path))
        try:
            with connection:
                connection.execute(
                    "UPDATE parked_actions SET expires_at = ? WHERE id = ?",
                    (past, expired["id"]),
                )
        finally:
            connection.close()
        resp_exp = self._edit(
            client, headers, expired["id"], {"editCount": 0, "set": {"title": "x"}}
        )
        self.assertEqual(resp_exp.status_code, 409, resp_exp.text)
        # 不传 token → 401（与 approve 同一鉴权中间件）
        no_auth = client.post(
            f"/api/parked/{row['id']}/edit", json={"editCount": 0, "set": {"title": "x"}}
        )
        self.assertEqual(no_auth.status_code, 401, no_auth.text)

    def test_dedupe_conflict_returns_409_and_row_unchanged(self) -> None:
        _app, client, headers = self._client()
        r1 = self._park_calendar(title="会议甲")
        self._park_calendar(
            title="会议乙",
            start="2027-01-07T10:00",
            end="2027-01-07T11:00",
        )
        # 把 r1 改成另一条的参数 → 命中去重口径，返回 409，r1 不变
        before = self._raw_row(r1["id"])
        dup = self._edit(
            client,
            headers,
            r1["id"],
            {
                "editCount": 0,
                "set": {
                    "title": "会议乙",
                    "start": "2027-01-07T10:00",
                    "end": "2027-01-07T11:00",
                },
            },
        )
        self.assertEqual(dup.status_code, 409, dup.text)
        after = self._raw_row(r1["id"])
        self.assertEqual(after["params"], before["params"])
        self.assertEqual(after["edit_count"], 0)


class CalendarEditTests(_ParkedEditBase):
    def test_calendar_fields_update_preview_remove_rrule_and_approve_with_edited_values(self) -> None:
        _app, client, headers = self._client()
        row = self._park_calendar()
        # 非法时间返回 400 且行不变
        before = self._raw_row(row["id"])
        for bad_start in ("not-a-date", "2027-13-40T99:99"):
            bad = self._edit(
                client, headers, row["id"], {"editCount": 0, "set": {"start": bad_start}}
            )
            self.assertEqual(bad.status_code, 400, bad.text)
        # end < start 返回 400
        bad_interval = self._edit(
            client,
            headers,
            row["id"],
            {"editCount": 0, "set": {"end": "2027-01-06T09:00"}},
        )
        self.assertEqual(bad_interval.status_code, 400, bad_interval.text)
        # 空 title 触发 schema 校验失败（minLength=1）
        empty_title = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"title": ""}}
        )
        self.assertEqual(empty_title.status_code, 400, empty_title.text)
        self.assertEqual(self._raw_row(row["id"])["params"], before["params"])

        # 逐个可改字段更新预览 + rrule 删除
        ok1 = self._edit(
            client,
            headers,
            row["id"],
            {
                "editCount": 0,
                "set": {
                    "title": "改后标题",
                    "start": "2027-01-08T14:00",
                    "end": "2027-01-08T15:30",
                    "location": "新会议室",
                    "note": "新备注",
                },
                "remove": {"rrule": True},
            },
        )
        self.assertEqual(ok1.status_code, 200, ok1.text)
        p = ok1.json()["parked"]["preview"]
        self.assertEqual(p["title"], "改后标题")
        self.assertEqual(p["start"], "2027-01-08T14:00")
        self.assertEqual(p["end"], "2027-01-08T15:30")
        self.assertEqual(p["location"], "新会议室")
        self.assertEqual(p["note"], "新备注")
        self.assertEqual(p["rrule"], "")
        self.assertEqual(p["version"] if "version" in p else 3, 3)

        ok2 = self._edit(
            client, headers, row["id"], {"editCount": 1, "set": {"all_day": True}}
        )
        self.assertEqual(ok2.status_code, 200, ok2.text)
        self.assertTrue(ok2.json()["parked"]["preview"]["allDay"])

        approved = client.post(f"/api/parked/{row['id']}/approve", headers=headers)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["parked"]["status"], "executed")
        cal = json.loads((self.data / "calendar.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cal["events"]), 1, cal)
        event = cal["events"][0]
        self.assertEqual(event["title"], "改后标题")
        self.assertTrue(event.get("all_day"))
        self.assertFalse(event.get("rrule"))
        actions = actions_store.list_actions(db_path=self.db_path)
        self.assertEqual(len(actions), 1, actions)
        self.assertTrue(actions[0]["summary"].startswith("[待批准·已修改]"), actions[0])

    def test_each_calendar_field_individually_updates_preview(self) -> None:
        _app, client, headers = self._client()
        cases = [
            ("title", "新会议标题", "title", "新会议标题"),
            ("start", "2027-01-05T09:00", "start", "2027-01-05T09:00"),
            ("end", "2027-01-06T12:00", "end", "2027-01-06T12:00"),
            ("all_day", True, "allDay", True),
            ("location", "B2 报告厅", "location", "B2 报告厅"),
            ("note", "仅看电子版", "note", "仅看电子版"),
        ]
        for field, value, preview_key, expected in cases:
            with self.subTest(field=field):
                row = self._park_calendar(session_id=f"s-ind-{field}")
                self.assertIn(field, row["preview"]["editable"])
                resp = self._edit(
                    client,
                    headers,
                    row["id"],
                    {"editCount": 0, "set": {field: value}},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["parked"]["preview"][preview_key], expected)


        # 未修改的行批准后仍是 [待批准] 前缀、无双前缀
        unedited = self._park_calendar(session_id="s-unedited")
        client.post(f"/api/parked/{unedited['id']}/approve", headers=headers)
        actions2 = actions_store.list_actions(db_path=self.db_path)
        summaries = [a["summary"] for a in actions2]
        self.assertTrue(any(s.startswith("[待批准] ") and "已修改" not in s for s in summaries), summaries)
        self.assertFalse(any("[待批准] [待批准" in s for s in summaries), summaries)


class ConcurrencyAndAuditTests(_ParkedEditBase):
    def test_concurrent_two_edits_only_one_succeeds(self) -> None:
        row = self._park_calendar()
        # 准备放闸，让两个线程同时在锁外准备完成后一起进入写回阶段。
        original_build = __import__(
            "tools.approval_previews", fromlist=["build_parked_preview"]
        ).build_parked_preview
        barrier = threading.Barrier(2, timeout=10)
        call_count = {"n": 0}
        lock = threading.Lock()

        def _synced_build(*args, **kwargs):
            with lock:
                call_count["n"] += 1
                mine = call_count["n"]
            result = original_build(*args, **kwargs)
            if mine <= 2:
                barrier.wait()
            return result

        outcomes: list[int] = []

        def _worker(title: str) -> None:
            with mock.patch(
                "tools.approval_previews.build_parked_preview",
                side_effect=_synced_build,
            ):
                res = parked_edit.edit_parked(
                    row["id"],
                    {"editCount": 0, "set": {"title": title}},
                    db_path=self.db_path,
                )
                outcomes.append(200 if res.get("ok") else int(res["http_status"]))

        t1 = threading.Thread(target=_worker, args=("并发一",))
        t2 = threading.Thread(target=_worker, args=("并发二",))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(sorted(outcomes), [200, 409], outcomes)
        raw = self._raw_row(row["id"])
        self.assertEqual(int(raw["edit_count"]), 1)

    def test_edit_after_approve_started_returns_409_and_edit_then_approve_both_succeed(self) -> None:
        _app, client, headers = self._client()
        row = self._park_calendar(title="先改后批")
        # 「先改后批」都成功
        edited = self._edit(
            client, headers, row["id"], {"editCount": 0, "set": {"title": "改过的先改后批"}}
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        approved = client.post(f"/api/parked/{row['id']}/approve", headers=headers)
        self.assertEqual(approved.status_code, 200, approved.text)
        cal = json.loads((self.data / "calendar.json").read_text(encoding="utf-8"))
        self.assertEqual(cal["events"][0]["title"], "改过的先改后批")
        after_approve_edit = self._edit(
            client, headers, row["id"], {"editCount": 1, "set": {"title": "迟到修改"}}
        )
        self.assertEqual(after_approve_edit.status_code, 409, after_approve_edit.text)

        # 模拟「批准已开始执行（status 已 claim 为 approved，但尚未跑完）时再改」
        row2 = self._park_calendar(session_id="s-inflight", title="执行中")
        orig_execute = parked_store.approve_parked

        def _slow_claim_then_execute(*args, **kwargs):
            return orig_execute(*args, **kwargs)

        del _slow_claim_then_execute, orig_execute
        # 直接在执行函数里尝试发起编辑：此时行已是 approved，必须 409
        from daemon import parked_execute

        orig_run_handler = parked_execute._run_handler
        edit_during_exec: list[dict] = []

        def _run_and_try_edit(r, params, db_path):
            edit_during_exec.append(
                parked_edit.edit_parked(
                    row2["id"],
                    {"editCount": 0, "set": {"title": "执行中改"}},
                    db_path=self.db_path,
                )
            )
            return orig_run_handler(r, params, db_path)

        with mock.patch.object(parked_execute, "_run_handler", side_effect=_run_and_try_edit):
            res2 = parked_store.approve_parked(row2["id"], db_path=self.db_path)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(len(edit_during_exec), 1)
        self.assertEqual(edit_during_exec[0]["http_status"], 409, edit_during_exec)

    def test_original_params_edit_count_edited_at_audit_and_preview_history_redacted(self) -> None:
        _app, client, headers = self._client()
        row = self._park_calendar(title="原始标题")
        self.assertIsNone(row["editCount"] or None)
        self._edit(client, headers, row["id"], {"editCount": 0, "set": {"title": "第一次改"}})
        raw1 = self._raw_row(row["id"])
        self.assertEqual(int(raw1["edit_count"]), 1)
        self.assertIsNotNone(raw1["edited_at"])
        self.assertEqual(json.loads(raw1["original_params"])["title"], "原始标题")
        self.assertEqual(json.loads(raw1["params"])["title"], "第一次改")

        # 再改包含打码原值的 note：original_params 保留第一次前的原文，接口响应脱敏
        secret = _FAKE_API_KEY
        connection = sqlite3.connect(str(self.db_path))
        try:
            with connection:
                p = json.loads(raw1["params"])
                p["note"] = f"含 {secret}"
                # 直接把当前 params 设为含密钥，然后改 title（note 不在 editable 所以不改 note）
                connection.execute(
                    "UPDATE parked_actions SET params = ? WHERE id = ?",
                    (json.dumps(p), row["id"]),
                )
        finally:
            connection.close()
        pub = parked_store.get_parked(row["id"], db_path=self.db_path, public=True)
        self.assertNotIn("note", pub["preview"]["editable"])
        resp = self._edit(client, headers, row["id"], {"editCount": 1, "set": {"title": "第二次改"}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn(secret, resp.text)
        raw2 = self._raw_row(row["id"])
        self.assertEqual(int(raw2["edit_count"]), 2)
        self.assertEqual(json.loads(raw2["original_params"])["title"], "原始标题")
        edited_fields = resp.json()["parked"]["preview"]["editedFields"]
        title_change = next(f for f in edited_fields if f["field"] == "title")
        self.assertEqual(title_change["before"], "原始标题")
        self.assertEqual(title_change["after"], "第二次改")


class SchemaMigrationEditColumnsTests(_ParkedEditBase):
    def test_0_1_28_fixture_migration_backup_idempotent_and_editable(self) -> None:
        data_dir = self.root / "migrated-data"
        shutil.copytree(FIXTURE_028_DIR, data_dir)
        db_path = data_dir / "daemon" / "events.db"
        env_patch = mock.patch.dict(os.environ, {"DATA_DIR": str(data_dir)}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        cache_key = str(db_path.resolve())
        parked_store._INITIALIZED.discard(cache_key)
        self.addCleanup(parked_store._INITIALIZED.discard, cache_key)

        # 迁移前先手动补一次检查，调用 ensure_schema 触发迁移前备份。
        parked_store.ensure_schema(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            cols = {r[1] for r in conn.execute('PRAGMA table_info(parked_actions)')}
        finally:
            conn.close()
        self.assertTrue({"original_params", "edit_count", "edited_at"} <= cols)

        # 确认备份 zip 里的库是迁移前结构
        backups = sorted((data_dir / "backups").glob("*.zip"))
        self.assertTrue(backups)
        extract_dir = self.root / "bak-extract"
        extract_dir.mkdir()
        with zipfile.ZipFile(backups[0]) as zf:
            zf.extract("daemon/events.db", extract_dir)
        bak_conn = sqlite3.connect(str(extract_dir / "daemon" / "events.db"))
        try:
            bak_cols = {r[1] for r in bak_conn.execute("PRAGMA table_info(parked_actions)")}
        finally:
            bak_conn.close()
        self.assertNotIn("original_params", bak_cols)

        # 幂等：删掉当天备份后重跑 ensure_schema，不再建备份也不改表
        shutil.rmtree(data_dir / "backups")
        parked_store._INITIALIZED.discard(cache_key)
        parked_store.ensure_schema(db_path)
        self.assertFalse((data_dir / "backups").exists() and any((data_dir / "backups").iterdir()))

        # 升级后的 0.1.28 calendar_add 行可编辑
        app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        headers = {"x-pa-token": app.state.daemon.token}
        listing = client.get("/api/parked", headers=headers).json()["parked"]
        target = next(item for item in listing if item["id"] == "parked-fixture-001")
        self.assertEqual(target["status"], "pending")
        self.assertIn("title", target["preview"]["editable"])
        resp = client.post(
            f"/api/parked/{target['id']}/edit",
            json={"editCount": 0, "set": {"title": "升级后改标题"}},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["parked"]["preview"]["title"], "升级后改标题")


if __name__ == "__main__":
    unittest.main()
