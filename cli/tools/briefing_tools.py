"""早报工具（阶段 D′ D4）：把待办、日程、到期提醒与未读邮件汇总成一段文本。

设计原则：**纯汇总，不调用任何模型**。所有信息都来自本地记忆层与既有工具：

- 待办：:func:`agent.memory.load_todos`（未完成的最多列 10 条）；
- 日程：复用 :func:`tools.calendar_tools.calendar_list` 取指定日期的事件；
- 到期提醒：复用 :func:`tools.calendar_tools.calendar_remind_due`（未来 30 分钟）；
- 未读邮件：复用 :func:`tools.mail_tools.mail_list`（只读，不会标记已读）。

每一段都单独兜底：某一段失败只影响该段文案，其余段落照常输出。
"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
from datetime import date, datetime, time as dtime, timedelta

from agent import memory

from . import fail, ok, validate_params
from .calendar_tools import calendar_list, calendar_remind_due
from .mail_tools import mail_list

logger = logging.getLogger(__name__)

# 待办最多列出的条数（更多时用一行说明剩余数量）。
MAX_TODOS = 10
# 未读邮件默认取几封。
DEFAULT_MAIL_LIMIT = 5
# mail_list 允许的最大条数（与注册表 schema 保持一致）。
MAX_MAIL_LIMIT = 200
# 即将到期提醒的窗口。
REMIND_WINDOW_MINUTES = 30
# M9：早报成文调用模型的总超时（秒）；超时或失败退回模板版。
BRIEFING_LLM_TIMEOUT = 20.0

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


# ---------------------------------------------------------------------------
# 日期与格式化
# ---------------------------------------------------------------------------
def _today() -> date:
    """当前本地日期；单独抽出便于测试替换。"""
    return datetime.now().date()


def _parse_date(value: str) -> date | None:
    """把 ``YYYY-MM-DD`` 解析成 date；格式非法返回 None。"""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _format_date(day: date) -> str:
    """``2026-12-14 周一`` 形式。"""
    return f"{day.isoformat()} {_WEEKDAYS[day.weekday()]}"


def _iso_time(value: object) -> str:
    """从事件时间字段里取 ``HH:MM``；无法解析返回空串。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    return parsed.strftime("%H:%M")


def _event_time_label(event: dict) -> str:
    """事件的「时间」描述：全天事件写「全天」，其余写 ``HH:MM-HH:MM``。"""
    if bool(event.get("all_day")):
        return "全天"
    start = _iso_time(event.get("start"))
    end = _iso_time(event.get("end"))
    if start and end and end != start:
        return f"{start}-{end}"
    return start or "时间未知"


def _coerce_mail_limit(value: object) -> int:
    """把 mail_limit 转成 1..MAX_MAIL_LIMIT 的整数；非法值回退默认。"""
    number: int | None = None
    if isinstance(value, bool):
        number = None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().lstrip("+").isdigit():
        number = int(value.strip())
    if number is None:
        number = DEFAULT_MAIL_LIMIT
    return max(1, min(number, MAX_MAIL_LIMIT))


