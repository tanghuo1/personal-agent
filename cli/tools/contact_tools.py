"""M8 联系人：events.db 的 contacts 表与查询/自动收集。"""

from __future__ import annotations

import email.header
import logging
import sqlite3
import time
from email.utils import getaddresses
from typing import Any

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

CONTACTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS contacts (
    name TEXT,
    email TEXT UNIQUE,
    last_contacted REAL,
    count INTEGER,
    sent_count INTEGER NOT NULL DEFAULT 0
)
"""


def _contacts_db_path():
    from daemon.schedule import default_db_path

    return default_db_path()


def _connect() -> sqlite3.Connection:
    path = _contacts_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute(CONTACTS_TABLE_SQL)
    _migrate_schema(conn)
    return conn


def _sent_counts_from_log() -> dict[str, int]:
    """统计 mail_sent.jsonl 中每个地址出现过的次数（规范化后）。"""
    from .mail_contacts import load_sent_log

    counts: dict[str, int] = {}
    for entry in load_sent_log():
        recipients = entry.get("to")
        if not isinstance(recipients, (list, tuple)):
            continue
        for item in recipients:
            address = _normalize_email(item) if isinstance(item, str) else ""
            if address:
                counts[address] = counts.get(address, 0) + 1
    return counts


def _backup_before_migration() -> None:
    """迁移前用 daemon/backups.py 的现有逻辑备份数据目录（失败只记日志）。"""
    try:
        from agent.memory.paths import data_dir
        from daemon.backups import create_daily_backup

        create_daily_backup(data_dir())
    except Exception as exc:  # noqa: BLE001 - 备份失败不阻止迁移
        logger.warning("迁移前备份失败（已忽略）：%s", exc)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """R2：老库 contacts 表补 sent_count 列，并从 mail_sent.jsonl 回填。

    幂等：列已存在时什么都不做；只有确实缺列时才先备份再 ALTER + 回填。
    """
    columns = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(contacts)").fetchall()
    }
    if "sent_count" in columns:
        return
    _backup_before_migration()
    with conn:
        conn.execute(
            "ALTER TABLE contacts ADD COLUMN sent_count INTEGER NOT NULL DEFAULT 0"
        )
        counts = _sent_counts_from_log()
        now = time.time()
        for address, sent_total in counts.items():
            row = conn.execute(
                "SELECT count FROM contacts WHERE email = ?", (address,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO contacts"
                    "(name, email, last_contacted, count, sent_count) "
                    "VALUES(?, ?, ?, ?, ?)",
                    ("", address, now, sent_total, sent_total),
                )
            else:
                existing_count = int(row[0] or 0)
                conn.execute(
                    "UPDATE contacts SET sent_count = ? "
                    "WHERE email = ?",
                    (sent_total, address),
                )
                if existing_count <= 0:
                    conn.execute(
                        "UPDATE contacts SET count = ? WHERE email = ?",
                        (max(1, sent_total), address),
                    )


def _normalize_email(email: str) -> str:
    value = str(email or "").strip().lower()
    if "@" not in value:
        return ""
    local, _, domain = value.rpartition("@")
    if not local or not domain or " " in value:
        return ""
    return value


def upsert_contact(
    name: str,
    email: str,
    *,
    increment: bool = True,
    contacted_at: float | None = None,
    sent: bool = False,
) -> bool:
    """插入或更新联系人：默认 count+1 并刷新 last_contacted。

    ``sent=True`` 仅由 ``record_sent()`` 传入：真正发出后 ``sent_count +1``；
    从来信头部收集的联系人只增加 ``count``，不进入收件人地址簿。
    """
    address = _normalize_email(email)
    if not address:
        return False
    clean_name = str(name or "").strip()
    now = float(contacted_at) if contacted_at is not None else time.time()
    conn = None
    try:
        conn = _connect()
        with conn:
            row = conn.execute(
                "SELECT name, count FROM contacts WHERE email = ?", (address,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO contacts"
                    "(name, email, last_contacted, count, sent_count) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (clean_name, address, now, 1, 1 if sent else 0),
                )
                return True
            existing_name = str(row[0] or "")
            existing_count = int(row[1] or 0)
            new_name = clean_name or existing_name
            if increment:
                conn.execute(
                    "UPDATE contacts SET name = ?, last_contacted = ?, count = ?, "
                    "sent_count = sent_count + ? WHERE email = ?",
                    (
                        new_name,
                        now,
                        max(1, existing_count) + 1,
                        1 if sent else 0,
                        address,
                    ),
                )
            elif clean_name:
                conn.execute(
                    "UPDATE contacts SET name = ? WHERE email = ?",
                    (new_name, address),
                )
        return True
    except Exception as exc:  # noqa: BLE001 - 联系人失败不应影响邮件主流程
        logger.warning("更新联系人失败（%s）：%s", address, exc)
        return False
    finally:
        if conn is not None:
            conn.close()


def set_contact_name(email: str, name: str) -> bool:
    """只更新已有联系人的显示名（不增加 count）。"""
    return upsert_contact(name, email, increment=False)


def _decode_header_text(value: Any) -> str:
    raw = str(value or "")
    try:
        parts = email.header.decode_header(raw)
    except Exception:  # noqa: BLE001 - 畸形头按原文处理
        return raw.strip()
    chunks: list[str] = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded = False
            for candidate in (charset, "utf-8", "gb18030"):
                if not candidate:
                    continue
                try:
                    chunks.append(part.decode(candidate, errors="replace"))
                    decoded = True
                    break
                except (LookupError, UnicodeError):
                    continue
            if not decoded:
                chunks.append(part.decode("utf-8", errors="replace"))
        else:
            chunks.append(str(part))
    return "".join(chunks).strip()


def record_header(value: Any) -> int:
    """从邮件地址头（From / To 等）提取名字+邮箱并 upsert；返回成功条数。"""
    if isinstance(value, (list, tuple)):
        raw = ", ".join(str(item) for item in value if item)
    else:
        raw = str(value or "")
    if not raw.strip():
        return 0
    decoded = _decode_header_text(raw)
    recorded = 0
    for name, address in getaddresses([decoded]):
        clean_email = _normalize_email(address)
        if not clean_email:
            continue
        if upsert_contact(name, clean_email):
            recorded += 1
    return recorded


def record_message_contacts(message: Any) -> int:
    """从已解析邮件的 From / To 头部收集联系人。"""
    recorded = 0
    for header in ("From", "To"):
        value = message.get(header) if hasattr(message, "get") else None
        if value:
            recorded += record_header(value)
    return recorded


def known_contact_emails() -> set[str]:
    """返回「我发过的」收件人邮箱（sent_count > 0，供 S3 地址簿使用）。"""
    conn = None
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT email FROM contacts WHERE sent_count > 0"
        ).fetchall()
        return {
            str(row[0]).strip().lower()
            for row in rows
            if isinstance(row[0], str) and str(row[0]).strip()
        }
    except Exception as exc:  # noqa: BLE001 - 地址簿不可读按空集合处理
        logger.warning("读取联系人表失败，按空地址簿处理：%s", exc)
        return set()
    finally:
        if conn is not None:
            conn.close()


def lookup_contacts(name: str) -> list[dict[str, Any]]:
    """按名字模糊查询联系人，精确同名优先，其次按联系次数/最近时间排序。"""
    query = str(name or "").strip().lower()
    if not query:
        return []
    conn = None
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT name, email, last_contacted, count, sent_count FROM contacts"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询联系人失败：%s", exc)
        return []
    finally:
        if conn is not None:
            conn.close()

    exact: list[dict[str, Any]] = []
    fuzzy: list[dict[str, Any]] = []
    for row in rows:
        contact_name = str(row[0] or "").strip()
        address = str(row[1] or "").strip()
        lower_name = contact_name.lower()
        candidate = {
            "name": contact_name,
            "email": address,
            "last_contacted": float(row[2] or 0.0),
            "count": int(row[3] or 0),
            "sent_count": int(row[4] or 0),
        }
        if lower_name == query:
            exact.append(candidate)
        elif query in lower_name or address.lower() == query:
            fuzzy.append(candidate)
    fuzzy.sort(
        key=lambda item: (
            -int(item["count"]),
            -float(item["last_contacted"] or 0.0),
            str(item["name"]),
        )
    )
    return exact + fuzzy


def contact_lookup(name: Any) -> dict:
    """按名字模糊查联系人，返回候选列表（工具接口，也接受字符串）。"""
    if isinstance(name, dict):
        checked, error = validate_params(name)
        if error or checked is None:
            return fail(error or "params 必须是 dict 类型")
        raw_query = checked.get("name")
    else:
        raw_query = name
    if not isinstance(raw_query, str) or not raw_query.strip():
        return fail("name 必须是非空字符串")
    query = raw_query.strip()
    candidates = lookup_contacts(query)
    message = (
        f"找到 {len(candidates)} 个候选联系人"
        if candidates
        else "未找到匹配的联系人"
    )
    return ok(
        {"query": query, "candidates": candidates, "count": len(candidates)},
        message,
    )


__all__ = [
    "CONTACTS_TABLE_SQL",
    "contact_lookup",
    "known_contact_emails",
    "lookup_contacts",
    "record_header",
    "record_message_contacts",
    "set_contact_name",
    "upsert_contact",
]
