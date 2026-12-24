"""C1：审批卡片的规范化只读预览。

为 ``write_file`` / ``edit_file`` / ``mail_send`` / ``run_shell`` /
``schedule_create`` / ``mail_save_attachment`` 生成审批请求里的 ``preview``。
预览只读取配置/地址簿/目标是否存在，绝不写盘、不联网、不改状态；所有
文本字段都先经 :func:`agent.logging_setup.redact_text` 脱敏。
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any

PREVIEW_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "mail_send",
        "run_shell",
        "schedule_create",
        "mail_save_attachment",
        "calendar_add",
        "calendar_accept_invite",
    }
)

PERSIST_WARNING = "这个文件会改变 agent 以后的行为，或在 git、编辑器等操作时执行命令"

WRITE_PREVIEW_MAX_LINES = 40
MAIL_BODY_PREVIEW_CHARS = 300
MAIL_HTML_PREVIEW_CHARS = 300
MAIL_PREVIEW_VERSION = 3
EDIT_DIFF_MAX_CELLS = 4_000_000

_WEEKDAY_LABELS = {
    "0": "日",
    "7": "日",
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
}


def _redact(value: Any) -> str:
    """把文本交给全局脱敏规则；非字符串按空串处理。"""
    if not isinstance(value, str) or not value:
        return ""
    try:
        from agent.logging_setup import redact_text

        return redact_text(value)
    except Exception:  # noqa: BLE001 - 脱敏不可用时不影响审批预览
        return value


def _persist_for(name: str, params: dict[str, Any]) -> bool:
    """按注册表能力判定这次调用是否命中 persist（A2 的同一套判定）。"""
    try:
        from . import registry

        spec = registry.TOOL_REGISTRY.get(name)
        if spec is None:
            return False
        return "persist" in registry.effective_capabilities(spec, params)
    except Exception:  # noqa: BLE001 - 判定失败按未命中处理
        return False


def _relative_workspace_path(raw_path: Any) -> str:
    """把路径显示为相对真实工作区的 posix 路径；无法解析时回退原文。"""
    raw = raw_path.strip() if isinstance(raw_path, str) else ""
    if not raw:
        return ""
    try:
        from .file_tools import _relative, _resolve_in_root

        target, error = _resolve_in_root(raw)
        if target is not None and not error:
            return _relative(target)
    except Exception:  # noqa: BLE001 - 路径解析失败按原文显示
        pass
    return raw


def _split_lines(text: str) -> list[str]:
    """按前端 diff 预览的同一口径切行：结尾换行不产生多余空行。"""
    if text == "":
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _diff_rows(old_text: str, new_text: str) -> list[dict[str, str]]:
    """old/new 文本 → 逐行 diff 行（context/remove/add），与前端本地 diff 同形。"""
    old_lines = _split_lines(old_text)
    new_lines = _split_lines(new_text)
    rows: list[dict[str, str]] = []
    if len(old_lines) * len(new_lines) > EDIT_DIFF_MAX_CELLS:
        for line in old_lines:
            rows.append({"kind": "remove", "text": line})
        for line in new_lines:
            rows.append({"kind": "add", "text": line})
    else:
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for line in old_lines[i1:i2]:
                    rows.append({"kind": "context", "text": line})
            elif tag == "delete":
                for line in old_lines[i1:i2]:
                    rows.append({"kind": "remove", "text": line})
            elif tag == "insert":
                for line in new_lines[j1:j2]:
                    rows.append({"kind": "add", "text": line})
            else:  # replace：先删后增
                for line in old_lines[i1:i2]:
                    rows.append({"kind": "remove", "text": line})
                for line in new_lines[j1:j2]:
                    rows.append({"kind": "add", "text": line})
    return [
        {"kind": row["kind"], "text": _redact(row["text"])}
        for row in rows
    ]


def _write_file_preview(params: dict[str, Any]) -> dict[str, Any]:
    raw_path = params.get("path")
    content = params.get("content")
    if not isinstance(content, str):
        content = ""
    raw_path_text = raw_path.strip() if isinstance(raw_path, str) else ""
    relative = _relative_workspace_path(raw_path_text)
    exists = False
    if raw_path_text:
        try:
            from .file_tools import _resolve_in_root

            target, error = _resolve_in_root(raw_path_text)
            exists = bool(
                target is not None and not error and target.exists()
            )
        except Exception:  # noqa: BLE001 - 存在性判定失败按新建处理
            exists = False
    all_lines = content.splitlines()
    preview_lines = [_redact(line) for line in all_lines[:WRITE_PREVIEW_MAX_LINES]]
    return {
        "kind": "write_file",
        "path": _redact(relative),
        "action": "overwrite" if exists else "create",
        "exists": exists,
        "bytes": len(content.encode("utf-8")),
        "lines": preview_lines,
        "lineCount": len(all_lines),
        "truncated": len(all_lines) > WRITE_PREVIEW_MAX_LINES,
        "persist": _persist_for("write_file", params),
    }


def _edit_file_preview(params: dict[str, Any]) -> dict[str, Any]:
    raw_path = params.get("path")
    old_text = params.get("old")
    new_text = params.get("new")
    if not isinstance(old_text, str):
        old_text = ""
    if not isinstance(new_text, str):
        new_text = ""
    rows = _diff_rows(old_text, new_text)
    return {
        "kind": "edit_file",
        "path": _redact(_relative_workspace_path(raw_path)),
        "additions": sum(1 for row in rows if row["kind"] == "add"),
        "deletions": sum(1 for row in rows if row["kind"] == "remove"),
        "diffRows": rows,
        "persist": _persist_for("edit_file", params),
    }


def _raw_recipient_entries(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _normalize_ws(text: str) -> str:
    """比较 HTML 转文字与纯文本正文时压缩空白，避免排版差异误报不一致。"""
    return re.sub(r"\s+", " ", text or "").strip()


def _resolve_mail_preview_context(
    params: dict[str, Any],
) -> tuple[str, list[str], list[str]]:
    """实时审批卡片的账户与收件人解析（失败时退回原始参数，不抛异常）。"""
    account_name = ""
    try:
        from ._mail_core import _resolve_account

        account, error = _resolve_account(params)
        if account is not None and error is None:
            account_name = str(account.get("name") or "")
        else:
            raw_account = params.get("account")
            account_name = raw_account.strip() if isinstance(raw_account, str) else ""
    except Exception:  # noqa: BLE001 - 账号解析失败不影响预览生成
        raw_account = params.get("account")
        account_name = raw_account.strip() if isinstance(raw_account, str) else ""

    recipients: list[str] = []
    resolved_from: list[str] = []
    try:
        from ._mail_send import _resolve_recipients

        recipients, contacts, error = _resolve_recipients(params.get("to"))
        if error is not None:
            raise ValueError("resolve failed")
        raw_entries = _raw_recipient_entries(params.get("to"))
        for index, entry in enumerate(raw_entries):
            if "@" in entry:
                resolved_from.append("")
            elif index < len(contacts):
                resolved_from.append(str(contacts[index][0] or "").strip() or entry)
            else:
                resolved_from.append(entry)
    except Exception:  # noqa: BLE001 - 解析失败退回旧的收件人展示
        from ._taint_guard import parse_mail_recipients

        recipients = parse_mail_recipients(params.get("to"))
        if not recipients:
            recipients = _raw_recipient_entries(params.get("to"))
        resolved_from = ["" for _ in recipients]
    return account_name, recipients, resolved_from


def _mail_reply_uid(params: dict[str, Any]) -> int | None:
    raw = params.get("reply_to_uid")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value > 0 else None
    return None


def _html_matches_body(
    body_text: str,
    html_text: str,
    hidden_items: list[str],
    resource_items: list[dict[str, str]],
) -> bool:
    """A1：纯文本与 HTML 同时一致才算一致（隐藏文字为空、可见文字相同、资源都在正文里）。"""
    if hidden_items:
        return False
    if _normalize_ws(body_text) != _normalize_ws(html_text):
        return False
    for item in resource_items:
        url = str(item.get("url") or "")
        if url[:7].lower() == "mailto:":
            url = url[7:]
        if url and url not in body_text:
            return False
    return True


def _mail_send_preview(
    params: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
    full: bool = False,
) -> dict[str, Any]:
    from ._mail_base import _extract_html_links, _html_to_text

    if context is not None:
        account_name = str(context.get("account") or "")
        recipients = [str(item) for item in context.get("recipients") or []]
        resolved_from = [str(item or "") for item in context.get("resolved_from") or []]
    else:
        account_name, recipients, resolved_from = _resolve_mail_preview_context(params)
    try:
        from .mail_contacts import known_recipients

        known = {
            str(item).strip().lower()
            for item in known_recipients()
            if isinstance(item, str)
        }
    except Exception:  # noqa: BLE001 - 地址簿不可读按空集合处理
        known = set()
    recipient_items: list[dict[str, Any]] = []
    for index, address in enumerate(recipients):
        item: dict[str, Any] = {
            "address": _redact(address),
            "firstTime": bool("@" in address) and address.lower() not in known,
        }
        if index < len(resolved_from) and resolved_from[index]:
            item["resolvedFrom"] = _redact(resolved_from[index])
        recipient_items.append(item)

    subject = params.get("subject")
    subject_text = _redact(subject if isinstance(subject, str) else "")
    body = params.get("body")
    body_text = body if isinstance(body, str) else ""
    redacted_body = _redact(body_text)

    preview: dict[str, Any] = {
        "kind": "mail_send",
        "version": MAIL_PREVIEW_VERSION,
        "account": _redact(account_name),
        "recipients": recipient_items,
        "subject": subject_text,
    }
    if full:
        preview["body"] = redacted_body
    else:
        preview["bodyPreview"] = redacted_body[:MAIL_BODY_PREVIEW_CHARS]
        preview["bodyTruncated"] = len(body_text) > MAIL_BODY_PREVIEW_CHARS

    reply_uid = None
    if context is not None and context.get("replyToUid") is not None:
        candidate = context.get("replyToUid")
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
            reply_uid = candidate
    if reply_uid is None:
        reply_uid = _mail_reply_uid(params)
    if reply_uid is not None:
        preview["replyToUid"] = reply_uid
    if context is not None:
        if context.get("replyFrom"):
            preview["replyFrom"] = _redact(str(context.get("replyFrom")))
        if context.get("replySubject"):
            preview["replySubject"] = _redact(str(context.get("replySubject")))

    html_body = params.get("html_body")
    if isinstance(html_body, str) and html_body:
        from ._html_hidden import collect_hidden_content

        html_text = _html_to_text(html_body)
        redacted_html = _redact(html_text)
        links = [_redact(link) for link in _extract_html_links(html_body)]
        hidden_items, resource_items = collect_hidden_content(html_body)
        redacted_hidden = _redact("\n".join(hidden_items))
        preview["htmlText"] = (
            redacted_html
            if full
            else redacted_html[:MAIL_HTML_PREVIEW_CHARS]
        )
        preview["htmlTruncated"] = (
            False if full else len(redacted_html) > MAIL_HTML_PREVIEW_CHARS
        )
        preview["htmlLinks"] = links
        preview["htmlHidden"] = (
            redacted_hidden
            if full
            else redacted_hidden[:MAIL_HTML_PREVIEW_CHARS]
        )
        preview["htmlResources"] = [
            {"url": _redact(item["url"]), "kind": item["kind"]}
            for item in resource_items
        ]
        if not body_text.strip():
            preview["htmlOnly"] = True
        else:
            preview["htmlMatchesBody"] = _html_matches_body(
                body_text, html_text, hidden_items, resource_items
            )

    raw_attachments = params.get("attachments")
    attachments: list[str] = []
    if isinstance(raw_attachments, list):
        for item in raw_attachments:
            if not isinstance(item, str) or not item.strip():
                continue
            name = re.split(r"[\\/]", item.strip())[-1]
            attachments.append(_redact(name))
    preview["attachments"] = attachments
    preview["persist"] = _persist_for("mail_send", params)
    return preview


def _conflict_preview(items: Any) -> dict[str, Any]:
    """C2：冲突列表 → 预览字段（标题与时间统一打码，不带 id/uid）。"""
    events: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        events.append(
            {
                "title": _redact(str(item.get("title") or "")),
                "start": _redact(str(item.get("start") or "")),
                "end": _redact(str(item.get("end") or "")),
                "allDay": bool(item.get("all_day", False)),
                "source": str(item.get("source") or ""),
            }
        )
    return {"count": len(events), "events": events, "note": "按未来 90 天计算"}


def _calendar_add_conflicts(params: dict[str, Any]) -> dict[str, Any]:
    try:
        from . import _calendar_conflicts

        return _conflict_preview(_calendar_conflicts.calendar_add_conflicts(params))
    except Exception:  # noqa: BLE001 - 冲突查询失败不影响审批预览
        return {"count": 0, "events": []}


def _invite_conflicts(snapshot: dict[str, Any]) -> dict[str, Any]:
    try:
        from . import _calendar_conflicts

        raw_events = snapshot.get("events")
        return _conflict_preview(
            _calendar_conflicts.invite_conflicts(
                raw_events if isinstance(raw_events, list) else []
            )
        )
    except Exception:  # noqa: BLE001 - 冲突查询失败不影响审批预览
        return {"count": 0, "events": []}


def refresh_parked_conflicts(
    name: str,
    preview: dict[str, Any],
    *,
    params: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """C2：显示待批准预览时按当前日历现算冲突（只改返回值，不写回数据库）。"""
    if not isinstance(preview, dict):
        return preview
    if name == "calendar_add":
        conflicts = _calendar_add_conflicts(params)
    elif name == "calendar_accept_invite":
        conflicts = _invite_conflicts(snapshot if isinstance(snapshot, dict) else {})
    else:
        return preview
    updated = dict(preview)
    updated["conflicts"] = conflicts
    return updated


def _calendar_add_preview(params: dict[str, Any]) -> dict[str, Any]:
    """calendar_add 的规范化预览：标题、起止时间、地点、备注、重复规则。"""
    title = params.get("title")
    start = params.get("start")
    end = params.get("end")
    location = params.get("location")
    note = params.get("note")
    rrule = params.get("rrule")
    start_text = start.strip() if isinstance(start, str) else ""
    all_day = bool(params.get("all_day")) or (
        len(start_text) == 10 and start_text[4:5] == "-" and start_text[7:8] == "-"
    )
    return {
        "kind": "calendar_add",
        "title": _redact(title if isinstance(title, str) else ""),
        "start": _redact(start_text),
        "end": _redact(end.strip() if isinstance(end, str) else ""),
        "allDay": all_day,
        "location": _redact(location if isinstance(location, str) else ""),
        "note": _redact(note if isinstance(note, str) else ""),
        "rrule": _redact(rrule.strip() if isinstance(rrule, str) else ""),
        "conflicts": _calendar_add_conflicts(params),
        "persist": _persist_for("calendar_add", params),
    }


def _mail_body_text(params: dict[str, Any]) -> str:
    body = params.get("body")
    body_text = body if isinstance(body, str) else ""
    if not body_text:
        html_body = params.get("html_body")
        if isinstance(html_body, str):
            body_text = html_body
    return body_text


def _attachment_details(params: dict[str, Any]) -> list[dict[str, Any]]:
    """附件名与大小（待批准列表展示用；不返回完整路径）。"""
    raw_attachments = params.get("attachments")
    if not isinstance(raw_attachments, list):
        return []
    details: list[dict[str, Any]] = []
    for item in raw_attachments:
        if not isinstance(item, str) or not item.strip():
            continue
        raw = item.strip()
        name = re.split(r"[\\/]", raw)[-1]
        size: int | None = None
        try:
            from .file_tools import _resolve_in_root

            target, error = _resolve_in_root(raw)
            if target is not None and not error and target.is_file():
                name = target.name or name
                size = int(target.stat().st_size)
        except Exception:  # noqa: BLE001 - 取不到大小时只展示文件名
            size = None
        details.append({"name": _redact(name), "size": size})
    return details


def _shell_cwd() -> str:
    try:
        from .shell_tool import _workspace_root

        return str(_workspace_root())
    except Exception:  # noqa: BLE001 - 取不到工作目录时回退 cwd
        return str(Path.cwd())


def _run_shell_preview(params: dict[str, Any]) -> dict[str, Any]:
    command = params.get("command")
    return {
        "kind": "run_shell",
        "command": _redact(command if isinstance(command, str) else ""),
        "cwd": _redact(_shell_cwd()),
        "persist": _persist_for("run_shell", params),
    }


def _describe_cron(expression: str) -> str:
    """把常见 cron 转成中文说明；复杂表达式原样返回。"""
    text = expression.strip()
    parts = text.split()
    if len(parts) != 5:
        return text
    try:
        from daemon.schedule import parse_cron

        parse_cron(text)
    except Exception:  # noqa: BLE001 - 非法/复杂表达式回退原文
        return text
    minute, hour, dom, month, dow = parts
    if (
        minute == "*"
        and hour == "*"
        and dom == "*"
        and month == "*"
        and dow == "*"
    ):
        return "每分钟"
    if (
        minute.startswith("*/")
        and minute[2:].isdigit()
        and hour == "*"
        and dom == "*"
        and month == "*"
        and dow == "*"
    ):
        step = int(minute[2:])
        if step > 0:
            return f"每 {step} 分钟"
    if dom != "*" or month != "*":
        return text
    if not (minute.isdigit() and hour.isdigit()):
        return text
    minute_value = int(minute)
    hour_value = int(hour)
    if not (0 <= minute_value <= 59 and 0 <= hour_value <= 23):
        return text
    time_text = f"{hour_value}:{minute_value:02d}"
    if dow == "*":
        return f"每天 {time_text}"
    if dow in _WEEKDAY_LABELS:
        return f"每周{_WEEKDAY_LABELS[dow]} {time_text}"
    return text


def _schedule_create_preview(params: dict[str, Any]) -> dict[str, Any]:
    cron = params.get("cron")
    cron_text = cron.strip() if isinstance(cron, str) else ""
    prompt = params.get("prompt")
    name = params.get("name")
    preview: dict[str, Any] = {
        "kind": "schedule_create",
        "cron": _redact(cron_text),
        "cronDescription": _redact(_describe_cron(cron_text)),
        "prompt": _redact(prompt if isinstance(prompt, str) else ""),
        "persist": _persist_for("schedule_create", params),
    }
    if isinstance(name, str) and name.strip():
        preview["name"] = _redact(name.strip())
    return preview


def _numbered_attachment_name(name: str, index: int) -> str:
    root, dot, ext = name.rpartition(".")
    if dot and root:
        stem, suffix = root, dot + ext
    else:
        stem, suffix = name, ""
    return f"{stem} ({index}){suffix}"


def _mail_save_attachment_preview(params: dict[str, Any]) -> dict[str, Any]:
    from ._mail_attach import _sanitize_attachment_filename

    filename = params.get("filename")
    original_name = filename.strip() if isinstance(filename, str) else ""
    sanitized = _sanitize_attachment_filename(original_name) if original_name else ""
    dest = params.get("dest")
    dest_text = dest.strip() if isinstance(dest, str) else ""

    saved_name = sanitized
    display_path = ""
    dest_dir: Path | None = None
    if dest_text:
        try:
            from .file_tools import _resolve_in_root

            dest_dir, error = _resolve_in_root(dest_text)
            if dest_dir is None or error:
                dest_dir = None
        except Exception:  # noqa: BLE001 - 解析失败按原文路径显示
            dest_dir = None
    if dest_dir is not None and sanitized:
        from .path_safety import is_link_like

        saved_name = sanitized
        index = 1
        while True:
            candidate = dest_dir / saved_name
            if not candidate.exists() and not is_link_like(candidate):
                break
            if index > 10000:
                break
            saved_name = _numbered_attachment_name(sanitized, index)
            index += 1
        try:
            from .file_tools import _relative

            display_path = _relative(dest_dir / saved_name)
        except Exception:  # noqa: BLE001 - 相对路径失败回退拼接
            display_path = f"{dest_text.rstrip('/\\\\')}/{saved_name}"
    else:
        joined = "/".join(part for part in (dest_text, saved_name) if part)
        display_path = joined

    return {
        "kind": "mail_save_attachment",
        "uid": params.get("uid") if isinstance(params.get("uid"), int) else None,
        "filename": _redact(original_name),
        "savedName": _redact(saved_name),
        "path": _redact(display_path),
        "dest": _redact(dest_text),
        "renamed": bool(original_name) and saved_name != original_name,
        "persist": _persist_for("mail_save_attachment", params),
    }


def _calendar_invite_source_preview(
    snapshot: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    source = snapshot.get("source")
    source = source if isinstance(source, dict) else {}
    account = source.get("account") or params.get("account")
    uid = source.get("uid") if source.get("uid") is not None else params.get("uid")
    if isinstance(uid, bool) or not isinstance(uid, int):
        uid = None
    return {
        "account": _redact(account if isinstance(account, str) else ""),
        "uid": uid,
        "from": _redact(str(source.get("from") or "")),
        "subject": _redact(str(source.get("subject") or "")),
    }


def _calendar_accept_invite_preview(
    params: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
    live: bool = True,
) -> dict[str, Any]:
    """calendar_accept_invite 预览：事件内容（打码）与来源邮件。

    实时审批（``live=True``）会只读取信一次并登记一次性审批令牌；取信失败
    返回带 ``error`` 标记、不带令牌的预览（批准时因缺令牌被拒绝执行）。
    待批准预览使用停放时存下的 ``context["snapshot"]``，不联网、不发令牌。
    """
    preview: dict[str, Any] = {
        "kind": "calendar_accept_invite",
        "events": [],
        "organizer": "",
        "source": _calendar_invite_source_preview({}, params),
        "conflicts": {"count": 0, "events": []},
        "persist": _persist_for("calendar_accept_invite", params),
    }
    snapshot: dict[str, Any] | None = None
    if isinstance(context, dict) and isinstance(context.get("snapshot"), dict):
        snapshot = context["snapshot"]
    elif live:
        try:
            from . import _calendar_external

            snapshot = _calendar_external.read_invite_snapshot(params)
        except Exception:  # noqa: BLE001 - 取信失败不阻断审批流程
            preview["error"] = "无法读取邀请"
            return preview
    if snapshot is None:
        preview["error"] = "无法读取邀请"
        return preview
    if live:
        try:
            from . import _calendar_approval

            preview["approvalToken"] = _calendar_approval.remember_invite_binding(
                snapshot.get("events")
            )
        except Exception:  # noqa: BLE001 - 绑定失败按无法读取邀请处理
            preview["error"] = "无法读取邀请"
            return preview
    organizer = _redact(str(snapshot.get("organizer") or ""))
    events: list[dict[str, Any]] = []
    raw_events = snapshot.get("events")
    for item in raw_events if isinstance(raw_events, list) else []:
        if not isinstance(item, dict):
            continue
        events.append(
            {
                "uid": _redact(str(item.get("uid") or "")),
                "title": _redact(str(item.get("title") or "")),
                "start": _redact(str(item.get("start") or "")),
                "end": _redact(str(item.get("end") or "")),
                "allDay": bool(item.get("all_day", False)),
                "location": _redact(str(item.get("location") or "")),
                "organizer": organizer,
                "rrule": _redact(str(item.get("rrule") or "")),
                "note": _redact(str(item.get("note") or "")),
            }
        )
    preview["events"] = events
    preview["organizer"] = organizer
    preview["source"] = _calendar_invite_source_preview(snapshot, params)
    preview["conflicts"] = _invite_conflicts(snapshot)
    return preview


_BUILDERS = {
    "write_file": _write_file_preview,
    "edit_file": _edit_file_preview,
    "mail_send": _mail_send_preview,
    "run_shell": _run_shell_preview,
    "schedule_create": _schedule_create_preview,
    "mail_save_attachment": _mail_save_attachment_preview,
    "calendar_add": _calendar_add_preview,
    "calendar_accept_invite": _calendar_accept_invite_preview,
}


def build_approval_preview(
    name: str, params: dict[str, Any] | None
) -> dict[str, Any] | None:
    """生成 C1 各工具的规范化审批预览；不支持或失败时返回 ``None``。"""
    if not isinstance(name, str) or name not in _BUILDERS:
        return None
    values = params if isinstance(params, dict) else {}
    return _BUILDERS[name](values)


def build_parked_preview(
    name: str,
    params: dict[str, Any] | None,
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """待批准列表预览：mail_send 用打码后的全文、HTML 与附件名/大小。

    ``context`` 由 ``park_action`` 传入停放时解析出的账户、收件人映射与原信
    信息；实时审批卡片不传，由预览函数自己按当前配置解析。
    """
    values = params if isinstance(params, dict) else {}
    if name == "mail_send":
        preview = _mail_send_preview(values, context=context, full=True)
        preview["attachmentDetails"] = _attachment_details(values)
        return preview
    if name == "calendar_accept_invite":
        return _calendar_accept_invite_preview(values, context=context, live=False)
    return build_approval_preview(name, values)


__all__ = [
    "PREVIEW_TOOL_NAMES",
    "PERSIST_WARNING",
    "build_approval_preview",
    "build_parked_preview",
    "refresh_parked_conflicts",
]
