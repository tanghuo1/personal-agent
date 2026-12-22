"""daemon 路由共享的常量、载荷映射与偏好/日志辅助。

纯搬移自 ``daemon/server.py``；logger 名称保持 ``daemon.server``，
以兼容既有测试对日志通道的断言。
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import socket
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from starlette.requests import Request

from agent import config as agent_config
from agent import project_rules
from agent.config_constants import MAX_MAIL_SEND_DELAY_SECONDS

logger = logging.getLogger("daemon.server")


MAX_SESSION_TITLE_LENGTH = 80

# Checkpoint labels are shown in the rewind menu; same budget as titles.
MAX_CHECKPOINT_LABEL_LENGTH = 80

# P3-3 运维接口的固定参数。
#: 日志接口一次最多返回的行数（请求更大的值时截断到上限）。
MAX_LOG_LINES = 1000

#: 日志接口未指定 ``lines`` 时返回的行数。
DEFAULT_LOG_LINES = 200

#: 日志接口允许的文件名白名单：名字决定路径，名字外的任何输入一律拒绝。
LOG_NAMES = ("agent", "shell")

#: /api/runs 默认与最大返回条数（run 记录是追加式，必须给响应体上限）。
DEFAULT_RUNS_LIMIT = 50
MAX_RUNS_LIMIT = 200

#: GET /api/sessions/{id} 首屏默认返回的回合数（及最大分页回合数）。
DEFAULT_SESSION_PAGE_LIMIT = 50
MAX_SESSION_PAGE_LIMIT = 200

# /api/preferences 的字段与取值约束（与 agent.memory.DEFAULT_PREFERENCES 对齐）。
PREFERENCES_FIELDS = (
    "name",
    "tone",
    "persona",
    "reply_length",
    "structure",
    "extra",
    "mailSendDelaySeconds",
    "parkUnconfirmedActions",
)
PREFERENCES_PERSONAS = ("companion", "assistant", "analyst", "coach")
PREFERENCES_REPLY_LENGTHS = ("concise", "detailed")
PREFERENCES_STRUCTURES = ("conclusion-first", "step-by-step")
MAX_PREFERENCE_NAME_LENGTH = 40
MAX_PREFERENCE_TONE_LENGTH = 200
MAX_PREFERENCE_EXTRA_KEYS = 20

# 偏好的读-合并-写必须在一次请求内完成；并发 PATCH 会互相覆盖，用锁串行化。
_PREFERENCES_WRITE_LOCK = threading.Lock()


def _include_archived(request: Request) -> bool:
    """Read the ``includeArchived`` query flag.

    Any of ``1``, ``true``, ``yes`` and ``on`` (case-insensitive) enables the
    archived sessions; everything else keeps them hidden.
    """
    raw = request.query_params.get("includeArchived", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _remove_session_directory(data_dir: Path, session_id: str) -> bool:
    """Delete ``<data_dir>/sessions/<session_id>`` and its history file.

    The target must stay inside the sessions root: a session id is validated
    by the caller, but the path is checked again here so a future id rule
    cannot turn the delete into a path escape.
    """
    sessions_root = (Path(data_dir) / "sessions").resolve()
    target = (sessions_root / session_id).resolve()
    if not target.is_relative_to(sessions_root) or target == sessions_root:
        return False
    if not target.is_dir():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return not target.exists()


def _log_path(data_dir: Path, name: str) -> Path:
    """Resolve a whitelisted log name to the file that holds it.

    ``agent`` is the agent's own log (``agent.config``); ``shell`` is the
    desktop shell's log inside the data directory. Only the two whitelisted
    names ever reach this function, so a client-supplied path is impossible.
    """
    if name == "agent":
        return agent_config.get_settings().log_file
    return Path(data_dir) / "shell.log"


def _tail_lines(path: Path, limit: int) -> list[str]:
    """Return at most the last ``limit`` lines of ``path``.

    A deque with ``maxlen`` keeps the tail without loading the whole file:
    the agent log grows without bound, so reading it end to end would be a
    memory spike on every request.
    """
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        tail = deque(stream, maxlen=limit)
    return [line.rstrip("\r\n") for line in tail]


def _task_payload(task: Any) -> dict[str, Any]:
    """Map one background task record to the P3-3 wire shape."""
    duration = getattr(task, "duration_s", None)
    return {
        "id": str(getattr(task, "id", "")),
        "command": str(getattr(task, "command", "")),
        "status": str(getattr(task, "status", "")),
        "startedAt": getattr(task, "started_at", None),
        "endedAt": getattr(task, "ended_at", None),
        "durationS": duration,
        "exitCode": getattr(task, "exit_code", None),
        "error": str(getattr(task, "error", "") or ""),
        "output": str(getattr(task, "output", "") or ""),
    }


def _run_payload(
    run: dict[str, Any], tools: list[str] | None = None
) -> dict[str, Any]:
    """Map one persisted turn (run record) to the B06 wire shape.

    Only user-facing fields are exposed: the daemon token, headers, or any
    other transport secret never enters a run record. ``tools`` is the ordered
    list of tool names from the turn's ``tool_start`` events (never params).
    """
    budget_limit = run.get("toolBudget")
    # ``fingerprintKnown=False`` marks a turn persisted before request
    # fingerprints existed: its prompt cannot be compared with a resend, so
    # the UI must present it as a legacy record instead of a verified run.
    fingerprint_known = run.get("requestFingerprint") is not None
    return {
        "id": str(run.get("id", "")),
        "requestId": str(run.get("requestId", "")),
        "sessionId": str(run.get("sessionId", "")),
        "status": str(run.get("status", "")),
        "prompt": str(run.get("prompt") or ""),
        "reply": run.get("reply"),
        "error": run.get("error"),
        "startedAt": float(run.get("started_at") or 0.0),
        "finishedAt": (
            float(run["finished_at"])
            if run.get("finished_at") is not None
            else None
        ),
        "fingerprintKnown": fingerprint_known,
        "tools": [str(name) for name in (tools or []) if isinstance(name, str)],
        "budget": {
            "limit": int(budget_limit) if budget_limit is not None else None,
            "used": int(run.get("toolCalls") or 0),
            "exhausted": bool(run.get("budgetExhausted")),
        },
    }


def _session_active_payloads(daemon: Any) -> dict[str, dict[str, Any]]:
    """Per-session active-turn progress for ``GET /api/sessions``.

    Sources: the runtime's read-only active snapshot (ids), the ``turns``
    table (startedAt/status) and the ``events`` table (latest ``tool_start``
    name + count, latest event timestamp). All active turns are queried in
    batches on one connection, never one DB query per session. Missing turns
    or events degrade to nulls/zero instead of failing the session list.
    """
    try:
        snapshots = daemon.runtime.active_turn_snapshots()
    except Exception as exc:  # noqa: BLE001 - progress must not break the list
        logger.warning("读取运行中回合快照失败：%s", exc)
        return {}

    active: dict[str, dict[str, Any]] = {}
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        session_id = item.get("sessionId")
        turn_id = item.get("turnId")
        if not isinstance(session_id, str) or not session_id:
            continue
        if not isinstance(turn_id, str) or not turn_id:
            continue
        request_id = item.get("requestId")
        active[session_id] = {
            "turnId": turn_id,
            "requestId": request_id if isinstance(request_id, str) else "",
        }
    if not active:
        return {}

    turn_ids = list(dict.fromkeys(entry["turnId"] for entry in active.values()))
    turn_by_id: dict[str, Any] = {}
    tool_info: dict[str, dict[str, Any]] = {}
    last_event_at: dict[str, float | None] = {}
    try:
        with daemon.store._connection() as connection:  # noqa: SLF001 - batch read
            chunk_size = 500
            for start in range(0, len(turn_ids), chunk_size):
                chunk = turn_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                for row in connection.execute(
                    f"SELECT id, status, started_at FROM turns "
                    f"WHERE id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    turn_by_id[str(row["id"])] = row
                for row in connection.execute(
                    f"""
                    SELECT turn_id, data FROM events
                    WHERE name IN ('tool.start', 'tool_start')
                      AND turn_id IN ({placeholders})
                    ORDER BY seq ASC
                    """,
                    tuple(chunk),
                ).fetchall():
                    turn_id = str(row["turn_id"])
                    info = tool_info.setdefault(turn_id, {"count": 0, "current": None})
                    info["count"] += 1
                    try:
                        payload = json.loads(row["data"])
                    except (TypeError, ValueError):
                        payload = None
                    name = payload.get("name") if isinstance(payload, dict) else None
                    info["current"] = name if isinstance(name, str) and name else None
                for row in connection.execute(
                    f"""
                    SELECT turn_id, MAX(ts) AS last_ts FROM events
                    WHERE turn_id IN ({placeholders})
                    GROUP BY turn_id
                    """,
                    tuple(chunk),
                ).fetchall():
                    last_ts = row["last_ts"]
                    last_event_at[str(row["turn_id"])] = (
                        float(last_ts) if last_ts is not None else None
                    )
    except Exception as exc:  # noqa: BLE001 - degrade to ids-only progress
        logger.warning("查询运行中回合进度失败：%s", exc)

    now = time.time()
    result: dict[str, dict[str, Any]] = {}
    for session_id, entry in active.items():
        turn_id = entry["turnId"]
        turn = turn_by_id.get(turn_id)
        started_at: float | None = None
        status = "running"
        if turn is not None:
            status = str(turn["status"] or "running")
            try:
                value = float(turn["started_at"])
                started_at = value if value > 0 else None
            except (TypeError, ValueError):
                started_at = None
        elapsed_ms = (
            max(0, int((now - started_at) * 1000))
            if started_at is not None
            else 0
        )
        info = tool_info.get(turn_id, {"count": 0, "current": None})
        result[session_id] = {
            "turnId": turn_id,
            "requestId": entry["requestId"],
            "startedAt": started_at,
            "elapsedMs": elapsed_ms,
            "status": status,
            "currentTool": info["current"],
            "toolCount": int(info["count"]),
            "lastEventAt": last_event_at.get(turn_id),
        }
    return result


def _schedule_payload(
    row: dict[str, Any], last_result: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Map a schedule row to the API's camelCase shape.

    ``last_result`` 来自该任务最近一条 R12 通知（source=schedule，带
    schedule_id）；没有结果通知时为 None。
    """
    last_run = row.get("last_run_at")
    next_run_at = row.get("next_run_at")
    result_body = None
    result_at = None
    if last_result is not None:
        body = str(last_result.get("body") or "").strip()
        result_body = body if body else None
        created = last_result.get("created_at")
        if created is not None:
            try:
                result_at = float(created)
            except (TypeError, ValueError):
                result_at = None
    return {
        "id": str(row.get("id", "")),
        "sessionId": str(row.get("session_id", "")),
        "name": str(row.get("name") or ""),
        "prompt": str(row.get("prompt") or ""),
        "cron": str(row.get("cron") or ""),
        "createdBy": str(row.get("created_by") or "user"),
        "source": str(row.get("source") or ""),
        "enabled": bool(row.get("enabled")),
        "createdAt": float(row.get("created_at") or 0.0),
        "lastRunAt": float(last_run) if last_run is not None else None,
        "nextRunAt": float(next_run_at) if next_run_at is not None else None,
        "lastResult": result_body,
        "lastResultAt": result_at,
    }


