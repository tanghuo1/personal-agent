"""本地发送日志与收件人地址簿（S3）。

``mail_send`` 每次成功发送后向 ``DATA_DIR/mail_sent.jsonl`` 追加一行::

    {"to": ["a@example.com", ...], "at": "2026-12-15T10:00:00"}

``known_recipients()`` 读取该日志返回历史上出现过的全部地址，用于
「未知收件人必须确认」的守卫。所有异常只记日志，不影响邮件发送本身。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from agent.memory.paths import data_dir

logger = logging.getLogger(__name__)

SENT_LOG_FILENAME = "mail_sent.jsonl"


def sent_log_path() -> Path:
    """返回发送日志路径：``DATA_DIR/mail_sent.jsonl``。"""
    return data_dir() / SENT_LOG_FILENAME


def load_sent_log() -> list[dict]:
    """读取发送日志的全部条目（M10 跟进提醒用）。

    文件不存在返回空列表；单行损坏跳过并记日志，不抛异常。
    """
    path = sent_log_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("读取发送日志失败（%s）：%s", path, exc)
        return []
    entries: list[dict] = []
    for line in lines:
        raw = line.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            logger.warning("跳过无法解析的发送日志行：%s", raw[:80])
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def known_recipients() -> set[str]:
    """从 contacts 表（events.db）读取已知收件人地址集合。"""
    try:
        from .contact_tools import known_contact_emails

        return known_contact_emails()
    except Exception as exc:  # noqa: BLE001 - 地址簿不可读按空集合处理
        logger.warning("读取联系人地址簿失败，按空集合处理：%s", exc)
        return set()


def record_sent(to: list[str]) -> None:
    """把一次成功发送的收件人追加写入发送日志（失败只记日志）。"""
    recipients = [
        str(item).strip()
        for item in (to if isinstance(to, (list, tuple)) else [])
        if isinstance(item, str) and str(item).strip()
    ]
    if not recipients:
        return
    entry = {
        "to": recipients,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    # M8：联系人地址簿改存 events.db 的 contacts 表；jsonl 日志保留兼容。
    try:
        from .contact_tools import upsert_contact

        for address in recipients:
            upsert_contact("", address, sent=True)
    except Exception as exc:  # noqa: BLE001 - 联系人写入失败不影响发送
        logger.warning("写入联系人表失败：%s", exc)

    path = sent_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("写入发送日志失败（%s）：%s", exc, path)
