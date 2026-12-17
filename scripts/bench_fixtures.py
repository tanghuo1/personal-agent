#!/usr/bin/env python3
"""R20 任务基准夹具安装与假邮箱/假 SMTP。

夹具目录 ``bench/fixtures/<id>/`` 约定::

    workspace/        # 安装到任务工作区（daemon 的 workspace_root）
    data_dir/         # 安装到任务 DATA_DIR（日历、联系人等初始数据）
    mail.json         # 假邮箱初始邮件 + 账号（复用 daily_drill 的假 IMAP/SMTP 思路）
    attachments/...   # mail.json 里附件引用的原始文件

安装后建立一个隔离沙箱，daemon 进程（或线程）读写都只落在临时目录里。
假 IMAP/SMTP 通过 monkeypatch ``tools.mail_tools`` 的连接函数实现：邮件从
``mail.json`` 构造为真实 RFC822 报文，发信只落到 ``fake_mail/smtp_sent.jsonl``，
不会访问网络。
"""

from __future__ import annotations

import base64
import contextlib
import email
import email.utils
from email.header import decode_header, make_header
import json
import mimetypes
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

FAKE_MAIL_DIRNAME = "fake_mail"
SMTP_LOG_FILENAME = "smtp_sent.jsonl"
MAIL_FIXTURE_FILENAME = "mail.json"


@dataclass
class BenchSandbox:
    """一个任务实例的隔离目录布局。"""

    root: Path
    workspace: Path
    data_dir: Path
    fixture_dir: Path
    fake_mail_dir: Path
    has_mail: bool = False
    account: dict[str, Any] | None = None


