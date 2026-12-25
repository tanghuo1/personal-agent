"""C1 编辑待批准操作（用户先改后批）：字段白名单、准备、预览与条件写回。

只开放工具白名单字段；含打码内容的字段不可改（只能删的项除外）；
准备与去重在写锁外做，写回用 ``WHERE id=? AND status='pending' AND edit_count=?``
保证并发只成功一个。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .redaction import redact_params
from .schedule import default_db_path

MAIL_SETTABLE = frozenset({"to", "subject", "body"})
CALENDAR_SETTABLE = frozenset(
    {"title", "start", "end", "all_day", "location", "note"}
)
TOOL_SETTABLE: dict[str, frozenset[str]] = {
    "mail_send": MAIL_SETTABLE,
    "calendar_add": CALENDAR_SETTABLE,
    "calendar_accept_invite": frozenset(),
}
TOOL_REMOVABLE: dict[str, frozenset[str]] = {
    "mail_send": frozenset({"html_body", "attachments"}),
    "calendar_add": frozenset({"rrule"}),
    "calendar_accept_invite": frozenset(),
}
TOP_KEYS = frozenset({"editCount", "set", "remove"})
MAX_ATTACHMENTS_TO_REMOVE = 100
MAX_SET_LENGTHS: dict[str, int] = {
    "subject": 998,
    "to": 2000,
    "body": 200000,
    "title": 500,
    "location": 500,
    "note": 10000,
}
NO_NEWLINE_FIELDS = frozenset({"subject", "to", "title", "location"})


def _redact(value: Any) -> str:
    result = redact_params(str(value if value is not None else ""))
    return result if isinstance(result, str) else str(result)


def _mail_to_masked(addresses: list[str], names: list[str]) -> bool:
    if not addresses:
        return True
    for index, address in enumerate(addresses):
        if _redact(address) != address:
            return True
        if index < len(names) and names[index] and _redact(names[index]) != names[index]:
            return True
    return False


def _stored_context(row: dict[str, Any]) -> dict[str, Any] | None:
    if row.get("tool") != "mail_send":
        return {}
    snapshot = row.get("snapshot")
    if not isinstance(snapshot, dict) or not snapshot.get("contextStored"):
        return None
    return dict(snapshot)


def editable_fields(row: dict[str, Any]) -> list[str]:
    """服务端算出的可改字段清单（写入预览 ``editable``）。"""
    tool = str(row.get("tool") or "")
    params = row.get("params") if isinstance(row.get("params"), dict) else {}
    context = _stored_context(row)
    if context is None or tool not in ("mail_send", "calendar_add"):
        return []
    if tool == "mail_send":
        result: list[str] = []
        raw_recips = context.get("recipients")
        addresses = [str(a) for a in raw_recips] if isinstance(raw_recips, list) else []
        raw_names = context.get("resolved_from")
        names = [str(n or "") for n in raw_names] if isinstance(raw_names, list) else []
        if not _mail_to_masked(addresses, names):
            result.append("to")
        for key in ("subject", "body"):
            if not is_field_masked(params.get(key)):
                result.append(key)
        return result
    return [
        key
        for key in ("title", "start", "end", "all_day", "location", "note")
        if not is_field_masked(params.get(key))
    ]


def is_field_masked(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if not isinstance(value, str):
        return True
    return _redact(value) != value


def build_edit_preview(row: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
    """给公开预览补 editable / editCount / editedFields。"""
    updated = dict(preview)
    updated["editable"] = editable_fields(row)
    original = row.get("originalParams")
    edit_count = int(row.get("editCount") or 0)
    if edit_count > 0 or isinstance(original, dict):
        updated["editCount"] = edit_count
        current = row.get("params") if isinstance(row.get("params"), dict) else {}
        base = original if isinstance(original, dict) else {}
        changed: list[dict[str, Any]] = []
        for key in sorted(set(base) | set(current)):
            before = base.get(key)
            after = current.get(key)
            if before == after:
                continue
            if key == "attachments":
                before_text = _attachments_label(before)
                after_text = _attachments_label(after)
            else:
                before_text = _redact(before) if before is not None else ""
                after_text = _redact(after) if after is not None else ""
            changed.append(
                {
                    "field": key,
                    "before": before_text,
                    "after": after_text,
                    "removed": key not in current,
                }
            )
        updated["editedFields"] = changed
    return updated


def _attachments_label(value: Any) -> str:
    if not isinstance(value, list):
        return "无"
    names = [str(item).replace("\\", "/").rsplit("/", 1)[-1] for item in value]
    return "、".join(_redact(name) for name in names) if names else "无"


def _fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": message}


def _validate_request_shape(
    body: Any,
) -> tuple[dict[str, Any], dict[str, Any], int, dict[str, Any] | None]:
    """校验请求外层格式、set/remove 类型与基础类型，返回错误 dict 或参数。"""
    if not isinstance(body, dict):
        return {}, {}, 0, {**_fail("bad_request", "请求体必须是 JSON 对象"), "http_status": 400}
    extra_keys = sorted(str(k) for k in body if k not in TOP_KEYS)
    if extra_keys:
        return {}, {}, 0, {
            **_fail("bad_request", f"不支持的请求字段：{', '.join(extra_keys)}"),
            "http_status": 400,
        }
    edit_count = body.get("editCount")
    if isinstance(edit_count, bool) or not isinstance(edit_count, int) or edit_count < 0:
        return {}, {}, 0, {
            **_fail("bad_request", "editCount 必须是非负整数"),
            "http_status": 400,
        }
    set_values = body.get("set", {})
    remove_spec = body.get("remove", {})
    if not isinstance(set_values, dict) or not isinstance(remove_spec, dict):
        return {}, {}, 0, {
            **_fail("bad_request", "set 与 remove 必须是对象"),
            "http_status": 400,
        }
    # false 表示不删除；全部只是 false / 空数组时按「没有改动」拒绝（与 set 为空合并判断）。
    remove_spec = {
        key: value
        for key, value in remove_spec.items()
        if not (key in ("html_body", "rrule") and value is False)
    }
    if "attachments" in remove_spec:
        indices = remove_spec.get("attachments")
        if not isinstance(indices, list) or len(indices) > MAX_ATTACHMENTS_TO_REMOVE or any(
            isinstance(i, bool) or not isinstance(i, int) or i < 0 for i in indices
        ):
            return {}, {}, 0, {
                **_fail("bad_request", "remove.attachments 必须是非负整数下标数组"),
                "http_status": 400,
            }
        remove_spec = dict(remove_spec)
        remove_spec["attachments"] = sorted(set(indices))
    for flag in ("html_body", "rrule"):
        if flag in remove_spec and remove_spec[flag] is not True:
            return {}, {}, 0, {
                **_fail("bad_request", f"remove.{flag} 只接受 true"),
                "http_status": 400,
            }
    if "to" in set_values and (
        not isinstance(set_values["to"], str) or not set_values["to"].strip()
    ):
        return {}, {}, 0, {
            **_fail("bad_request", "to 必须是非空字符串"),
            "http_status": 400,
        }
    for key in ("subject", "body", "title", "start", "end", "location", "note"):
        if key in set_values and not isinstance(set_values[key], str):
            return {}, {}, 0, {
                **_fail("bad_request", f"{key} 必须是字符串"),
                "http_status": 400,
            }
    if "all_day" in set_values and not isinstance(set_values["all_day"], bool):
        return {}, {}, 0, {
            **_fail("bad_request", "all_day 必须是布尔值"),
            "http_status": 400,
        }
    for key, value in set_values.items():
        if not isinstance(value, str):
            continue
        if key in NO_NEWLINE_FIELDS and ("\r" in value or "\n" in value):
            return {}, {}, 0, {
                **_fail("bad_request", f"{key} 不能包含换行符"),
                "http_status": 400,
            }
        limit = MAX_SET_LENGTHS.get(key)
        if limit is not None and len(value) > limit:
            return {}, {}, 0, {
                **_fail("bad_request", f"{key} 长度超过上限（最多 {limit} 字）"),
                "http_status": 400,
            }
    if not set_values and (
        not remove_spec or set(remove_spec) == {"attachments"}
        and remove_spec.get("attachments") == []
    ):
        return {}, {}, 0, {
            **_fail("bad_request", "没有改动"),
            "http_status": 400,
        }
    return set_values, remove_spec, edit_count, None


def _remaining_attachment_digests(
    row: dict[str, Any], kept_paths: list[str]
) -> list[dict[str, str]]:
    """从停放时的摘要里过滤被删项，保留原 sha256（不重算）。"""
    stored = row.get("attachmentsSha256")
    digests = (
        [dict(d) for d in stored if isinstance(d, dict)]
        if isinstance(stored, list)
        else []
    )
    remaining: list[dict[str, str]] = []
    used: set[int] = set()
    for path in kept_paths:
        matched: dict[str, Any] | None = None
        for d_index, item in enumerate(digests):
            if d_index not in used and item.get("path") == path:
                matched = item
                used.add(d_index)
                break
        if matched is None:
            name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
            remaining.append({"path": path, "name": name, "sha256": ""})
        else:
            remaining.append(dict(matched))
    return remaining


def _prepare_mail_edit(
    row: dict[str, Any],
    params: dict[str, Any],
    set_values: dict[str, Any],
    remove_spec: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, str]] | None, str | None]:
    from tools import _mail_core, _mail_send

    context = dict(_stored_context(row) or {})
    context.pop("contextStored", None)
    if "to" in set_values:
        entries = [
            item.strip() for item in set_values["to"].split(",") if item.strip()
        ]
        resolved, contacts, error = _mail_send._resolve_recipients(set_values["to"])
        if error is not None:
            msg = (
                str(error.get("message") or "解析收件人失败")
                if isinstance(error, dict)
                else "解析收件人失败"
            )
            return None, None, msg
        resolved_from: list[str] = []
        for index, entry in enumerate(entries):
            if "@" in entry:
                resolved_from.append("")
            elif index < len(contacts):
                resolved_from.append(str(contacts[index][0] or "").strip() or entry)
            else:
                resolved_from.append(entry)
        context["recipients"] = list(resolved)
        context["resolved_from"] = resolved_from
        params["to"] = ", ".join(resolved)
    for key in ("subject", "body"):
        if key in set_values:
            params[key] = set_values[key]
    if "html_body" in remove_spec:
        params.pop("html_body", None)
    new_attachments: list[dict[str, str]] | None = None
    if "attachments" in remove_spec:
        from tools.approval_previews import filter_attachment_paths

        drop = set(remove_spec["attachments"])
        old_list = filter_attachment_paths(params.get("attachments"))
        bad = [i for i in drop if i >= len(old_list)]
        if bad:
            return None, None, f"附件下标超出范围：{sorted(bad)}"
        kept = [p for i, p in enumerate(old_list) if i not in drop]
        params["attachments"] = kept
        new_attachments = _remaining_attachment_digests(row, kept)

    account_name = str(params.get("account") or context.get("account") or "")
    context["account"] = account_name
    account, account_error = _mail_core._resolve_account({"account": account_name})
    if account_error is not None or account is None:
        msg = (
            str(account_error.get("message") or "邮箱账号不可用")
            if isinstance(account_error, dict)
            else "邮箱账号不可用"
        )
        return None, None, msg
    # reply_to_uid 不可改：只校验已有值合法，绝不连 IMAP 取原信。
    _, reply_error = _mail_send._validate_reply_uid(params.get("reply_to_uid"))
    if reply_error is not None:
        return None, None, reply_error
    return context, new_attachments, None


def _prepare_edited_params(
    row: dict[str, Any],
    set_values: dict[str, Any],
    remove_spec: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, str]] | None, str | None]:
    """锁外准备新参数、预览上下文与新附件摘要。"""
    from tools import registry

    tool = str(row["tool"])
    params = dict(row.get("params") or {})
    context: dict[str, Any] | None = {}
    new_attachments: list[dict[str, str]] | None = None

    if tool == "mail_send":
        context, new_attachments, err = _prepare_mail_edit(
            row, params, set_values, remove_spec
        )
        if err:
            return {}, None, None, err
    elif tool == "calendar_add":
        params.update(set_values)
        if "rrule" in remove_spec:
            params.pop("rrule", None)
        from tools import _calendar_conflicts

        if _calendar_conflicts.calendar_add_interval(params) is None:
            return {}, None, None, "日程起止时间非法（检查 start/end 与 all_day）"

    clean_for_validation = {k: v for k, v in params.items() if k != "confirm"}
    errors = registry.validate_params(tool, clean_for_validation)
    if errors:
        return {}, None, None, "参数校验失败：" + "；".join(errors)
    return params, context, new_attachments, None


def _has_duplicate_pending(
    connection: Any, row: dict[str, Any], normalized: str, current: float
) -> bool:
    from . import parked as parked_store

    candidates = connection.execute(
        "SELECT * FROM parked_actions WHERE tool = ? AND status = ? "
        "AND expires_at > ? AND id != ?",
        (str(row["tool"]), parked_store.STATUS_PENDING, current, str(row["id"])),
    ).fetchall()
    for raw in candidates:
        other = parked_store._full_row(raw)
        if other is None:
            continue
        if parked_store._normalized_params(other.get("params") or {}) != normalized:
            continue
        same_session = (
            row.get("sessionId") is not None
            and other.get("sessionId") == row.get("sessionId")
        )
        same_schedule = (
            row.get("scheduleId") is not None
            and other.get("scheduleId") == row.get("scheduleId")
        )
        if same_session or same_schedule:
            return True
    return False


def edit_parked(
    parked_id: str,
    body: Any,
    *,
    db_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """编辑 pending 待批准行；返回 dict 含 ``http_status`` 供路由映射。"""
    from tools import approval_previews

    from . import parked as parked_store
    from .parked_schema import _SCHEMA_LOCK, _connection

    set_values, remove_spec, edit_count, shape_error = _validate_request_shape(body)
    if shape_error is not None:
        return shape_error

    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        parked_store.ensure_schema(path)
    except Exception as exc:  # noqa: BLE001
        return {**_fail("error", str(exc)), "http_status": 500}
    parked_store.expire_pending(now=current, db_path=path)
    row = parked_store.get_parked(str(parked_id), db_path=path)
    if row is None:
        return {**_fail("not_found", "待批准操作不存在"), "http_status": 404}
    if row["status"] != parked_store.STATUS_PENDING:
        return {
            **_fail("conflict", f"只有待批准（pending）状态可修改，当前为 {row['status']}"),
            "http_status": 409,
        }
    if row["expiresAt"] <= current:
        return {**_fail("expired", "待批准操作已过期"), "http_status": 409}
    if int(row.get("editCount") or 0) != edit_count:
        return {
            **_fail("conflict", "修改次数已变化（editCount 不一致），请刷新后重试"),
            "http_status": 409,
        }

    tool = str(row["tool"])
    settable = TOOL_SETTABLE.get(tool)
    if settable is None:
        return {**_fail("bad_request", f"工具 {tool} 不支持修改"), "http_status": 400}
    for key in remove_spec:
        if key not in TOOL_REMOVABLE.get(tool, frozenset()):
            return {
                **_fail("bad_request", f"字段 {key} 不允许删除"),
                "http_status": 400,
            }
    for key in set_values:
        if key not in settable:
            return {
                **_fail("bad_request", f"字段 {key} 不允许修改"),
                "http_status": 400,
            }
    if not set_values and not remove_spec:
        return {**_fail("bad_request", "没有改动"), "http_status": 400}

    if tool not in ("mail_send", "calendar_add"):
        return {
            **_fail("bad_request", f"工具 {tool} 不可编辑，只能批准或拒绝"),
            "http_status": 400,
        }
    if tool == "mail_send" and _stored_context(row) is None:
        return {
            **_fail("bad_request", "该行缺少停放时的预览上下文，只能批准或拒绝"),
            "http_status": 400,
        }
    allowed_editable = editable_fields(row)
    for key in set_values:
        if key not in allowed_editable:
            return {
                **_fail("bad_request", f"字段 {key} 含打码内容或不可编辑"),
                "http_status": 400,
            }
    if (
        tool == "mail_send"
        and "body" in set_values
        and row["params"].get("html_body")
        and remove_spec.get("html_body") is not True
    ):
        return {
            **_fail("bad_request", "有 html_body 时改 body 必须同时删除 html_body"),
            "http_status": 400,
        }

    try:
        new_params, context, new_attachments, prep_error = _prepare_edited_params(
            row, set_values, remove_spec
        )
    except Exception as exc:  # noqa: BLE001
        return {
            **_fail("bad_request", f"准备失败：{type(exc).__name__}"),
            "http_status": 400,
        }
    if prep_error or context is None:
        return {
            **_fail("bad_request", prep_error or "准备失败"),
            "http_status": 400,
        }

    snapshot_value = dict(row.get("snapshot") or {})
    if tool == "mail_send":
        context["contextStored"] = True
        snapshot_value.update(context)

    try:
        preview = approval_previews.build_parked_preview(
            tool, new_params, context=context if tool == "mail_send" else None
        )
    except Exception as exc:  # noqa: BLE001
        return {
            **_fail("bad_request", f"生成预览失败：{type(exc).__name__}"),
            "http_status": 400,
        }
    if not isinstance(preview, dict):
        return {**_fail("bad_request", "生成预览失败"), "http_status": 400}
    if tool == "mail_send":
        preview.setdefault("version", approval_previews.MAIL_PREVIEW_VERSION)
    capabilities = parked_store._capabilities_for(tool, new_params)
    normalized = parked_store._normalized_params(new_params)

    with _SCHEMA_LOCK, _connection(path) as connection:
        # 锁内复查行状态（防准备期间被批准执行）。
        live = connection.execute(
            "SELECT status, expires_at, edit_count FROM parked_actions WHERE id = ?",
            (str(parked_id),),
        ).fetchone()
        if (
            live is None
            or live["status"] != parked_store.STATUS_PENDING
            or float(live["expires_at"] or 0) <= current
            or int(live["edit_count"] or 0) != edit_count
        ):
            return {
                **_fail("conflict", "待批准操作已处理、过期或修改次数变化"),
                "http_status": 409,
            }
        if _has_duplicate_pending(connection, row, normalized, current):
            return {
                **_fail("conflict", "修改后与另一条待批准操作相同（重复操作）"),
                "http_status": 409,
            }

        original_params = row.get("originalParams")
        if not isinstance(original_params, dict):
            original_params = dict(row["params"])
        assignments = (
            "params = ?, original_params = ?, edit_count = ?, edited_at = ?, "
            "preview = ?, capabilities = ?, snapshot = ?"
        )
        values: list[Any] = [
            json.dumps(new_params, ensure_ascii=False),
            json.dumps(original_params, ensure_ascii=False),
            edit_count + 1,
            current,
            json.dumps(preview, ensure_ascii=False),
            json.dumps(capabilities, ensure_ascii=False),
            json.dumps(snapshot_value, ensure_ascii=False),
        ]
        if new_attachments is not None:
            assignments += ", attachments_sha256 = ?"
            values.append(json.dumps(new_attachments, ensure_ascii=False))
        values.extend([str(parked_id), edit_count])
        cursor = connection.execute(
            f"UPDATE parked_actions SET {assignments} "
            "WHERE id = ? AND status = 'pending' AND edit_count = ?",
            tuple(values),
        )
        updated_count = int(cursor.rowcount or 0)
    if updated_count != 1:
        return {
            **_fail("conflict", "待批准操作状态或修改次数已变化，请刷新后重试"),
            "http_status": 409,
        }
    fresh = parked_store.get_parked(str(parked_id), db_path=path, public=True)
    return redact_params({"ok": True, "parked": fresh})
