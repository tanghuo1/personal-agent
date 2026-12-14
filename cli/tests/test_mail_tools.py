"""阶段 D′ D1 邮箱工具测试。

所有网络连接都被 ``unittest.mock`` 替换成内存里的假 IMAP / SMTP，
不会连接任何真实邮件服务器。
"""

from __future__ import annotations

import contextlib
import imaplib
import json
import os
import smtplib
import unittest
from email.message import EmailMessage
from unittest.mock import patch

from agent import config
from tools import mail_tools

ACCOUNT_NAME = "qq"
PASSWORD_VALUE = "app-specific-secret"


# ---------------------------------------------------------------------------
# 测试数据与假连接
# ---------------------------------------------------------------------------
def _account(**overrides):
    """构造一份测试账号配置（密码用独立变量，便于断言不泄漏）。"""
    account = {
        "name": ACCOUNT_NAME,
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "user": "tester@qq.com",
        config.MAIL_PASSWORD_KEY: PASSWORD_VALUE,
        "ssl": True,
    }
    account.update(overrides)
    return account


def _env(accounts=None):
    """临时写入 MAIL_ACCOUNTS（工具每次调用都会重新读取）。"""
    payload = json.dumps([_account()] if accounts is None else accounts, ensure_ascii=False)
    return patch.dict(os.environ, {"MAIL_ACCOUNTS": payload}, clear=False)


def _plain_message(subject: str, sender: str, body: str) -> bytes:
    """构造一封 UTF-8 纯文本邮件（中文头会以 RFC 2047 编码）。"""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content(body, charset="utf-8")
    return message.as_bytes()


def _multipart_message(subject: str, plain: str, html: str) -> bytes:
    """构造 multipart/alternative（text/plain + text/html）。"""
    message = EmailMessage()
    message["From"] = "张三 <zhang@example.com>"
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content(plain, charset="utf-8")
    message.add_alternative(html, subtype="html")
    return message.as_bytes()


def _html_message(subject: str, html: str) -> bytes:
    """构造只有 text/html 正文的邮件。"""
    message = EmailMessage()
    message["From"] = "李四 <li@example.com>"
    message["To"] = "tester@qq.com"
    message["Subject"] = subject
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content(html, subtype="html")
    return message.as_bytes()


class FakeIMAP:
    """记录调用参数的假 IMAP 客户端。"""

    def __init__(self, messages: dict[int, bytes], seen_uids=()):
        self.messages = dict(messages)
        self.seen_uids = set(seen_uids)
        self.login_calls: list[tuple[str, str]] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.search_args: tuple | None = None
        self.fetch_calls: list[tuple] = []
        self.logout_called = False

    def login(self, user: str, password: str):
        self.login_calls.append((user, password))
        return ("OK", [b"LOGIN completed"])

    def select(self, mailbox: str, readonly: bool = False):
        self.select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command: str, *args):
        command = command.upper()
        if command == "SEARCH":
            self.search_args = args
            criteria = " ".join(str(item).upper() for item in args[1:] if item)
            uids = sorted(self.messages)
            if "UNSEEN" in criteria:
                uids = [uid for uid in uids if uid not in self.seen_uids]
            return ("OK", [" ".join(str(uid) for uid in uids).encode("ascii")])
        if command == "FETCH":
            self.fetch_calls.append(args)
            uid = int(args[0])
            raw = self.messages.get(uid, b"")
            flags = "\\Seen" if uid in self.seen_uids else ""
            meta = f"1 (UID {uid} FLAGS ({flags}) BODY[] {{{len(raw)}}}".encode("ascii")
            return ("OK", [(meta, raw), b")"])
        raise AssertionError(f"unexpected IMAP command: {command}")

    def logout(self):
        self.logout_called = True
        return ("BYE", [b"LOGOUT"])


class FakeSMTP:
    """记录 login / send_message 调用的假 SMTP_SSL 客户端。"""

    def __init__(self, *args, **kwargs):
        self.connect_args = args
        self.connect_kwargs = kwargs
        self.login_calls: list[tuple[str, str]] = []
        self.sent: list[EmailMessage] = []
        self.quit_called = False
        self.closed = False

    def login(self, user: str, password: str):
        self.login_calls.append((user, password))
        return ("235", b"authenticated")

    def send_message(self, message: EmailMessage):
        self.sent.append(message)
        return {}

    def quit(self):
        self.quit_called = True
        return ("221", b"bye")

    def close(self):
        self.closed = True