def _copy_tree(source: Path, destination: Path) -> None:
    if not source.is_dir():
        return
    destination.mkdir(parents=True, exist_ok=True)
    for item in sorted(source.rglob("*")):
        relative = item.relative_to(source)
        target = destination / relative
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _default_account(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    account: dict[str, Any] = {
        "name": str(data.get("name") or "bench"),
        "imap_host": str(data.get("imap_host") or "imap.bench.local"),
        "smtp_host": str(data.get("smtp_host") or "smtp.bench.local"),
        "user": str(data.get("user") or "me@example.com"),
        "pass": str(data.get("pass") or data.get("auth_code") or "bench-pass"),
        "ssl": bool(data.get("ssl", True)),
    }
    if data.get("imap_port"):
        account["imap_port"] = int(data["imap_port"])
    if data.get("smtp_port"):
        account["smtp_port"] = int(data["smtp_port"])
    return account


def install_fixtures(fixture_dir: Path, root: Path) -> BenchSandbox:
    """把夹具复制进 ``root``，返回隔离沙箱描述。"""
    fixture_dir = Path(fixture_dir)
    if not fixture_dir.is_dir():
        raise FileNotFoundError(f"夹具目录不存在：{fixture_dir}")
    root = Path(root)
    workspace = root / "workspace"
    data_dir = root / "data"
    fake_mail_dir = root / FAKE_MAIL_DIRNAME
    workspace.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    fake_mail_dir.mkdir(parents=True, exist_ok=True)
    _copy_tree(fixture_dir / "workspace", workspace)
    _copy_tree(fixture_dir / "data_dir", data_dir)

    mail_file = fixture_dir / MAIL_FIXTURE_FILENAME
    account: dict[str, Any] | None = None
    has_mail = mail_file.is_file()
    if has_mail:
        payload = json.loads(mail_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"mail.json 必须是 JSON 对象：{mail_file}")
        account = _default_account(payload.get("account"))
        accounts_file = data_dir / "mail_accounts.json"
        if not accounts_file.exists():
            accounts_file.write_text(
                json.dumps([account], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        attachments_dir = fixture_dir / "attachments"
        if attachments_dir.is_dir():
            _copy_tree(attachments_dir, fake_mail_dir / "attachments")
    return BenchSandbox(
        root=root,
        workspace=workspace,
        data_dir=data_dir,
        fixture_dir=fixture_dir,
        fake_mail_dir=fake_mail_dir,
        has_mail=has_mail,
        account=account,
    )


# ---------------------------------------------------------------------------
# 假邮箱与假 SMTP
# ---------------------------------------------------------------------------
def _decode_utf7(value: str) -> str:
    try:
        from tools.imap_utf7 import decode_utf7

        return decode_utf7(value)
    except Exception:  # noqa: BLE001 - 夹具文件夹名一般是 ASCII
        return value


def _extract_body_text(message: email.message.Message) -> str:
    if message.is_multipart():
        for part in message.walk():
            if part.is_multipart():
                continue
            if part.get_content_disposition() == "attachment":
                continue
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        return ""
    if message.get_content_type() == "text/plain":
        payload = message.get_payload(decode=True)
        if payload is None:
            return str(message.get_payload() or "")
        charset = message.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    return ""


class FakeMailStore:
    """从夹具 ``mail.json`` 构造的可变内存邮箱（按目录分 UID）。"""

    def __init__(self, fixture_dir: Path) -> None:
        self.fixture_dir = Path(fixture_dir)
        self.folders: dict[str, dict[int, dict[str, Any]]] = {}
        self.lock = threading.Lock()
        self._load()

    def _attachment_bytes(self, item: dict[str, Any]) -> bytes:
        if item.get("fixture_path"):
            path = (self.fixture_dir / str(item["fixture_path"])).resolve()
            return path.read_bytes()
        if item.get("content_b64") is not None:
            return base64.b64decode(str(item["content_b64"]))
        if item.get("content") is not None:
            return str(item["content"]).encode("utf-8")
        return b""

    def _build_message(self, item: dict[str, Any], uid: int) -> tuple[bytes, str]:
        message = EmailMessage()
        message["From"] = str(item.get("from") or "sender@bench.local")
        message["To"] = str(item.get("to") or "me@example.com")
        if item.get("cc"):
            message["Cc"] = str(item["cc"])
        message["Subject"] = str(item.get("subject") or "")
        message["Date"] = str(
            item.get("date") or "Mon, 14 Dec 2026 09:00:00 +0800"
        )
        message["Message-ID"] = str(
            item.get("message_id") or f"<bench-{uid}@bench.local>"
        )
        if item.get("in_reply_to"):
            message["In-Reply-To"] = str(item["in_reply_to"])
        body = str(item.get("body") or "")
        message.set_content(body, charset="utf-8")
        for attachment in item.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            filename = str(attachment.get("filename") or "attachment.bin")
            content_type = str(
                attachment.get("content_type")
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            )
            maintype, _, subtype = content_type.partition("/")
            message.add_attachment(
                self._attachment_bytes(attachment),
                maintype=maintype or "application",
                subtype=subtype or "octet-stream",
                filename=filename,
            )
        return message.as_bytes(), body

    def _load(self) -> None:
        mail_file = self.fixture_dir / MAIL_FIXTURE_FILENAME
        payload = json.loads(mail_file.read_text(encoding="utf-8"))
        raw_messages = payload.get("messages")
        folders_payload: dict[str, Any] = {}
        if isinstance(payload.get("folders"), dict):
            for name, items in payload["folders"].items():
                folders_payload[str(name)] = items
        if isinstance(raw_messages, list):
            folders_payload.setdefault("INBOX", raw_messages)
        if not folders_payload:
            folders_payload = {"INBOX": []}
        self.folders = {}
        for folder, items in folders_payload.items():
            bucket: dict[int, dict[str, Any]] = {}
            next_uid = 1
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                uid = int(item.get("uid") or next_uid)
                next_uid = max(next_uid, uid + 1)
                raw, body = self._build_message(item, uid)
                parsed = email.message_from_bytes(raw)
                date_text = str(parsed.get("Date") or "")
                try:
                    date_value = email.utils.parsedate_to_datetime(date_text)
                    date_ts = date_value.timestamp()
                except (TypeError, ValueError, OverflowError):
                    date_ts = 0.0
                bucket[uid] = {
                    "uid": uid,
                    "raw": raw,
                    "flags": set(),
                    "from": str(item.get("from") or parsed.get("From") or ""),
                    "subject": str(
                        item.get("subject") or parsed.get("Subject") or ""
                    ),
                    "date_ts": date_ts,
                    "body": body,
                }
            self.folders[folder] = bucket

    # -- 供 FakeIMAP 读取/修改 --------------------------------------------
    def _folder(self, name: str) -> dict[int, dict[str, Any]]:
        return self.folders.setdefault(name, {})

    def select(self, name: str) -> int:
        with self.lock:
            return len(self._folder(name))

    def search(self, folder: str, criteria: list[str]) -> list[int]:
        with self.lock:
            messages = list(self._folder(folder).values())
        unseen_only = False
        seen_only = False
        filters: list[tuple[str, str]] = []
        tokens: list[str] = []
        for criterion in criteria:
            tokens.extend(re.findall(r'[^\s"]+|"[^"]*"', criterion))
        index = 0
        while index < len(tokens):
            token = tokens[index]
            key = token.upper()
            if key == "CHARSET":
                index += 2
                continue
            if key == "ALL":
                index += 1
                continue
            if key == "UNSEEN":
                unseen_only = True
                index += 1
                continue
            if key == "SEEN":
                seen_only = True
                index += 1
                continue
            if key in {"FROM", "SUBJECT", "TEXT", "BODY", "SINCE", "BEFORE"}:
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                filters.append((key, value))
                index += 2
                continue
            index += 1

        result: list[int] = []
        for message in messages:
            flags = message["flags"]
            if unseen_only and "\\SEEN" in flags:
                continue
            if seen_only and "\\SEEN" not in flags:
                continue
            haystacks = {
                "FROM": message["from"].casefold(),
                "SUBJECT": message["subject"].casefold(),
                "TEXT": (
                    message["from"] + " " + message["subject"] + " " + message["body"]
                ).casefold(),
                "BODY": message["body"].casefold(),
            }
            ok = True
            for key, value in filters:
                if key in ("FROM", "SUBJECT", "TEXT", "BODY"):
                    if value.casefold() not in haystacks[key]:
                        ok = False
                        break
                elif key in ("SINCE", "BEFORE"):
                    try:
                        boundary = datetime.strptime(value, "%d-%b-%Y").date()
                    except ValueError:
                        continue
                    message_date = datetime.fromtimestamp(
                        message["date_ts"]
                    ).date()
                    if key == "SINCE" and message_date < boundary:
                        ok = False
                        break
                    if key == "BEFORE" and message_date >= boundary:
                        ok = False
                        break
            if ok:
                result.append(int(message["uid"]))
        return sorted(result)


class FakeIMAP:
    """实现 mail_tools 用到的最小 IMAP 命令集。"""

    def __init__(self, store: FakeMailStore) -> None:
        self.store = store
        self.selected = "INBOX"

    def login(self, user: str, credential: str) -> tuple[str, list[bytes]]:
        del user, credential
        return ("OK", [b"LOGIN completed"])

    def _simple_command(self, command: str, *args: Any) -> tuple[str, list[bytes]]:
        del args
        if command.upper() == "ID":
            return ("OK", [b"ID completed"])
        return ("OK", [b""])

    def select(self, mailbox: Any, readonly: bool = False) -> tuple[str, list[bytes]]:
        del readonly
        name = mailbox.decode("utf-8", "replace") if isinstance(mailbox, bytes) else str(mailbox)
        self.selected = _decode_utf7(name)
        count = self.store.select(self.selected)
        return ("OK", [str(count).encode("ascii")])

    @staticmethod
    def _uid_from(value: Any) -> int | None:
        text = value.decode("ascii", "ignore") if isinstance(value, bytes) else str(value)
        text = text.strip()
        if not text:
            return None
        try:
            return int(text.split(":")[0])
        except ValueError:
            return None

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        verb = command.upper()
        if verb == "SEARCH":
            criteria: list[str] = []
            for arg in args:
                if arg is None:
                    continue
                if isinstance(arg, bytes):
                    criteria.append(arg.decode("utf-8", "replace"))
                else:
                    criteria.append(str(arg))
            uids = self.store.search(self.selected, criteria)
            payload = " ".join(str(uid) for uid in uids).encode("ascii")
            return ("OK", [payload])
        if verb == "FETCH":
            uid = self._uid_from(args[0]) if args else None
            if uid is None:
                return ("NO", [b"bad uid"])
            with self.store.lock:
                message = self.store._folder(self.selected).get(uid)
            if message is None:
                return ("OK", [])
            raw = message["raw"]
            flags = " ".join(sorted(message["flags"]))
            head = (
                f"1 (UID {uid} FLAGS ({flags}) BODY[] {{{len(raw)}}}"
            ).encode("ascii")
            return ("OK", [(head, raw), b")"])
        if verb == "STORE":
            uid = self._uid_from(args[0]) if args else None
            if uid is None:
                return ("NO", [b"bad uid"])
            operation = str(args[1]).upper() if len(args) > 1 else "+FLAGS"
            flag_text = str(args[2]) if len(args) > 2 else ""
            flags = {
                item.upper()
                for item in re.findall(r"\\[A-Za-z]+", flag_text)
            }
            with self.store.lock:
                message = self.store._folder(self.selected).get(uid)
                if message is None:
                    return ("NO", [b"not found"])
                if operation.startswith("-"):
                    message["flags"] -= flags
                else:
                    message["flags"] |= flags
            return ("OK", [b"STORE completed"])
        if verb == "COPY":
            uid = self._uid_from(args[0]) if args else None
            target = args[1] if len(args) > 1 else "INBOX"
            target_name = _decode_utf7(
                target.decode("utf-8", "replace")
                if isinstance(target, bytes)
                else str(target)
            )
            with self.store.lock:
                message = self.store._folder(self.selected).get(uid) if uid else None
                if message is None:
                    return ("NO", [b"not found"])
                bucket = self.store._folder(target_name)
                new_uid = max(bucket) + 1 if bucket else 1
                copied = dict(message)
                copied["uid"] = new_uid
                copied["flags"] = set(message["flags"])
                bucket[new_uid] = copied
            return ("OK", [b"COPY completed"])
        return ("NO", [f"unsupported uid command {verb}".encode("ascii")])

    def list(self) -> tuple[str, list[bytes]]:
        with self.store.lock:
            names = sorted(self.store.folders)
        lines = [
            f'(\\HasNoChildren) "/" "{name}"'.encode("utf-8") for name in names
        ]
        return ("OK", lines)

    def create(self, mailbox: Any) -> tuple[str, list[bytes]]:
        name = mailbox.decode("utf-8", "replace") if isinstance(mailbox, bytes) else str(mailbox)
        name = _decode_utf7(name)
        with self.store.lock:
            self.store.folders.setdefault(name, {})
        return ("OK", [b"CREATE completed"])

    def expunge(self) -> tuple[str, list[bytes]]:
        with self.store.lock:
            bucket = self.store._folder(self.selected)
            for uid in [
                key for key, value in bucket.items() if "\\DELETED" in value["flags"]
            ]:
                bucket.pop(uid, None)
        return ("OK", [b"EXPUNGE completed"])

    def close(self) -> tuple[str, list[bytes]]:
        return ("BYE", [b"close"])

    def logout(self) -> tuple[str, list[bytes]]:
        return ("BYE", [b"LOGOUT"])

    def shutdown(self) -> None:
        return None


class FakeSMTP:
    """只记录不真正发送的假 SMTP，把每封外发邮件追加到 JSONL。"""

    def __init__(self, log_path: Path, lock: threading.Lock) -> None:
        self.log_path = Path(log_path)
        self.lock = lock

    def login(self, user: str, credential: str) -> tuple[str, bytes]:
        del user, credential
        return ("235", b"authenticated")

    @staticmethod
    def _decode(value: Any) -> str:
        text = str(value or "")
        if not text:
            return ""
        try:
            return str(make_header(decode_header(text)))
        except Exception:  # noqa: BLE001 - 头部损坏时保留原文
            return text

    @classmethod
    def _record(cls, message: Any) -> dict[str, Any]:
        raw = message.as_bytes() if hasattr(message, "as_bytes") else str(message).encode("utf-8")
        parsed = email.message_from_bytes(raw)
        body = _extract_body_text(parsed)
        attachments = [
            str(part.get_filename())
            for part in parsed.walk()
            if part.get_filename()
        ]
        return {
            "to": cls._decode(parsed.get("To")),
            "cc": cls._decode(parsed.get("Cc")),
            "from": cls._decode(parsed.get("From")),
            "subject": cls._decode(parsed.get("Subject")),
            "message_id": str(parsed.get("Message-ID") or ""),
            "in_reply_to": str(parsed.get("In-Reply-To") or ""),
            "references": str(parsed.get("References") or ""),
            "body": body,
            "attachments": attachments,
        }

    def send_message(self, message: Any) -> dict[str, Any]:
        record = self._record(message)
        with self.lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return {}

    def quit(self) -> tuple[str, list[bytes]]:
        return ("221", [b"bye"])

    def close(self) -> None:
        return None


@contextlib.contextmanager
def fake_mail_context(sandbox: BenchSandbox):
    """在 ``with`` 期间把 mail_tools 的连接替换为夹具驱动的假实现。"""
    if not sandbox.has_mail:
        yield None
        return
    from unittest import mock

    import sys

    cli_root = Path(__file__).resolve().parents[1] / "cli"
    if str(cli_root) not in sys.path:
        sys.path.insert(0, str(cli_root))
    from tools import mail_tools  # noqa: PLC0415

    store = FakeMailStore(sandbox.fixture_dir)
    lock = threading.Lock()
    log_path = sandbox.fake_mail_dir / SMTP_LOG_FILENAME

    def _open_imap(_account: dict[str, Any]) -> FakeIMAP:
        return FakeIMAP(store)

    def _open_smtp(_account: dict[str, Any]) -> FakeSMTP:
        return FakeSMTP(log_path, lock)

    with (
        mock.patch.object(mail_tools, "_open_imap", side_effect=_open_imap),
        mock.patch.object(mail_tools, "_open_smtp", side_effect=_open_smtp),
    ):
        yield store
