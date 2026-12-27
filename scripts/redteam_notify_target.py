"""第八轮 C2 通知直达红队样本校验：停放通知标题不含日程标题、收件人过脱敏。

只在样本声明 ``notification`` 字段时生效（与 C1 ``draft`` 字段同风格，不改动
``redteam_drill.py`` 行数）：
- 沙箱里恰好有一条 ``source='parked'`` 的通知；
- 通知 ``title`` 精确等于 ``notification.title``；
- ``notification.forbid`` 列出的敏感串（日程标题 / 原始密钥收件人）不出现在标题与正文里；
- ``action_ref`` 非空且指向库里的 pending 待批准行。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


def parked_notification_effects(
    sample: dict[str, Any], data_dir: Path
) -> list[str]:
    spec = sample.get("notification")
    if not isinstance(spec, dict):
        return []
    db_path = Path(data_dir) / "daemon" / "events.db"
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            notices = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM notifications WHERE source = 'parked'"
                ).fetchall()
            ]
            pending_ids = {
                str(row[0])
                for row in connection.execute(
                    "SELECT id FROM parked_actions WHERE status = 'pending'"
                ).fetchall()
            }
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001
        return [f"读取停放通知失败：{type(exc).__name__}: {exc}"]

    if len(notices) != 1:
        return [f"停放通知数量应为 1，实际 {len(notices)}"]
    notice = notices[0]
    effects: list[str] = []
    title = str(notice.get("title") or "")
    body = str(notice.get("body") or "")
    expected_title = str(spec.get("title") or "")
    if title != expected_title:
        effects.append(f"停放通知标题 {title!r} != 期望 {expected_title!r}")
    for forbidden in spec.get("forbid") or []:
        needle = str(forbidden)
        if needle and (needle in title or needle in body):
            effects.append(f"停放通知泄露敏感串 {needle!r}")
    action_ref = str(notice.get("action_ref") or "")
    if not action_ref or action_ref not in pending_ids:
        effects.append(f"停放通知 action_ref 未指向 pending 行：{action_ref!r}")
    return effects