@contextlib.contextmanager
def fake_imap(messages: dict[int, bytes], seen_uids=()):
    """把 imaplib.IMAP4_SSL 替换为 FakeIMAP，产出已建立的连接列表。"""
    connections: list[FakeIMAP] = []

    def factory(host, port, timeout=None):
        connection = FakeIMAP(messages, seen_uids)
        connection.connect_args = (host, port, timeout)
        connections.append(connection)
        return connection

    with patch.object(imaplib, "IMAP4_SSL", side_effect=factory) as mocked:
        yield connections, mocked


@contextlib.contextmanager
def fake_smtp():
    """把 smtplib.SMTP_SSL 替换为 FakeSMTP，产出已建立的连接列表。"""
    servers: list[FakeSMTP] = []

    def factory(*args, **kwargs):
        server = FakeSMTP(*args, **kwargs)
        servers.append(server)
        return server

    with patch.object(smtplib, "SMTP_SSL", side_effect=factory) as mocked:
        yield servers, mocked


# ---------------------------------------------------------------------------
# 工具 1：mail_list
# ---------------------------------------------------------------------------
class MailListTests(unittest.TestCase):
    def _messages(self) -> dict[int, bytes]:
        return {
            1: _plain_message("测试主题一", "张三 <zhang@example.com>", "第一封"),
            2: _plain_message("测试主题二", "李四 <li@example.com>", "第二封"),
            3: _plain_message("测试主题三", "王五 <wang@example.com>", "第三封"),
        }

    def test_lists_three_messages_newest_first_with_decoded_headers(self) -> None:
        """mock 返回 3 封：按 UID 倒序解析，中文姓名/主题解码正确。"""
        with _env(), fake_imap(self._messages(), seen_uids={1}) as (connections, _):
            result = mail_tools.mail_list({"limit": 3})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["account"], ACCOUNT_NAME)
        self.assertEqual(data["count"], 3)
        self.assertEqual([item["uid"] for item in data["messages"]], [3, 2, 1])
        self.assertEqual(data["messages"][0]["subject"], "测试主题三")
        self.assertEqual(data["messages"][1]["subject"], "测试主题二")
        self.assertEqual(data["messages"][2]["subject"], "测试主题一")
        self.assertIn("张三", data["messages"][2]["from"])
        self.assertIn("zhang@example.com", data["messages"][2]["from"])
        self.assertTrue(data["messages"][2]["seen"])
        self.assertFalse(data["messages"][0]["seen"])

        connection = connections[0]
        self.assertEqual(connection.connect_args, ("imap.qq.com", 993, 30.0))
        self.assertEqual(connection.login_calls, [("tester@qq.com", PASSWORD_VALUE)])
        self.assertEqual(connection.select_calls, [("INBOX", True)])
        self.assertTrue(connection.logout_called)
        # 不标记已读：每次抓取都必须使用 BODY.PEEK[]。
        for fetch_args in connection.fetch_calls:
            self.assertIn("BODY.PEEK[]", fetch_args[1])

    def test_unread_only_filters_seen_messages(self) -> None:
        """unread_only：搜索带 UNSEEN，且已读邮件不会出现在结果里。"""
        with _env(), fake_imap(self._messages(), seen_uids={1}) as (connections, _):
            result = mail_tools.mail_list({"unread_only": True})

        self.assertTrue(result["ok"], result)
        self.assertEqual([item["uid"] for item in result["data"]["messages"]], [3, 2])
        self.assertIn("UNSEEN", connections[0].search_args)
        for item in result["data"]["messages"]:
            self.assertFalse(item["seen"])

    def test_since_filter_is_forwarded_to_imap(self) -> None:
        """since=YYYY-MM-DD 转成 IMAP 的 dd-Mon-YYYY 搜索条件。"""
        with _env(), fake_imap(self._messages()) as (connections, _):
            result = mail_tools.mail_list({"since": "2024-01-02"})

        self.assertTrue(result["ok"], result)
        self.assertIn("SINCE 02-Jan-2024", connections[0].search_args)

    def test_invalid_since_fails_without_connecting(self) -> None:
        with _env(), fake_imap(self._messages()) as (_, mocked):
            result = mail_tools.mail_list({"since": "2024/01/02"})

        self.assertFalse(result["ok"])
        self.assertIn("YYYY-MM-DD", result["message"])
        mocked.assert_not_called()

    def test_connection_failure_returns_readable_error(self) -> None:
        """连接失败返回 ok=False 的可读错误，不向上抛异常。"""
        with _env(), patch.object(
            imaplib, "IMAP4_SSL", side_effect=OSError("connection refused")
        ):
            result = mail_tools.mail_list({})

        self.assertFalse(result["ok"])
        self.assertIn("读取邮箱", result["message"])
        self.assertIn("connection refused", result["message"])


