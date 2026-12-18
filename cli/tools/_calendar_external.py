"""M7：外部 ICS 日历同步与邮件邀请接受（calendar_tools 拆分）。"""
from __future__ import annotations

import email
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from agent import config as agent_config
from agent.memory.paths import now_iso

from . import fail, ok, validate_params
from ._calendar_ics import (
    _parse_ics_datetime,
    _parse_ics_events,
    _unescape_ics_text,
)
from ._calendar_store import (
    _coerce_int,
    _event_brief,
    _iso,
    _load_events,
    _next_id,
    _save_events,
    _save_external_events,
)

logger = logging.getLogger("tools.calendar_tools")


# ---------------------------------------------------------------------------
# M7：外部 ICS 日历同步 / 接受邮件邀请
# ---------------------------------------------------------------------------
EXTERNAL_FETCH_TIMEOUT = 10.0


def _fetch_ics_url(url: str, timeout: float = EXTERNAL_FETCH_TIMEOUT) -> str:
    """拉取一个 ICS 订阅地址的文本（测试可替换本函数）。

    出站走 httpx 并复用 ``web_tools._client_options``（``trust_env=False``，
    仅显式 ``OUTBOUND_PROXY`` 生效）；请求前逐跳经 ``outbound_policy`` 校验，
    拒绝本机/回环/私网地址。
    """
    from . import web_tools

    _status, body = web_tools._validated_get_bytes(
        url, timeout, headers={"User-Agent": "personal-agent/1.0"}
    )
    return body.decode("utf-8-sig", errors="replace")


def _ics_item_to_event(item: dict[str, Any]) -> dict[str, Any] | None:
    """把一个 ICS VEVENT 原始属性转成日历事件字段（不含 id）。"""
    start_entry = item.get("DTSTART")
    if start_entry is None:
        return None
    parsed_start = _parse_ics_datetime(start_entry[1], start_entry[0])
    if parsed_start is None:
        return None
    start_dt, all_day = parsed_start
    uid_value = ""
    if "UID" in item:
        uid_value = _unescape_ics_text(item["UID"][1]).strip()

    end_dt: datetime | None = None
    if "DTEND" in item:
        parsed_end = _parse_ics_datetime(item["DTEND"][1], item["DTEND"][0])
        if parsed_end is not None:
            end_dt, end_all_day = parsed_end
            if end_all_day:
                end_dt = end_dt - timedelta(seconds=1)
            if not all_day and end_all_day:
                end_dt = start_dt + timedelta(hours=1)
    if end_dt is None or end_dt < start_dt:
        if all_day:
            end_dt = start_dt.replace(hour=23, minute=59, second=59)
        else:
            end_dt = start_dt + timedelta(hours=1)

    title = "（无标题）"
    if "SUMMARY" in item:
        title = _unescape_ics_text(item["SUMMARY"][1]).strip() or title
    location = ""
    if "LOCATION" in item:
        location = _unescape_ics_text(item["LOCATION"][1]).strip()
    rrule = ""
    if "RRULE" in item:
        rrule = _unescape_ics_text(item["RRULE"][1]).strip()
        if rrule.upper().startswith("RRULE:"):
            rrule = rrule[6:].strip()
    return {
        "title": title,
        "start": _iso(start_dt),
        "end": _iso(end_dt),
        "all_day": all_day,
        "location": location,
        "note": "",
        "rrule": rrule,
        "uid": uid_value,
        "created_at": now_iso(),
        "reminded": False,
    }


def _parse_ics_to_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in _parse_ics_events(text):
        converted = _ics_item_to_event(item)
        if converted is not None:
            events.append(converted)
    return events