def _notification_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Map a notification row to the API's camelCase shape."""
    return {
        "id": str(row.get("id", "")),
        "createdAt": float(row.get("created_at") or 0.0),
        "title": str(row.get("title") or ""),
        "body": str(row.get("body") or ""),
        "source": str(row.get("source") or ""),
        "sessionId": (
            str(row["session_id"]) if row.get("session_id") is not None else None
        ),
        "scheduleId": (
            str(row["schedule_id"]) if row.get("schedule_id") is not None else None
        ),
        "actionLabel": str(row.get("action_label") or ""),
        "actionRef": (
            str(row["action_ref"]) if row.get("action_ref") is not None else None
        ),
        "silent": bool(row.get("silent")),
        "read": bool(row.get("read")),
    }


def _action_payload(
    row: dict[str, Any], queue_id: str | None = None
) -> dict[str, Any]:
    """Map an ``actions`` table row to the F11 wire shape (camelCase).

    ``queueId`` 仅在该操作对应仍可撤回的延迟发信队列项时给出。
    """
    payload = {
        "id": str(row.get("id", "")),
        "ts": float(row.get("ts") or 0.0),
        "sessionId": row.get("session_id"),
        "turnId": row.get("turn_id"),
        "tool": str(row.get("tool", "")),
        "capabilities": [str(item) for item in row.get("capabilities") or []],
        "summary": str(row.get("summary", "")),
        "target": str(row.get("target", "")),
        "approvedBy": str(row.get("approved_by", "")),
        "result": str(row.get("result", "")),
        "queueId": queue_id,
    }
    return payload