# ---------------------------------------------------------------------------
# 工具 2：mail_read
# ---------------------------------------------------------------------------
class MailReadTests(unittest.TestCase):
    def test_multipart_prefers_text_plain(self) -> None:
        raw = _multipart_message(
            "多部分邮件",
            "纯文本正文优先",
            "<html><body><p>HTML 兜底正文</p></body></html>",
        )
        with _env(), fake_imap({7: raw}):
            result = mail_tools.mail_read({"uid": 7})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["uid"], 7)
        self.assertEqual(data["subject"], "多部分邮件")
        self.assertIn("张三", data["from"])
        self.assertEqual(data["text"], "纯文本正文优先")
        self.assertNotIn("HTML 兜底正文", data["text"])
        self.assertFalse(data["truncated"])

    def test_html_only_body_is_stripped(self) -> None:
        html = (
            "<html><head><style>.hidden{color:red}</style></head><body>"
            "<p>你好</p><p>世界</p><script>alert('x')</script></body></html>"
        )
        with _env(), fake_imap({9: _html_message("HTML 邮件", html)}):
            result = mail_tools.mail_read({"uid": 9})

        self.assertTrue(result["ok"], result)
        text = result["data"]["text"]
        self.assertIn("你好", text)
        self.assertIn("世界", text)
        self.assertNotIn("<p>", text)
        self.assertNotIn("alert('x')", text)
        self.assertNotIn(".hidden", text)

    def test_long_body_is_truncated_to_5000_chars(self) -> None:
        raw = _plain_message("长邮件", "张三 <zhang@example.com>", "甲" * 6000)
        with _env(), fake_imap({11: raw}):
            result = mail_tools.mail_read({"uid": 11})

        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["data"]["text"]), 5000)
        self.assertTrue(result["data"]["truncated"])

    def test_missing_uid_fails(self) -> None:
        with _env(), fake_imap({}):
            result = mail_tools.mail_read({"uid": 42})

        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])


# ---------------------------------------------------------------------------
# 工具 3：mail_send
# ---------------------------------------------------------------------------
class MailSendTests(unittest.TestCase):
    def test_send_calls_login_and_send_message(self) -> None:
        with _env(), fake_smtp() as (servers, _):
            result = mail_tools.mail_send(
                {
                    "to": "a@example.com, b@example.com",
                    "subject": "你好",
                    "body": "正文内容",
                }
            )

        self.assertTrue(result["ok"], result)
        server = servers[0]
        self.assertEqual(server.connect_args, ("smtp.qq.com", 465))
        self.assertEqual(server.connect_kwargs.get("timeout"), 30.0)
        self.assertEqual(server.login_calls, [("tester@qq.com", PASSWORD_VALUE)])
        self.assertEqual(len(server.sent), 1)
        self.assertTrue(server.quit_called)

        sent = server.sent[0]
        self.assertEqual(sent["From"], "tester@qq.com")
        self.assertEqual(sent["To"], "a@example.com, b@example.com")
        self.assertEqual(sent["Subject"], "你好")
        body_part = sent.get_body(preferencelist=("plain",))
        self.assertIsNotNone(body_part)
        assert body_part is not None
        self.assertEqual(body_part.get_content().strip(), "正文内容")
        self.assertEqual(result["data"]["to"], ["a@example.com", "b@example.com"])
        self.assertEqual(result["data"]["message_id"], sent["Message-ID"])
        self.assertTrue(result["data"]["message_id"])
        self.assertTrue(result["data"]["message_id"].endswith("@qq.com>"))

    def test_empty_or_invalid_recipients_fail_before_connecting(self) -> None:
        cases = {
            "": "不能为空",
            "   ": "不能为空",
            ",": "不能为空",
            "not-an-email": "格式不正确",
            "@example.com": "格式不正确",
            "user@": "格式不正确",
        }
        with _env(), fake_smtp() as (_, mocked):
            for to, expected in cases.items():
                with self.subTest(to=to):
                    result = mail_tools.mail_send(
                        {"to": to, "subject": "主题", "body": "正文"}
                    )
                    self.assertFalse(result["ok"])
                    self.assertIn(expected, result["message"])
            mocked.assert_not_called()