def calendar_sync_external(
    urls: list[str] | tuple[str, ...] | None = None,
    *,
    data_dir: str | Path | None = None,
) -> dict:
    """拉取外部 ICS URL，按 UID 去重写入 ``external_events.json``（只读视图）。"""
    if urls is None:
        urls = list(agent_config.get_calendar_ics_urls())
    cleaned = [str(url).strip() for url in urls if str(url).strip()]
    if not cleaned:
        return ok(
            {"urls": [], "count": 0, "skipped": 0, "errors": []},
            "未配置外部日历 ICS 地址",
        )

    merged: list[dict[str, Any]] = []
    seen_uids: set[str] = set()
    skipped = 0
    errors: list[str] = []
    fetched = 0
    for url in cleaned:
        try:
            text = _fetch_ics_url(url)
        except Exception as exc:  # noqa: BLE001 - 单个订阅失败不影响其它订阅
            logger.warning("拉取外部日历失败（%s）：%s", url, exc)
            errors.append(f"{url}: {exc}")
            continue
        fetched += 1
        for event in _parse_ics_to_events(text):
            uid_value = str(event.get("uid") or "").strip()
            if uid_value:
                if uid_value in seen_uids:
                    skipped += 1
                    continue
                seen_uids.add(uid_value)
            stored = dict(event)
            stored["id"] = f"ext_{len(merged) + 1:03d}"
            stored["source"] = "external"
            stored["ics_url"] = url
            merged.append(stored)

    if fetched == 0:
        return fail("外部日历同步失败：" + "；".join(errors))

    _save_external_events(merged, cleaned, root=data_dir)
    return ok(
        {
            "urls": cleaned,
            "count": len(merged),
            "skipped": skipped,
            "errors": errors,
        },
        f"已同步 {len(merged)} 个外部事件（跳过重复 {skipped} 个）",
    )


def _extract_ics_attachment_text(message: email.message.Message) -> str | None:
    """从邮件中找出 text/calendar（或 .ics）附件并解码为文本。"""
    for part in message.walk():
        if part.is_multipart():
            continue
        content_type = (part.get_content_type() or "").lower()
        filename = str(part.get_filename() or "").lower()
        if content_type != "text/calendar" and not filename.endswith(".ics"):
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            charset = part.get_content_charset() or "utf-8"
            try:
                return bytes(payload).decode(charset, errors="replace")
            except LookupError:
                return bytes(payload).decode("utf-8", errors="replace")
        raw = part.get_payload()
        if isinstance(raw, str):
            return raw
    return None


def calendar_accept_invite(params: dict) -> dict:
    """接受邮件中的日历邀请：取 text/calendar 附件解析后写入 calendar.json。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    uid = _coerce_int(checked.get("uid"), -1)
    if uid <= 0:
        return fail("uid 必须是正整数")

    from . import mail_tools

    account, account_error = mail_tools._resolve_account(checked)
    if account_error is not None or account is None:
        return account_error or fail("邮箱账号无效")
    folder, folder_error = mail_tools._normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")

    conn = None
    try:
        conn = mail_tools._open_imap(account)
        mail_tools._imap_login(conn, account)
        mail_tools._open_inbox(conn, folder)
        raw, _flags = mail_tools._fetch_raw(conn, uid)
        if not raw:
            return fail(f"未找到 uid={uid} 的邮件")
        message = email.message_from_bytes(raw)
        ics_text = _extract_ics_attachment_text(message)
        if ics_text is None:
            return fail("邮件中没有 text/calendar 邀请附件")
        parsed = _parse_ics_to_events(ics_text)
        if not parsed:
            return fail("ICS 邀请中没有可导入的日程")

        events = _load_events()
        existing_uids = {
            str(item.get("uid") or "").strip()
            for item in events
            if isinstance(item, dict) and str(item.get("uid") or "").strip()
        }
        imported: list[dict[str, Any]] = []
        skipped = 0
        for event in parsed:
            uid_value = str(event.get("uid") or "").strip()
            if uid_value and uid_value in existing_uids:
                skipped += 1
                continue
            stored = dict(event)
            stored["id"] = _next_id(events)
            events.append(stored)
            imported.append(stored)
            if uid_value:
                existing_uids.add(uid_value)
        if imported:
            _save_events(events)
        return ok(
            {
                "uid": uid,
                "imported": len(imported),
                "skipped": skipped,
                "count": len(imported),
                "events": [_event_brief(item) for item in imported],
            },
            f"已接受邀请：导入 {len(imported)} 个日程"
            + (f"（跳过 {skipped} 个重复）" if skipped else ""),
        )
    except Exception as exc:  # noqa: BLE001
        reason = mail_tools._sanitize_error(exc, account)
        return fail(f"接受日历邀请失败：{reason}")
    finally:
        if conn is not None:
            mail_tools._close_imap(conn)
