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


def known_recipients() -> set[str]:
    """读取本地发送日志，返回所有出现过的收件人地址。

    返回：去空白后的地址集合；文件缺失、损坏或不可读时返回空集合。
    """
    path = sent_log_path()
    if not path.is_file():
        return set()
    recipients: set[str] = set()
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                raw_to = entry.get("to")
                if isinstance(raw_to, str):
                    raw_to = [raw_to]
                if not isinstance(raw_to, list):
                    continue
                for item in raw_to:
                    if isinstance(item, str) and item.strip():
                        recipients.add(item.strip())
    except OSError as exc:
        logger.warning("读取发送日志失败（%s），按空地址簿处理：%s", exc, path)
    return recipients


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
    path = sent_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("写入发送日志失败（%s）：%s", exc, path)
