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


MAX_INVITE_EVENTS = 50


class InviteReadError(RuntimeError):
    """读取/解析日历邀请失败（停放与实时预览共用）。"""


def _normalize_invite_event(event: dict[str, Any]) -> dict[str, Any]:
    """只保留事件内容字段；created_at / reminded / id 写入日历时再补。"""
    return {
        "uid": str(event.get("uid") or ""),
        "title": str(event.get("title") or ""),
        "start": str(event.get("start") or ""),
        "end": str(event.get("end") or ""),
        "all_day": bool(event.get("all_day", False)),
        "location": str(event.get("location") or ""),
        "rrule": str(event.get("rrule") or ""),
        "note": str(event.get("note") or ""),
    }


def _extract_organizer(ics_text: str) -> str:
    """从 ICS 的 ORGANIZER 属性读组织者（只用于预览，不写 calendar.json）。"""
    for item in _parse_ics_events(ics_text):
        entry = item.get("ORGANIZER")
        if not entry:
            continue
        value = _unescape_ics_text(entry[1]).strip()
        if value.lower().startswith("mailto:"):
            value = value[7:].strip()
        if value:
            return value
    return ""


def read_invite_snapshot(params: dict) -> dict[str, Any]:
    """只读地取信并解析 ICS，返回 ``{events, organizer, source}``。

    不写任何文件/日历。失败抛 :class:`InviteReadError`（取信或解析失败、
    邮件里没有邀请、事件超过 50 个）。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        raise InviteReadError(error or "params 必须是 dict 类型")
    uid = _coerce_int(checked.get("uid"), -1)
    if uid <= 0:
        raise InviteReadError("uid 必须是正整数")

    from . import mail_tools

    account, account_error = mail_tools._resolve_account(checked)
    if account_error is not None or account is None:
        message = ""
        if isinstance(account_error, dict):
            message = str(account_error.get("message") or "")
        raise InviteReadError(message or "邮箱账号无效")
    folder, folder_error = mail_tools._normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        raise InviteReadError(folder_error or "folder 无效")

    conn = None
    try:
        conn = mail_tools._open_imap(account)
        mail_tools._imap_login(conn, account)
        mail_tools._open_inbox(conn, folder)
        raw, _flags = mail_tools._fetch_raw(conn, uid)
        if not raw:
            raise InviteReadError(f"未找到 uid={uid} 的邮件")
        message = email.message_from_bytes(raw)
        ics_text = _extract_ics_attachment_text(message)
        if ics_text is None:
            raise InviteReadError("邮件中没有 text/calendar 邀请附件")
        parsed = _parse_ics_to_events(ics_text)
        if not parsed:
            raise InviteReadError("ICS 邀请中没有可导入的日程")
        if len(parsed) > MAX_INVITE_EVENTS:
            raise InviteReadError(
                f"邀请中的日程超过 {MAX_INVITE_EVENTS} 个，未导入"
            )
        events = [_normalize_invite_event(item) for item in parsed]
        organizer = _extract_organizer(ics_text)
        sender = mail_tools._decode_header_value(message.get("From"))
        subject = mail_tools._decode_header_value(message.get("Subject"))
        return {
            "events": events,
            "organizer": organizer,
            "source": {
                "account": str(account.get("name") or ""),
                "uid": uid,
                "folder": folder,
                "from": sender,
                "subject": subject,
            },
        }
    except InviteReadError:
        raise
    except Exception as exc:  # noqa: BLE001
        reason = mail_tools._sanitize_error(exc, account)
        raise InviteReadError(f"接受日历邀请失败：{reason}") from exc
    finally:
        if conn is not None:
            mail_tools._close_imap(conn)


def apply_invite_events(events: list[dict[str, Any]], *, uid: int) -> dict:
    """把规范化事件写入 calendar.json（按 UID 去重，补 created_at/reminded/id）。"""
    stored_events = _load_events()
    existing_uids = {
        str(item.get("uid") or "").strip()
        for item in stored_events
        if isinstance(item, dict) and str(item.get("uid") or "").strip()
    }
    imported: list[dict[str, Any]] = []
    skipped = 0
    for raw_event in events:
        if not isinstance(raw_event, dict):
            continue
        event = _normalize_invite_event(raw_event)
        uid_value = str(event.get("uid") or "").strip()
        if uid_value and uid_value in existing_uids:
            skipped += 1
            continue
        stored = {
            "id": _next_id(stored_events),
            "title": event["title"] or "（无标题）",
            "start": event["start"],
            "end": event["end"],
            "all_day": bool(event["all_day"]),
            "location": event["location"],
            "note": event["note"],
            "rrule": event["rrule"],
            "uid": uid_value,
            "created_at": now_iso(),
            "reminded": False,
        }
        stored_events.append(stored)
        imported.append(stored)
        if uid_value:
            existing_uids.add(uid_value)
    if imported:
        _save_events(stored_events)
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


def calendar_accept_invite(params: dict) -> dict:
    """接受邮件中的日历邀请：取 text/calendar 附件解析后写入 calendar.json。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    uid = _coerce_int(checked.get("uid"), -1)
    if uid <= 0:
        return fail("uid 必须是正整数")

    from . import registry

    approved = registry.is_tool_call_approved("calendar_accept_invite")
    token = (
        registry.approval_token_for("calendar_accept_invite") if approved else None
    )
    if approved and not token:
        return fail(
            "缺少审批令牌：邀请未经可核对的预览，本次拒绝执行",
            {"error_code": "approval_binding_missing", "side_effect_state": "none"},
        )

    try:
        snapshot = read_invite_snapshot(checked)
    except InviteReadError as exc:
        if approved:
            from . import _calendar_approval

            _calendar_approval.discard_invite_binding(token)
        data = {"side_effect_state": "none"} if approved else None
        return fail(str(exc), data)

    if approved:
        from . import _calendar_approval

        matched, binding_error = _calendar_approval.take_invite_binding(
            token, snapshot.get("events")
        )
        if not matched:
            if binding_error == "approval_snapshot_changed":
                message = (
                    "邀请内容在批准后发生变化，本次拒绝写入；请重新预览并再次审批"
                )
            else:
                message = (
                    "缺少与本次邀请匹配的审批令牌（未生成预览、已过期或已使用），"
                    "本次拒绝写入；请重新预览并再次审批"
                )
            return fail(
                message,
                {
                    "error_code": binding_error or "approval_binding_missing",
                    "side_effect_state": "none",
                },
            )

    try:
        return apply_invite_events(snapshot["events"], uid=uid)
    except Exception as exc:  # noqa: BLE001
        if approved:
            from . import _calendar_approval

            _calendar_approval.discard_invite_binding(token)
        return fail(f"接受日历邀请失败：{exc}")