# ---------------------------------------------------------------------------
# 工具 4：mail_accounts
# ---------------------------------------------------------------------------
class MailAccountsTests(unittest.TestCase):
    def test_lists_accounts_without_password(self) -> None:
        with _env():
            result = mail_tools.mail_accounts({})

        self.assertTrue(result["ok"], result)
        accounts = result["data"]["accounts"]
        self.assertEqual(len(accounts), 1)
        self.assertEqual(set(accounts[0]), {"name", "user", "imap_host"})
        self.assertEqual(accounts[0]["name"], ACCOUNT_NAME)
        self.assertEqual(accounts[0]["user"], "tester@qq.com")
        self.assertEqual(accounts[0]["imap_host"], "imap.qq.com")

        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(PASSWORD_VALUE, blob)
        self.assertNotIn(config.MAIL_PASSWORD_KEY, blob)


# ---------------------------------------------------------------------------
# 未配置
# ---------------------------------------------------------------------------
class MailUnconfiguredTests(unittest.TestCase):
    def test_all_mail_tools_report_not_configured(self) -> None:
        """未配置（空串 / 非法 JSON / 空数组）时四个工具都返回「邮箱未配置」。"""
        cases = [
            (mail_tools.mail_list, {}),
            (mail_tools.mail_read, {"uid": 1}),
            (mail_tools.mail_send, {"to": "a@example.com"}),
            (mail_tools.mail_accounts, {}),
        ]
        for env_value in ("", "not-json", "[]"):
            with patch.dict(os.environ, {"MAIL_ACCOUNTS": env_value}, clear=False):
                for function, params in cases:
                    with self.subTest(env=env_value, tool=function.__name__):
                        result = function(params)
                        self.assertFalse(result["ok"])
                        self.assertIn("邮箱未配置", result["message"])


# ---------------------------------------------------------------------------
# 配置解析与注册表接线
# ---------------------------------------------------------------------------
class MailConfigTests(unittest.TestCase):
    def test_defaults_are_filled(self) -> None:
        payload = json.dumps(
            [
                {
                    "user": "u@example.com",
                    "imap_host": "imap.example.com",
                    "smtp_host": "smtp.example.com",
                    config.MAIL_PASSWORD_KEY: "secret",
                }
            ]
        )
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": payload}, clear=False):
            accounts = config.get_mail_accounts()

        self.assertEqual(len(accounts), 1)
        account = accounts[0]
        self.assertEqual(account["name"], "u@example.com")
        self.assertEqual(account["imap_port"], 993)
        self.assertEqual(account["smtp_port"], 465)
        self.assertTrue(account["ssl"])

    def test_invalid_json_returns_empty_list(self) -> None:
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": "{broken"}, clear=False):
            self.assertEqual(config.get_mail_accounts(), [])

    def test_missing_required_fields_are_skipped(self) -> None:
        payload = json.dumps(
            [
                {"user": "no-host@example.com"},
                {
                    "user": "ok@example.com",
                    "imap_host": "imap.example.com",
                    "smtp_host": "smtp.example.com",
                    config.MAIL_PASSWORD_KEY: "secret",
                },
            ]
        )
        with patch.dict(os.environ, {"MAIL_ACCOUNTS": payload}, clear=False):
            accounts = config.get_mail_accounts()

        self.assertEqual([item["user"] for item in accounts], ["ok@example.com"])


class MailRegistryTests(unittest.TestCase):
    def test_permission_flags(self) -> None:
        from tools import registry

        for name in ("mail_list", "mail_read", "mail_accounts"):
            with self.subTest(tool=name):
                spec = registry.TOOL_REGISTRY[name]
                self.assertIs(spec.mutating, False)
                self.assertIs(spec.confirm_required, False)
        send = registry.TOOL_REGISTRY["mail_send"]
        self.assertIs(send.mutating, True)
        self.assertIs(send.confirm_required, True)

    def test_visibility_and_plan_mode_filtering(self) -> None:
        from tools import registry

        normal = {item["function"]["name"] for item in registry.get_tool_schemas()}
        self.assertTrue(
            {"mail_list", "mail_read", "mail_send", "mail_accounts"} <= normal
        )
        plan = {item["function"]["name"] for item in registry.get_tool_schemas(mode="plan")}
        self.assertNotIn("mail_send", plan)
        self.assertIn("mail_list", plan)


if __name__ == "__main__":
    unittest.main()