# ---------------------------------------------------------------------------
# M9：早报成文（模型叙事 + 今天最该做的 1–3 件事，失败退回模板）
# ---------------------------------------------------------------------------
def _lines_to_actions(section: str) -> list[str]:
    """从模板段落里提取 ``- ...`` 条目，用作模型不可用时的兜底行动项。"""
    actions: list[str] = []
    for raw_line in str(section or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("-"):
            continue
        item = line[1:].strip()
        if not item or item.startswith("…"):
            continue
        actions.append(item)
    return actions


def _fallback_top_actions(
    todos_text: str, events_text: str, remind_text: str
) -> list[str]:
    """按「马上到期 → 待办 → 日程」的顺序生成 1–3 条兜底行动项。"""
    ordered: list[str] = []
    for section in (remind_text, todos_text, events_text):
        for item in _lines_to_actions(section):
            if item not in ordered:
                ordered.append(item)
            if len(ordered) >= 3:
                return ordered
    if not ordered:
        return ["查看今天的日程与待办"]
    return ordered


def _normalize_actions(value: object, fallback: list[str]) -> list[str]:
    """把模型给的 top_actions 规整成 1–3 条非空字符串。"""
    actions: list[str] = []
    if isinstance(value, str):
        candidates = value.splitlines()
    elif isinstance(value, (list, tuple)):
        candidates = list(value)
    else:
        candidates = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        text = item.strip().lstrip("-•*").strip()
        # 去掉「1. 」「2)」之类的前缀。
        if len(text) > 2 and text[0].isdigit():
            index = 1
            while index < len(text) and text[index].isdigit():
                index += 1
            if index < len(text) and text[index] in ".)、":
                text = text[index + 1 :].strip()
        if text and text not in actions:
            actions.append(text)
        if len(actions) >= 3:
            break
    if not actions:
        actions = list(fallback)
    return actions[:3] or ["查看今天的日程与待办"]


def _extract_plain_actions(text: str) -> list[str]:
    """从纯文本里尝试抽取「今天最该做的」后面的条目（没有则返回空列表）。"""
    marker = "今天最该做"
    position = text.find(marker)
    if position < 0:
        return []
    tail = text[position:]
    lines = tail.splitlines()
    actions: list[str] = []
    if lines:
        first = lines[0]
        for sep in ("：", ":"):
            if sep in first:
                head = first.split(sep, 1)[1].strip()
                if head:
                    actions.append(head)
                break
    for line in lines[1:]:
        stripped = line.strip()
        if stripped.startswith(("-", "•", "*")) or (
            stripped and stripped[0].isdigit()
        ):
            actions.append(stripped)
    return actions


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _parse_model_output(
    raw: str, fallback_actions: list[str]
) -> tuple[str, list[str]] | None:
    """解析模型输出：优先 JSON，退而把整段文本当 narrative。"""
    text = _strip_code_fence(str(raw or ""))
    if not text:
        return None
    payload: object = None
    try:
        payload = json.loads(text)
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if 0 <= start < end:
            try:
                payload = json.loads(text[start : end + 1])
            except ValueError:
                payload = None
    if isinstance(payload, dict):
        narrative_value = (
            payload.get("narrative")
            or payload.get("summary")
            or payload.get("text")
        )
        if isinstance(narrative_value, str) and narrative_value.strip():
            actions_value = (
                payload.get("top_actions")
                if payload.get("top_actions") is not None
                else payload.get("actions")
            )
            actions = _normalize_actions(actions_value, fallback_actions)
            return narrative_value.strip(), actions
        if "narrative" in payload or "top_actions" in payload:
            return None
    # 非 JSON：把整段当 narrative，行动项优先解析显式列表，否则用兜底。
    plain_actions = _extract_plain_actions(text)
    actions = _normalize_actions(plain_actions, fallback_actions)
    return text, actions


def _extract_model_text(result: object) -> str | None:
    """从 llm.chat 返回值里取正文；失败兜底对象 / 空内容返回 None。"""
    if result is None:
        return None
    if isinstance(result, str):
        return result.strip() or None
    if isinstance(result, dict):
        value = result.get("content")
        return value.strip() if isinstance(value, str) and value.strip() else None
    # agent.llm.ChatMessage 失败兜底会带 attempted_models / error_detail。
    if hasattr(result, "attempted_models") or hasattr(result, "error_detail"):
        return None
    value = getattr(result, "content", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _call_chat_with_timeout(
    messages: list[dict[str, str]], timeout: float
) -> object:
    """在 daemon 线程里调用 agent.llm.chat，并强制总超时。"""
    box: dict[str, object] = {}
    done = threading.Event()

    def worker() -> None:
        try:
            from agent import llm as agent_llm

            try:
                box["result"] = agent_llm.chat(messages, timeout=timeout)
            except TypeError as exc:
                # 兼容只接受 messages 的旧测试替身。
                if "timeout" not in str(exc):
                    raise
                box["result"] = agent_llm.chat(messages)
        except BaseException as exc:  # noqa: BLE001 - 传给调用方统一兜底
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=worker, name="briefing-llm", daemon=True)
    thread.start()
    if not done.wait(timeout):
        raise TimeoutError(f"早报模型调用超时（{timeout} 秒）")
    if "error" in box:
        error = box["error"]
        if isinstance(error, BaseException):
            raise error
        raise RuntimeError(str(error))
    return box.get("result")


def _generate_narrative(
    template_text: str,
    counts: dict[str, int],
    date_iso: str,
    fallback_actions: list[str],
) -> tuple[str, list[str]] | None:
    """调用模型把结构化早报写成一段话；失败 / 超时 / 解析失败返回 None。"""
    system_prompt = (
        "你是用户的个人助理。请根据给定的今日结构化信息，用中文写一段简洁自然、"
        "重点突出的早报（一段话，不要分点罗列），并在 top_actions 中标出"
        "「今天最该做的 1–3 件事」。不要编造信息。"
        '只输出 JSON：{"narrative": "一段话", "top_actions": ["事项1", "事项2"]}'
    )
    user_prompt = (
        f"日期：{date_iso}\n"
        f"统计：{counts.get('todos', 0)} 件待办、"
        f"{counts.get('events', 0)} 个日程、{counts.get('unread', 0)} 封未读邮件\n\n"
        f"结构化信息：\n{template_text}"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        result = _call_chat_with_timeout(messages, BRIEFING_LLM_TIMEOUT)
    except TimeoutError as exc:
        logger.warning("早报模型调用超时，退回模板版：%s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 - 模型异常一律退回模板
        logger.warning("早报模型调用失败，退回模板版：%s", exc)
        return None
    raw = _extract_model_text(result)
    if raw is None:
        logger.warning("早报模型返回空内容或错误兜底，退回模板版")
        return None
    parsed = _parse_model_output(raw, fallback_actions)
    if parsed is None:
        logger.warning("早报模型输出无法解析，退回模板版")
        return None
    return parsed


# ---------------------------------------------------------------------------
# 各段落（每段自己兜底，失败只返回本段文案）
# ---------------------------------------------------------------------------
def _todos_section() -> tuple[str, int]:
    """待办段：未完成的最多 MAX_TODOS 条，返回 (文案, 总未完成数)。"""
    try:
        todos = memory.load_todos()
    except Exception as exc:  # noqa: BLE001 - 读取失败只影响本段
        logger.warning("早报读取待办失败：%s", exc)
        return "读取待办失败", 0

    pending = [
        item
        for item in todos
        if isinstance(item, dict) and str(item.get("status") or "pending") != "done"
    ]
    count = len(pending)
    if not pending:
        return "没有待办", 0

    lines = [f"待办（{count} 件）："]
    for item in pending[:MAX_TODOS]:
        text = str(item.get("text") or "").strip() or "（无内容）"
        lines.append(f"- {text}")
    if count > MAX_TODOS:
        lines.append(f"- …还有 {count - MAX_TODOS} 件未列出")
    return "\n".join(lines), count


def _events_section(target: date, today: date) -> tuple[str, int]:
    """日程段：指定日期的事件（title + 时间），返回 (文案, 事件数)。"""
    try:
        result = calendar_list(
            {"from": target.isoformat(), "to": target.isoformat()}
        )
    except Exception as exc:  # noqa: BLE001 - 读取失败只影响本段
        logger.warning("早报读取日程失败：%s", exc)
        return "读取日程失败", 0

    if not result.get("ok"):
        logger.warning("早报读取日程失败：%s", result.get("message"))
        return "读取日程失败", 0

    data = result.get("data") or {}
    events = [item for item in data.get("events") or [] if isinstance(item, dict)]
    if not events:
        return ("今天没有安排" if target == today else "当天没有安排"), 0

    lines = [f"今日日程（{len(events)} 个）："]
    for event in events:
        title = str(event.get("title") or "").strip() or "（无标题）"
        lines.append(f"- {_event_time_label(event)} {title}")
    return "\n".join(lines), len(events)


def _remind_section(target: date, today: date) -> str:
    """未来 30 分钟到期提醒；仅对「今天」的早报显示，没有则返回空串。"""
    if target != today:
        return ""
    try:
        result = calendar_remind_due({"window_minutes": REMIND_WINDOW_MINUTES})
    except Exception as exc:  # noqa: BLE001 - 提醒失败不影响其它段落
        logger.warning("早报读取到期提醒失败：%s", exc)
        return ""
    if not result.get("ok"):
        logger.warning("早报读取到期提醒失败：%s", result.get("message"))
        return ""

    data = result.get("data") or {}
    events = [item for item in data.get("events") or [] if isinstance(item, dict)]
    if not events:
        return ""

    lines = [f"未来 {REMIND_WINDOW_MINUTES} 分钟到期："]
    for event in events:
        title = str(event.get("title") or "").strip() or "（无标题）"
        lines.append(f"- {_iso_time(event.get('start')) or '时间未知'} {title}")
    return "\n".join(lines)


def _mail_section(limit: int) -> tuple[str, int]:
    """未读邮件段；未配置 / 读取失败分别给出固定文案，返回 (文案, 未读数)。"""
    try:
        result = mail_list({"unread_only": True, "limit": limit})
    except Exception as exc:  # noqa: BLE001 - 网络/认证异常只影响本段
        logger.warning("早报读取邮件失败：%s", exc)
        return "邮件读取失败", 0

    if not result.get("ok"):
        message = str(result.get("message") or "")
        logger.warning("早报读取邮件失败：%s", message)
        if message.startswith("邮箱未配置") or "MAIL_ACCOUNTS" in message:
            return "邮箱未配置", 0
        return "邮件读取失败", 0

    data = result.get("data") or {}
    messages = [
        item for item in data.get("messages") or [] if isinstance(item, dict)
    ]
    # M5：若 mail_triage 有 24 小时内的缓存，早报只列「要回 / 要看」两类。
    try:
        from .mail_tools import cached_triage_categories

        triage_cache = cached_triage_categories()
    except Exception:  # noqa: BLE001 - 缓存不可用时不过滤
        triage_cache = {}
    if triage_cache:
        kept: list[dict] = []
        for message in messages:
            try:
                uid = int(message.get("uid"))
            except (TypeError, ValueError):
                kept.append(message)
                continue
            category = triage_cache.get(uid)
            if category is None or category in ("reply", "read"):
                kept.append(message)
        messages = kept
    if not messages:
        return "没有未读邮件", 0

    lines = [f"未读邮件（{len(messages)} 封）："]
    for message in messages:
        sender = str(message.get("from") or "").strip()
        subject = str(message.get("subject") or "").strip() or "（无主题）"
        lines.append(f"- {sender}：{subject}" if sender else f"- {subject}")
    return "\n".join(lines), len(messages)


# ---------------------------------------------------------------------------
# C2：待批准与昨天操作记录（只读 mode=ro，不建表）
# ---------------------------------------------------------------------------
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
_PENDING_TOOL_LABELS = {"mail_send": "发邮件", "calendar_add": "加日程"}
MAX_PENDING_LIST = 5


def _events_db_path():
    return memory.data_dir() / "daemon" / "events.db"


def _open_readonly_events() -> sqlite3.Connection | None:
    """以 SQLite ``mode=ro`` 打开 events.db；库不存在或打不开返回 None。"""
    path = _events_db_path()
    if not path.is_file():
        return None
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        logger.warning("只读打开事件库失败：%s", exc)
        return None


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    try:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _loads_params(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _masked_emails(raw: object) -> list[str]:
    """只取符合邮箱格式的部分并打码本地部分（如 a***@example.com）。"""
    if isinstance(raw, str):
        texts = [raw]
    elif isinstance(raw, (list, tuple)):
        texts = [str(item) for item in raw if isinstance(item, str)]
    else:
        texts = []
    masked: list[str] = []
    for text in texts:
        for match in _EMAIL_RE.findall(text):
            local, domain = match.split("@", 1)
            head = local[0] if local else "*"
            value = f"{head}***@{domain}"
            if value not in masked:
                masked.append(value)
    return masked


def _tool_label(tool: object) -> str:
    name = str(tool or "").strip()
    return _PENDING_TOOL_LABELS.get(name, "其他操作")


def _safe_tool(tool: object) -> str:
    name = str(tool or "").strip()
    return name if _SAFE_TOOL_RE.fullmatch(name) else "unknown_tool"


def _pending_section(now: float) -> str:
    """「等你批准的 N 件事」：最多列 5 条，只含工具、打码邮箱与过期时间。"""
    rows: list[sqlite3.Row] = []
    connection = _open_readonly_events()
    if connection is not None:
        try:
            if _table_exists(connection, "parked_actions"):
                rows = connection.execute(
                    "SELECT tool, params, expires_at FROM parked_actions "
                    "WHERE status = 'pending' ORDER BY expires_at ASC, id ASC"
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("早报只读查询待批准操作失败：%s", exc)
            rows = []
        finally:
            connection.close()
    count = len(rows)
    if count == 0:
        return "等你批准的 0 件事：\n没有等你批准的事"
    lines = [f"等你批准的 {count} 件事："]
    for row in rows[:MAX_PENDING_LIST]:
        tool = str(row["tool"] or "")
        label = _tool_label(tool)
        detail = ""
        if tool == "mail_send":
            emails = _masked_emails(_loads_params(row["params"]).get("to"))
            if emails:
                detail = f" → {', '.join(emails[:3])}"
        try:
            expires_at = float(row["expires_at"] or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0
        remaining = expires_at - now
        if remaining <= 0:
            expiry_text = "已过期"
        elif remaining <= 86400:
            expiry_text = "24 小时内过期"
        else:
            expiry_text = f"{math.ceil(remaining / 86400)} 天后过期"
        lines.append(f"- {label}{detail}，{expiry_text}")
    if count > MAX_PENDING_LIST:
        lines.append(f"还有 {count - MAX_PENDING_LIST} 条")
    return "\n".join(lines)


def _yesterday_section(target: date) -> str:
    """「昨天 agent 做了什么」：只做计数，不含 summary/主题/正文等外部文本。"""
    yesterday = target - timedelta(days=1)
    start = datetime.combine(yesterday, dtime.min).timestamp()
    end = datetime.combine(target, dtime.min).timestamp()
    tool_counts: dict[str, int] = {}
    error_count = 0
    cancelled_count = 0
    pending_count = 0
    unknown_count = 0
    rejected_count = 0
    expired_count = 0

    connection = _open_readonly_events()
    if connection is not None:
        try:
            if _table_exists(connection, "actions"):
                rows = connection.execute(
                    "SELECT tool, result, COUNT(*) AS n FROM actions "
                    "WHERE ts >= ? AND ts < ? GROUP BY tool, result",
                    (start, end),
                ).fetchall()
                for row in rows:
                    tool = _safe_tool(row["tool"])
                    number = int(row["n"] or 0)
                    tool_counts[tool] = tool_counts.get(tool, 0) + number
                    result = str(row["result"] or "").strip().lower()
                    if result == "error":
                        error_count += number
                    elif result in ("cancelled", "canceled"):
                        cancelled_count += number
                    elif result == "pending":
                        pending_count += number
                    elif result != "ok":
                        unknown_count += number
            if _table_exists(connection, "parked_actions"):
                rows = connection.execute(
                    "SELECT status, COUNT(*) AS n FROM parked_actions "
                    "WHERE status IN ('rejected', 'expired') "
                    "AND decided_at >= ? AND decided_at < ? GROUP BY status",
                    (start, end),
                ).fetchall()
                for row in rows:
                    status = str(row["status"] or "")
                    number = int(row["n"] or 0)
                    if status == "rejected":
                        rejected_count += number
                    elif status == "expired":
                        expired_count += number
        except sqlite3.Error as exc:
            logger.warning("早报只读查询操作记录失败：%s", exc)
        finally:
            connection.close()

    lines = [f"昨天 agent 做了什么（{yesterday.isoformat()}）："]
    if tool_counts:
        ordered = sorted(tool_counts.items(), key=lambda item: (-item[1], item[0]))
        for tool, number in ordered:
            lines.append(f"- {_tool_label(tool)}（{tool}）：{number} 次")
    else:
        lines.append("昨天没有操作记录")
    lines.append(
        f"- 结果异常：error {error_count} 条、"
        f"cancelled（撤回）{cancelled_count} 条、"
        f"排队中 {pending_count} 条、unknown {unknown_count} 条"
    )
    lines.append(
        f"- 昨天被拒绝 {rejected_count} 条、过期 {expired_count} 条"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 工具：daily_briefing（只读，纯汇总）
# ---------------------------------------------------------------------------
def daily_briefing(params: dict) -> dict:
    """生成指定日期的一份早报（默认今天）。

    参数：params = {
        "date": str（可选，``YYYY-MM-DD``，默认今天）,
        "include_mail": bool（可选，默认 true）,
        "mail_limit": int（可选，默认 5，最大 200）,
    }
    返回：成功时 data = {"text", "date", "counts": {"todos", "events",
          "unread"}}；某一段失败只体现在该段文案里，不影响整体成功。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    today = _today()
    raw_date = checked.get("date")
    if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
        target = today
    else:
        if not isinstance(raw_date, str):
            return fail("date 必须是 YYYY-MM-DD 格式的字符串")
        target = _parse_date(raw_date)
        if target is None:
            return fail("date 格式不正确，应为 YYYY-MM-DD")

    include_mail = checked.get("include_mail", True)
    if not isinstance(include_mail, bool):
        return fail("include_mail 必须是布尔值")
    mail_limit = _coerce_mail_limit(checked.get("mail_limit", DEFAULT_MAIL_LIMIT))

    todos_text, todos_count = _todos_section()
    events_text, events_count = _events_section(target, today)
    remind_text = _remind_section(target, today)
    if include_mail:
        mail_text, unread_count = _mail_section(mail_limit)
    else:
        mail_text, unread_count = "", 0

    pending_text = _pending_section(time.time())
    yesterday_text = _yesterday_section(target)
    sections = [f"今天是 {_format_date(target)}", todos_text, events_text]
    if remind_text:
        sections.append(remind_text)
    if include_mail:
        sections.append(mail_text)
    sections.append(pending_text)
    sections.append(yesterday_text)

    summary = (
        f"今天 {todos_count} 件待办、{events_count} 个会议、{unread_count} 封未读"
    )
    sections.append(summary)
    text = "\n\n".join(section for section in sections if section)
    counts = {
        "todos": todos_count,
        "events": events_count,
        "unread": unread_count,
    }

    fallback_actions = _fallback_top_actions(todos_text, events_text, remind_text)
    generated = _generate_narrative(
        text, counts, target.isoformat(), fallback_actions
    )
    if generated is None:
        narrative = text
        top_actions = fallback_actions[:3]
    else:
        narrative, top_actions = generated

    return ok(
        {
            "text": text,
            "narrative": narrative,
            "top_actions": top_actions,
            "date": target.isoformat(),
            "counts": counts,
        },
        summary,
    )


__all__ = [
    "BRIEFING_LLM_TIMEOUT",
    "DEFAULT_MAIL_LIMIT",
    "MAX_TODOS",
    "daily_briefing",
]