def _mcp_payload(status: dict[str, Any]) -> dict[str, Any]:
    """Map ``agent.mcp_bridge.get_mcp_status`` to the P3-3 wire shape."""
    servers = []
    for server in status.get("servers") or []:
        servers.append(
            {
                "name": str(server.get("name", "")),
                "status": str(server.get("status", "")),
                "error": server.get("error"),
                "tools": [str(item) for item in server.get("tools") or []],
                "prompts": [str(item) for item in server.get("prompts") or []],
                "promptCount": int(server.get("prompt_count") or 0),
            }
        )
    return {
        "enabled": bool(status.get("enabled")),
        "servers": servers,
        "toolCount": int(status.get("tool_count") or 0),
        "promptCount": int(status.get("prompt_count") or 0),
        "errors": [str(item) for item in status.get("errors") or []],
    }


def _read_project_rules(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """兼容入口：委托给共享的项目规则读取模块。"""
    return project_rules.load_project_rules(root)


def _validate_preferences_patch(body: dict[str, Any]) -> str | None:
    """校验偏好 PATCH 请求体，返回中文错误信息；合法时返回 ``None``。"""
    unknown = sorted(set(body) - set(PREFERENCES_FIELDS))
    if unknown:
        return f"未知字段：{', '.join(unknown)}"
    if not any(field in body for field in PREFERENCES_FIELDS):
        return "没有可更新的偏好字段"

    if "name" in body:
        name = body["name"]
        if not isinstance(name, str):
            return "name 必须是字符串"
        if len(name) > MAX_PREFERENCE_NAME_LENGTH:
            return f"name 长度不能超过 {MAX_PREFERENCE_NAME_LENGTH} 个字符"
    if "tone" in body:
        tone = body["tone"]
        if not isinstance(tone, str):
            return "tone 必须是字符串"
        if len(tone) > MAX_PREFERENCE_TONE_LENGTH:
            return f"tone 长度不能超过 {MAX_PREFERENCE_TONE_LENGTH} 个字符"
    if "persona" in body and body["persona"] not in PREFERENCES_PERSONAS:
        return "persona 必须是 companion、assistant、analyst 或 coach"
    if "reply_length" in body and body["reply_length"] not in PREFERENCES_REPLY_LENGTHS:
        return "reply_length 必须是 concise 或 detailed"
    if "structure" in body and body["structure"] not in PREFERENCES_STRUCTURES:
        return "structure 必须是 conclusion-first 或 step-by-step"
    if "mailSendDelaySeconds" in body:
        delay = body["mailSendDelaySeconds"]
        # B4：null 表示清除偏好、回退到环境变量 MAIL_SEND_DELAY_SECONDS。
        if delay is not None:
            if isinstance(delay, bool) or not isinstance(delay, (int, float)):
                return "mailSendDelaySeconds 必须是数字"
            if not math.isfinite(float(delay)) or float(delay) < 0:
                return "mailSendDelaySeconds 必须是大于等于 0 的有限数字"
            if float(delay) > MAX_MAIL_SEND_DELAY_SECONDS:
                limit = int(MAX_MAIL_SEND_DELAY_SECONDS)
                return f"mailSendDelaySeconds 不能超过 {limit} 秒"
    if "parkUnconfirmedActions" in body:
        flag = body["parkUnconfirmedActions"]
        # null 表示清除偏好、回退到默认 true。
        if flag is not None and not isinstance(flag, bool):
            return "parkUnconfirmedActions 必须是布尔值"
    if "extra" in body:
        extra = body["extra"]
        if not isinstance(extra, dict):
            return "extra 必须是对象"
        if len(extra) > MAX_PREFERENCE_EXTRA_KEYS:
            return f"extra 最多包含 {MAX_PREFERENCE_EXTRA_KEYS} 个键"
        for key, value in extra.items():
            if not isinstance(key, str):
                return "extra 的键必须是字符串"
            if isinstance(value, float) and not math.isfinite(value):
                return f"extra.{key} 必须是有限数字"
            if not isinstance(value, (str, bool, int, float)):
                return f"extra.{key} 必须是字符串、数字或布尔值"
    return None


def _apply_preferences_patch(updates: dict[str, Any]) -> dict[str, Any]:
    """把局部更新合并进当前偏好并持久化，返回合并结果。

    ``save_preferences`` 写入失败只记录日志、不抛出异常，因此这里回读一次，
    确认请求的字段确实落盘；否则抛出 ``RuntimeError`` 让接口返回 502。
    """
    from agent import memory as agent_memory

    with _PREFERENCES_WRITE_LOCK:
        merged = dict(agent_memory.load_preferences())
        for field, value in updates.items():
            if value is None:
                # B4：null 表示清除该偏好（回退到默认值/环境变量）。
                merged.pop(field, None)
            else:
                merged[field] = value
        agent_memory.save_preferences(merged)
        stored = agent_memory.load_preferences()
        if any(stored.get(field) != merged.get(field) for field in updates):
            raise RuntimeError("偏好文件写入未生效")
    return merged


def _lan_ip() -> str:
    """取本机局域网 IP（UDP connect 8.8.8.8 的惯用法；不发包）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return "0.0.0.0"
    finally:
        sock.close()


def _mobile_enabled(cli_flag: bool) -> bool:
    if cli_flag:
        return True
    raw = os.getenv("MOBILE_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _mobile_port(cli_port: int | None) -> int:
    if cli_port is not None:
        return max(0, int(cli_port))
    raw = os.getenv("MOBILE_PORT", "").strip()
    if not raw:
        return 8787
    try:
        return max(0, int(raw))
    except ValueError:
        return 8787
