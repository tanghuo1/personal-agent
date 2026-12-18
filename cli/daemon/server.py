"""Loopback-only Starlette WebSocket transport for the desktop daemon."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import importlib.metadata
import json
import logging
import math
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from agent import config as agent_config
from agent.commands_core import COMMANDS

from agent import project_rules, provider
from agent.config import get_settings

# 兼容既有测试/调用方：规则文件白名单与上限由共享模块定义。
PROJECT_RULE_FILES = project_rules.PROJECT_RULE_FILES
MAX_PROJECT_RULE_BYTES = project_rules.MAX_PROJECT_RULE_BYTES

from . import protocol
from . import mobile as mobile_ui
from .approvals import ApprovalRegistry
from .events import EventHub
from .runtime import (
    BusyError,
    RequestConflictError,
    Runtime,
    validate_session_id,
)
from .store import HistoryRestoreError, Store
from .token_perms import restrict_token_file
from .schedule import ScheduleStore, parse_cron
from .automation import AutomationRunner
from . import notifications as notifications_store
from . import briefing_preset as briefing_preset_store
from . import actions as actions_store
from . import mail_queue as mail_queue_store
from . import transcribe

logger = logging.getLogger(__name__)


def _package_version() -> str:
    """安装版本；源码态未安装元数据时给一个稳定的非空值。"""
    try:
        return importlib.metadata.version("personal-agent-cli")
    except Exception:  # noqa: BLE001 - version metadata damage must not break serve
        logger.exception("读取安装版本失败，回退 0.0.0")
        return "0.0.0"


#: /api/health 的版本字段；在导入时读取一次，请求路径不做文件/网络 I/O。
DAEMON_VERSION = _package_version()

# A single socket may watch this many sessions at most; beyond that the
# connection is a misbehaving client and must not keep the daemon busy.
MAX_SUBSCRIPTIONS_PER_CONNECTION = 64

#: 单次订阅最多补发多少条历史事件。会话事件是追加式的，客户端每次启动都会从
#: lastSeq=0 重新订阅；不设上限时，一个跑了一年的会话会把整条事件流一次性推给
#: 浏览器。超出窗口时只补发「最近」的 MAX_REPLAY_EVENTS 条，并在 snapshot 里
#: 用 ``truncatedBeforeSeq`` 告知前端更早的历史被省略。
MAX_REPLAY_EVENTS = 2000

#: 关键事件：sink 投递失败时不能静默丢弃，必须走兜底通道。
#: - turn.end：丢了客户端会永远显示「生成中」；
#: - approval.request：丢了用户只能干等审批超时；
#: - error：丢了本轮失败对用户完全不可见。
_CRITICAL_EVENT_NAMES = frozenset(
    {
        protocol.EVENT_TURN_END,
        protocol.EVENT_APPROVAL_REQUEST,
        protocol.EVENT_ERROR,
    }
)

# A user-visible session title is a label, not a document: keep it short.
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
PREFERENCES_FIELDS = ("name", "tone", "persona", "reply_length", "structure", "extra")
PREFERENCES_PERSONAS = ("companion", "assistant", "analyst", "coach")
PREFERENCES_REPLY_LENGTHS = ("concise", "detailed")
PREFERENCES_STRUCTURES = ("conclusion-first", "step-by-step")
MAX_PREFERENCE_NAME_LENGTH = 40
MAX_PREFERENCE_TONE_LENGTH = 200
MAX_PREFERENCE_EXTRA_KEYS = 20

# 偏好的读-合并-写必须在一次请求内完成；并发 PATCH 会互相覆盖，用锁串行化。
_PREFERENCES_WRITE_LOCK = threading.Lock()


@dataclass(slots=True)
class DaemonConfig:
    data_dir: Path
    web_dir: Path | None = None
    token: str | None = None
    approval_timeout: float = 60.0
    schedule_tick_seconds: float = 30.0
    mail_queue_tick_seconds: float = 1.0


def _config(value: DaemonConfig | str | Path | dict[str, Any] | None) -> DaemonConfig:
    if isinstance(value, DaemonConfig):
        value.data_dir = Path(value.data_dir)
        if value.web_dir is not None:
            value.web_dir = Path(value.web_dir)
        return value
    if isinstance(value, (str, Path)):
        return DaemonConfig(Path(value))
    if isinstance(value, dict):
        values = dict(value)
        if "data_dir" not in values:
            values["data_dir"] = get_settings().data_dir
        values["data_dir"] = Path(values["data_dir"])
        if values.get("web_dir") is not None:
            values["web_dir"] = Path(values["web_dir"])
        return DaemonConfig(**values)
    return DaemonConfig(get_settings().data_dir)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _resolve_web_dir(config: DaemonConfig) -> Path:
    if config.web_dir is not None:
        return config.web_dir
    override = os.getenv("PERSONAL_AGENT_WEB_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    candidates = [config.data_dir / "web"]
    if agent_config.is_frozen():
        candidates.append(Path(sys.executable).resolve().parent / "web")
    candidates.append(agent_config.PROJECT_ROOT / "desktop" / "dist")
    return next((candidate for candidate in candidates if candidate.is_dir()), candidates[0])


def _token_matches(supplied: str, expected: str) -> bool:
    """Constant-time token check that tolerates non-ASCII input."""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


#: 显式列出的公开路径：无需 x-pa-token 即可访问。
#: 其余 /api/* 路径（含 /api/health）一律由 TokenAuthMiddleware 鉴权；
#: 非 /api 路径是桌面端静态资源与占位页，同样放行。
PUBLIC_AUTH_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/api/commands",
        "/api/mail/presets",
    }
)


class TokenAuthMiddleware:
    """HTTP 请求的 x-pa-token 鉴权中间件（ASGI，WebSocket 走 hello 握手鉴权）。"""

    def __init__(
        self,
        app: Any,
        *,
        token: str,
        public_paths: frozenset[str] = PUBLIC_AUTH_PATHS,
    ) -> None:
        self.app = app
        self.token = token
        self.public_paths = frozenset(public_paths)

    def _is_public(self, path: str) -> bool:
        if path in self.public_paths:
            return True
        if path.startswith("/api/"):
            return False
        # 非 /api 路径：前端静态资源 / 占位页；含 .. 的路径不放行。
        return ".." not in path.split("/")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "/")
        if self._is_public(path):
            await self.app(scope, receive, send)
            return
        supplied = ""
        for name, value in scope.get("headers") or []:
            if name.lower() == b"x-pa-token":
                supplied = value.decode("latin-1")
                break
        if not _token_matches(supplied, self.token):
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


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


def _checked_session_id(session_id: Any) -> str:
    """Validate a client-supplied session id; reject with ``bad_message``."""
    if not isinstance(session_id, str):
        raise protocol.ProtocolError(
            "sessionId must be a string", protocol.ERROR_BAD_MESSAGE
        )
    try:
        return validate_session_id(session_id)
    except ValueError as exc:
        raise protocol.ProtocolError(str(exc), protocol.ERROR_BAD_MESSAGE) from exc


def _load_or_create_token(daemon_dir: Path, supplied: str | None) -> str:
    path = daemon_dir / "token"
    if supplied is not None:
        token = supplied
    else:
        try:
            token = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            token = ""
        if not token:
            token = secrets.token_urlsafe(32)
    _atomic_write(path, token + "\n")
    # L6：Windows 上收紧 token 文件 ACL（非 Windows 跳过，失败只警告）。
    restrict_token_file(path)
    return token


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
        merged.update(updates)
        agent_memory.save_preferences(merged)
        stored = agent_memory.load_preferences()
        if any(stored.get(field) != merged.get(field) for field in updates):
            raise RuntimeError("偏好文件写入未生效")
    return merged


class Daemon:
    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.daemon_dir = config.data_dir / "daemon"
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.token = _load_or_create_token(self.daemon_dir, config.token)
        (self.daemon_dir / "token").chmod(0o600)
        self.runtime_id = uuid.uuid4().hex
        self.epoch = int(time.time())
        self.store = Store(config.data_dir)
        self.schedules = ScheduleStore(self.store.db_path)
        # F12：启动时恢复延迟发信队列（已过点的标记为重启补发）。
        try:
            overdue = mail_queue_store.recover_on_startup()
            if overdue:
                logger.info("重启恢复：%d 封延迟邮件已过发送时间，将立即发出", overdue)
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻止 daemon 启动
            logger.warning("启动恢复发信队列失败：%s", exc)
        # F11：启动时清理超过 90 天的操作记录。
        try:
            actions_store.purge_expired()
        except Exception as exc:  # noqa: BLE001 - 清理失败不阻止 daemon 启动
            logger.warning("启动清理过期操作记录失败：%s", exc)
        # Turns left "running" belong to a process that died: close them
        # before anything looks at the session, or the session looks busy
        # forever.
        self.recovered_turns = self.store.recover_running_turns()
        if self.recovered_turns:
            logger.warning(
                "Recovered %d turn(s) left running by a previous daemon",
                self.recovered_turns,
            )
            # F7：为每个被恢复的会话写一条通知，提示用户说「继续」接手。
            latest_pending: dict[str, dict[str, Any]] = {}
            for item in self.store.recovered_checkpoints:
                latest_pending[str(item["session_id"])] = item["pending"]
            for session_id, pending in latest_pending.items():
                blocked = str(pending.get("blockedAt") or "未知步骤")
                try:
                    notifications_store.add_notification(
                        "上次任务被中断",
                        f"上次中断在 {blocked}，说『继续』即可接着做",
                        "recovery",
                        session_id,
                        db_path=self.store.db_path,
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败不阻止启动
                    logger.warning(
                        "写入崩溃恢复通知失败（session=%s）：%s", session_id, exc
                    )
        self.events = EventHub(self.store)
        self.approvals = ApprovalRegistry()
        self._models_lock = threading.Lock()
        self._models_cache: list[dict[str, Any]] | None = None
        self._models_expires = 0.0
        self.runtime = Runtime(
            self.store,
            self.events,
            self.approvals,
            data_dir=config.data_dir,
            approval_timeout=config.approval_timeout,
        )
        # L5：每天首次启动把 DATA_DIR 打包到 backups/YYYY-MM-DD.zip（保留 7 份）。
        try:
            from .backups import create_daily_backup

            self.backup_path = create_daily_backup(config.data_dir)
        except Exception as exc:  # noqa: BLE001 - 备份失败不能阻止 daemon 启动
            self.backup_path = None
            logger.warning("每日备份启动钩子失败（已忽略）：%s", exc)

    def model_catalog(self) -> list[dict[str, Any]]:
        """P1: normalized Magpie catalog, cached for 60 seconds."""
        now = time.monotonic()
        with self._models_lock:
            if self._models_cache is not None and now < self._models_expires:
                return [dict(item) for item in self._models_cache]
            details = provider.list_model_details()
            models = [
                {
                    "id": detail["id"],
                    "displayName": detail.get("display_name") or detail["id"],
                    "contextWindow": detail.get("context_window"),
                    "maxOutputTokens": detail.get("max_output"),
                    "reasoning": None,
                    "toolCall": None,
                }
                for detail in details
            ]
            self._models_cache = models
            self._models_expires = now + 60.0
            return [dict(item) for item in models]

    async def tick_schedules(self, now: float | None = None) -> int:
        """Fire due schedules once; busy sessions are deferred, never queued."""
        current = float(now if now is not None else time.time())
        due = await asyncio.to_thread(self.schedules.due, current)
        fired = 0
        for item in due:
            schedule_id = str(item["id"])
            session_id = str(item["session_id"])
            if self.runtime.is_streaming(session_id):
                # 会话已有回合在跑：跳过本轮，推进到下一个 cron 时刻，
                # 不等待、不排队，避免堆积。
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                logger.info(
                    "定时任务跳过（会话正在运行）：schedule=%s session=%s",
                    schedule_id,
                    session_id,
                )
                continue
            request_id = f"sched-{schedule_id}-{int(current)}"
            agent_schedule = (
                str(item.get("created_by") or "user") == "agent"
            )
            try:
                last_seq = await asyncio.to_thread(
                    self.events.last_seq, session_id
                )
                turn = await asyncio.to_thread(
                    self.runtime.start_turn,
                    session_id,
                    request_id,
                    str(item["prompt"]),
                    permission_mode=(
                        agent_config.PERMISSION_MODE_ASK
                        if agent_schedule
                        else None
                    ),
                    schedule_id=schedule_id,
                    agent_schedule=agent_schedule,
                    persist_permission=not agent_schedule,
                )
            except BusyError:
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                logger.info(
                    "定时任务跳过（start_turn 忙）：schedule=%s session=%s",
                    schedule_id,
                    session_id,
                )
                continue
            except Exception as exc:  # noqa: BLE001 - scheduler must keep running
                logger.warning(
                    "定时任务触发失败（schedule=%s）：%s", schedule_id, exc
                )
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                continue

            try:
                await asyncio.to_thread(
                    self.schedules.mark_fired, schedule_id, current
                )
            except Exception:  # noqa: BLE001 - bookkeeping must not stop the tick
                logger.exception(
                    "定时任务推进 next_run 失败（schedule=%s）", schedule_id
                )

            turn_id = str(turn.get("id") or turn.get("turnId") or "")
            if turn_id:
                try:
                    self.events.publish(
                        session_id,
                        turn_id,
                        protocol.EVENT_SCHEDULE_FIRED,
                        {
                            "scheduleId": schedule_id,
                            "turnId": turn_id,
                            "sessionId": session_id,
                        },
                    )
                except Exception:  # noqa: BLE001 - event failure must not stop the tick
                    logger.exception(
                        "发布 schedule.fired 失败（schedule=%s）", schedule_id
                    )
                self._watch_schedule_turn(
                    session_id,
                    turn_id,
                    self._schedule_notification_title(item),
                    last_seq,
                    schedule_id=schedule_id,
                    source=str(item.get("source") or ""),
                )
            fired += 1
        return fired

    @staticmethod
    def _schedule_notification_title(item: dict[str, Any]) -> str:
        """通知标题：优先任务名，否则回退到提示词摘要。"""
        name = str(item.get("name") or "").strip()
        if name:
            return name
        prompt = str(item.get("prompt") or "").strip()
        if prompt:
            return prompt[:80]
        return "定时任务"

    def _watch_schedule_turn(
        self,
        session_id: str,
        turn_id: str,
        title: str,
        after_seq: int,
        schedule_id: str | None = None,
        source: str = "",
    ) -> None:
        """等该定时回合的终态事件（turn.end）后写一条通知。

        用 ``subscribe_replay`` 从启动前的游标补发，避免回合在订阅前就
        结束导致漏掉通知；写入通知失败只记日志，不影响调度。
        预置早报（``preset:briefing``）判定「今日无事」时只写通知中心，
        标记 ``silent`` 不弹系统通知。
        """
        state: dict[str, Any] = {
            "done": False,
            "lock": threading.Lock(),
            "unsubscribe": None,
        }

        def deliver(event_data: dict[str, Any]) -> None:
            summary = str(event_data.get("reply") or "").strip()
            if not summary:
                summary = str(event_data.get("message") or "").strip()
            if not summary:
                status = str(event_data.get("status") or "").strip()
                summary = f"状态：{status}" if status else ""
            body = summary[:200]
            silent = (
                source == briefing_preset_store.PRESET_SOURCE
                and briefing_preset_store.is_briefing_quiet(summary)
            )

            def _record() -> None:
                try:
                    notifications_store.add_notification(
                        title,
                        body,
                        "schedule",
                        session_id,
                        schedule_id=schedule_id,
                        silent=silent,
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败只记日志
                    logger.warning(
                        "定时任务通知写入失败（session=%s turn=%s）：%s",
                        session_id,
                        turn_id,
                        exc,
                    )

            try:
                threading.Thread(
                    target=_record,
                    name=f"schedule-notify-{turn_id[:8]}",
                    daemon=True,
                ).start()
            except Exception as exc:  # noqa: BLE001 - 线程启动失败只记日志
                logger.warning("定时任务通知线程启动失败：%s", exc)

        def on_event(event: dict[str, Any]) -> None:
            if event.get("name") != protocol.EVENT_TURN_END:
                return
            if str(event.get("turnId") or "") != turn_id:
                return
            with state["lock"]:
                if state["done"]:
                    return
                state["done"] = True
            unsubscribe = state.get("unsubscribe")
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:  # noqa: BLE001
                    pass
            data = event.get("data")
            deliver(data if isinstance(data, dict) else {})

        try:
            backlog, unsubscribe = self.events.subscribe_replay(
                session_id, after_seq, on_event
            )
        except Exception as exc:  # noqa: BLE001 - 订阅失败只记日志
            logger.warning(
                "定时任务通知订阅失败（session=%s turn=%s）：%s",
                session_id,
                turn_id,
                exc,
            )
            return
        state["unsubscribe"] = unsubscribe
        for event in backlog:
            on_event(event)
        if state["done"]:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                pass

    async def run_schedule_loop(self) -> None:
        """Background loop started by the app lifespan; cancellable on shutdown."""
        interval = max(
            0.05, float(self.config.schedule_tick_seconds or 30.0)
        )
        # 先等一个间隔再扫：刚启动时不要和临时目录初始化/测试清理争用
        # SQLite 文件句柄；之后每 interval 扫一次。
        await asyncio.sleep(interval)
        while True:
            try:
                fired = await self.tick_schedules()
                if fired:
                    logger.info("定时任务本轮触发 %d 条", fired)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - scheduler must survive a bad tick
                logger.exception("定时任务 tick 失败（已忽略）")
            await asyncio.sleep(interval)

    async def tick_mail_queue(self, now: float | None = None) -> list[dict[str, Any]]:
        """F12：发送所有已到点的延迟邮件（单封失败不影响后续项）。"""
        return await asyncio.to_thread(mail_queue_store.process_due, now)

    async def run_mail_queue_loop(self) -> None:
        """F12 延迟发信循环：启动立即扫一次（恢复已过点项），之后按间隔轮询。"""
        interval = max(
            0.05, float(self.config.mail_queue_tick_seconds or 1.0)
        )
        while True:
            try:
                sent = await self.tick_mail_queue()
                if sent:
                    logger.info("延迟发信队列本轮处理 %d 封", len(sent))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 队列循环必须存活
                logger.exception("延迟发信 tick 失败（已忽略）")
            await asyncio.sleep(interval)

    def close(self) -> None:
        self.runtime.close()


class _SessionStream:
    """Per-session delivery with an ordering barrier for replays.

    The agent thread calls :meth:`offer` from outside the event loop, so live
    events are buffered while a replay is in flight. Without that barrier a
    live event could overtake the backlog it is supposed to follow, and a
    client that dedups by ``(sessionId, seq)`` would then drop the backlog
    entries it never saw.

    The sink never blocks (it only queues onto the event loop), so the lock
    can be held across a delivery to keep the per-session order intact.
    """

    def __init__(
        self,
        sink: Callable[[dict[str, Any]], None],
        *,
        fallback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._sink = sink
        # 关键事件的兜底通道：sink 失败时由调用方直接写传输层队列。
        self._fallback = fallback
        self._pending: list[dict[str, Any]] = []
        self._held = True
        self._closed = False

    def offer(self, event: dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                return
            if self._held:
                self._pending.append(event)
                return
            self._deliver(event)

    def hold(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._held = True

    def release(self, min_seq: int = 0) -> None:
        """Resume live delivery; drop events already covered by the replay."""
        with self._lock:
            if self._closed:
                self._pending = []
                return
            self._held = False
            pending = self._pending
            self._pending = []
            for event in pending:
                if int(event.get("seq", 0)) > min_seq:
                    self._deliver(event)

    def close(self) -> None:
        """Stop delivery permanently.

        An event that is already in flight when the client unsubscribes must
        not reach the socket: the client considers the session closed and
        would apply a stale event to a session it no longer watches.
        """
        with self._lock:
            self._closed = True
            self._held = True
            self._pending = []

    def _deliver(self, event: dict[str, Any]) -> None:
        try:
            self._sink(event)
        except Exception as exc:  # noqa: BLE001 - a dead client must not stop a turn
            name = event.get("name")
            logger.warning(
                "事件投递失败 session=%s seq=%s name=%s error=%r",
                event.get("sessionId"),
                event.get("seq"),
                name,
                exc,
            )
            if name not in _CRITICAL_EVENT_NAMES:
                return
            if self._fallback is None:
                logger.error(
                    "关键事件投递失败且无兜底通道 session=%s seq=%s name=%s",
                    event.get("sessionId"),
                    event.get("seq"),
                    name,
                )
                return
            try:
                self._fallback(event)
            except Exception:  # noqa: BLE001 - 兜底也失败时必须留下 error 日志
                logger.error(
                    "关键事件兜底投递失败 session=%s seq=%s name=%s；"
                    "客户端可能收不到该事件",
                    event.get("sessionId"),
                    event.get("seq"),
                    name,
                    exc_info=True,
                )


class Connection:
    """One authenticated socket; all writes pass through one asyncio queue."""

    def __init__(self, daemon: Daemon, websocket: WebSocket) -> None:
        self.daemon = daemon
        self.websocket = websocket
        self.loop = asyncio.get_running_loop()
        self.outgoing: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.subscriptions: dict[str, _SessionStream] = {}
        self._unsubscribers: dict[str, Callable[[], None]] = {}

    def send(self, message: dict[str, Any]) -> None:
        protocol.validate_server_message(message)
        self.outgoing.put_nowait(message)

    def send_threadsafe(self, message: dict[str, Any]) -> None:
        # Validate on the calling thread so a malformed message raises in the
        # sink and can trigger the critical-event fallback; validation inside
        # a call_soon_threadsafe callback would only be logged by asyncio.
        protocol.validate_server_message(message)
        self.loop.call_soon_threadsafe(self.outgoing.put_nowait, message)

    async def writer(self) -> None:
        while (message := await self.outgoing.get()) is not None:
            await self.websocket.send_text(protocol.dumps(message))

    def _emit_event(self, event: dict[str, Any]) -> None:
        if event["name"] == protocol.EVENT_APPROVAL_REQUEST:
            data = event["data"]
            request = protocol.approval_request(
                data["id"],
                data["tool"],
                data.get("params"),
                risk=data.get("risk"),
                session_id=event.get("sessionId"),
                preview=data.get("preview"),
            )
            self.send_threadsafe(request)
        self.send_threadsafe(event)

    def _emit_critical_fallback(self, event: dict[str, Any]) -> None:
        """Queue a minimal copy of a critical event on the writer queue.

        Only called after :meth:`_emit_event` raised. It intentionally does
        not touch ``_emit_event`` or ``send()`` again (either may be the
        failing path); it builds the frame with the protocol constructors and
        hands it straight to the connection's outgoing queue.
        """
        name = event.get("name")
        session_id = event.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("critical event without sessionId")
        seq = event.get("seq")
        seq = seq if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1 else 1
        turn_id = event.get("turnId")
        turn_id = turn_id if isinstance(turn_id, str) else ""
        ts = event.get("ts")
        ts = ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None
        data = event.get("data")
        data = data if isinstance(data, dict) else {}

        if name == protocol.EVENT_APPROVAL_REQUEST:
            approval_id = data.get("id")
            tool = data.get("tool")
            if not isinstance(approval_id, str) or not approval_id or not isinstance(tool, str):
                raise ValueError("approval.request data cannot be rebuilt")
            params = data.get("params")
            message = protocol.approval_request(
                approval_id,
                tool,
                params if isinstance(params, dict) else {},
                risk=data.get("risk") if isinstance(data.get("risk"), str) else None,
                session_id=session_id,
            )
        elif name == protocol.EVENT_TURN_END:
            status = data.get("status")
            message = protocol.event(
                seq,
                turn_id,
                name,
                {"status": status if isinstance(status, str) else "error"},
                ts=ts,
                session_id=session_id,
            )
        elif name == protocol.EVENT_ERROR:
            text = data.get("message")
            message = protocol.event(
                seq,
                turn_id,
                name,
                {"message": text if isinstance(text, str) else "本轮执行失败"},
                ts=ts,
                session_id=session_id,
            )
        else:
            return
        # Bypass send(): the queue is the writer's only input, and the frame
        # was built by protocol constructors so it is shape-valid already.
        self.loop.call_soon_threadsafe(self.outgoing.put_nowait, message)

    def _replay_backlog(
        self, session_id: str, after_seq: int
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Read the bounded replay window and report where it was cut.

        ``store.list_events(limit=...)`` returns the *newest* ``limit`` events
        after ``after_seq`` (ascending). ``truncatedBeforeSeq`` is the seq of
        the first event actually replayed: every event with a smaller seq was
        left out of this subscription. ``None`` means nothing was cut.
        """
        after = max(0, int(after_seq))
        backlog = self.daemon.store.list_events(
            session_id, after, limit=MAX_REPLAY_EVENTS
        )
        truncated_before: int | None = None
        if len(backlog) >= MAX_REPLAY_EVENTS:
            first_seq = int(backlog[0]["seq"])
            if first_seq > after + 1:
                truncated_before = first_seq
        return backlog, truncated_before

    def subscribe(self, session_id: str, after_seq: int = 0) -> None:
        """Subscribe to a session: snapshot first, then the missing events.

        Idempotent: an already-subscribed session keeps its single live
        registration but still replays the requested window (clients drop
        duplicates by ``(sessionId, seq)``). The replay is bounded to
        ``MAX_REPLAY_EVENTS``; the snapshot's ``truncatedBeforeSeq`` says
        where the window starts when older history was omitted.
        """
        stream = self.subscriptions.get(session_id)
        if stream is None:
            if len(self.subscriptions) >= MAX_SUBSCRIPTIONS_PER_CONNECTION:
                raise protocol.ProtocolError(
                    f"Too many subscriptions (max {MAX_SUBSCRIPTIONS_PER_CONNECTION})",
                    protocol.ERROR_BAD_MESSAGE,
                )
            stream = _SessionStream(
                self._emit_event, fallback=self._emit_critical_fallback
            )
            self.subscriptions[session_id] = stream
            stream.hold()
            # Register before reading the backlog: events published while the
            # read runs are buffered by hold() and deduped by seq in release(),
            # so a bounded read cannot lose live events.
            self._unsubscribers[session_id] = self.daemon.events.subscribe(
                session_id, stream.offer
            )
            try:
                backlog, truncated_before = self._replay_backlog(session_id, after_seq)
            except BaseException:
                self.unsubscribe(session_id)
                raise
        else:
            stream.hold()
            backlog, truncated_before = self._replay_backlog(session_id, after_seq)
        self.send(
            self.snapshot(session_id, truncated_before_seq=truncated_before)
        )
        for event in backlog:
            self.send(event)
        last_seq = max((int(event["seq"]) for event in backlog), default=0)
        stream.release(last_seq)

    def unsubscribe(self, session_id: str) -> bool:
        """Drop one session subscription; an unknown session is a no-op."""
        remove = self._unsubscribers.pop(session_id, None)
        stream = self.subscriptions.pop(session_id, None)
        if stream is not None:
            # Close first: an event that is in flight right now must not
            # reach the socket after the client left the session.
            stream.close()
        if remove is None:
            return False
        remove()
        return True

    def close_subscriptions(self) -> None:
        """Close every stream and drop every subscription (connection gone)."""
        for stream in list(self.subscriptions.values()):
            stream.close()
        for remove in list(self._unsubscribers.values()):
            remove()
        self.subscriptions.clear()
        self._unsubscribers.clear()

    def ensure_subscription(self, session_id: str) -> None:
        """Auto-subscribe used by the prompt path.

        The prompt frame carries no cursor, so a session that is not
        subscribed yet is subscribed from the start of its backlog. An
        already-subscribed session keeps its registration untouched.
        """
        if session_id in self.subscriptions:
            return
        self.subscribe(session_id, 0)

    def snapshot(
        self, session_id: str, *, truncated_before_seq: int | None = None
    ) -> dict[str, Any]:
        session = self.daemon.store.get_session(session_id)
        state_version = int((session or {}).get("state_version", 0))
        message = protocol.snapshot(
            session_id,
            state_version=state_version,
            last_seq=self.daemon.events.last_seq(session_id),
            is_streaming=self.daemon.runtime.is_streaming(session_id),
            pending_approvals=self.daemon.approvals.pending(session_id),
        )
        # Only present when this replay dropped older history: the first seq
        # that was actually replayed. The field is omitted otherwise so the
        # response body stays backward compatible.
        if truncated_before_seq is not None:
            message["truncatedBeforeSeq"] = int(truncated_before_seq)
        return message

    async def run(self, first: dict[str, Any]) -> None:
        if not _token_matches(str(first["token"]), self.daemon.token):
            await self.websocket.send_text(
                protocol.dumps(protocol.error(protocol.ERROR_BAD_TOKEN, "Invalid daemon token"))
            )
            await self.websocket.close(code=1008)
            return
        session_id = first.get("sessionId")
        last_seq = first.get("lastSeq", 0)
        if not isinstance(last_seq, int) or isinstance(last_seq, bool) or last_seq < 0:
            await self.websocket.send_text(
                protocol.dumps(protocol.error(protocol.ERROR_BAD_MESSAGE, "Invalid hello cursor"))
            )
            await self.websocket.close(code=1008)
            return
        if session_id is not None:
            try:
                session_id = _checked_session_id(session_id)
            except protocol.ProtocolError as exc:
                await self.websocket.send_text(
                    protocol.dumps(protocol.error(exc.code, str(exc)))
                )
                await self.websocket.close(code=1008)
                return
        writer = asyncio.create_task(self.writer())
        try:
            self.send(protocol.welcome(self.daemon.runtime_id, self.daemon.epoch))
            # The handshake never creates a session: a client that only
            # connects must not leave a phantom session behind. A client that
            # resumes a session subscribes to it explicitly.
            if session_id is not None:
                try:
                    self.subscribe(session_id, last_seq)
                except protocol.ProtocolError as exc:
                    self.send(protocol.error(exc.code, str(exc)))
            while True:
                raw = await self.websocket.receive_text()
                try:
                    message = protocol.validate_client_message(protocol.loads(raw))
                    await self.handle(message)
                except protocol.ProtocolError as exc:
                    self.send(protocol.error(exc.code, str(exc)))
                except Exception as exc:  # noqa: BLE001 - keep the transport alive
                    logger.exception("处理 WebSocket 消息失败")
                    self.send(protocol.error(protocol.ERROR_INTERNAL, str(exc)))
        except WebSocketDisconnect:
            pass
        finally:
            self.close_subscriptions()
            await self.outgoing.put(None)
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await writer

    async def handle(self, message: dict[str, Any]) -> None:
        kind = message["type"]
        if kind == protocol.CLIENT_PROMPT:
            request_id = message["requestId"]
            try:
                session_id = _checked_session_id(message["sessionId"])
            except protocol.ProtocolError as exc:
                raw_session_id = message.get("sessionId")
                self.send(
                    protocol.receipt(
                        request_id,
                        protocol.RECEIPT_REJECTED,
                        message=str(exc),
                        session_id=raw_session_id if isinstance(raw_session_id, str) else None,
                    )
                )
                self.send(protocol.error(exc.code, str(exc), request_id=request_id))
                return
            try:
                self.ensure_subscription(session_id)
            except protocol.ProtocolError as exc:
                self.send(
                    protocol.receipt(
                        request_id,
                        protocol.RECEIPT_REJECTED,
                        message=str(exc),
                        session_id=session_id,
                    )
                )
                self.send(protocol.error(exc.code, str(exc), request_id=request_id))
                return
            try:
                turn = self.daemon.runtime.start_turn(
                    session_id,
                    request_id,
                    message["text"],
                    model=message.get("model"),
                    permission_mode=message.get("permission"),
                    mode=message.get("mode", "normal"),
                )
            except RequestConflictError as exc:
                # The requestId was already used with another payload: the old
                # run is NOT returned, and the receipt is rejected so the
                # client stops waiting instead of showing an unrelated turn.
                self.send(
                    protocol.receipt(
                        request_id,
                        protocol.RECEIPT_REJECTED,
                        message=(
                            "requestId was already used with a different "
                            "request; send a new requestId"
                        ),
                        session_id=session_id,
                    )
                )
                self.send(
                    protocol.error(exc.code, str(exc), request_id=request_id)
                )
                return
            except BusyError:
                self.send(
                    protocol.receipt(
                        request_id,
                        protocol.RECEIPT_REJECTED,
                        message="Session already has an active turn",
                        session_id=session_id,
                    )
                )
                self.send(protocol.error(protocol.ERROR_BUSY, "Session is busy", request_id=request_id))
                return
            except ValueError as exc:
                self.send(
                    protocol.receipt(
                        request_id,
                        protocol.RECEIPT_REJECTED,
                        message=str(exc),
                        session_id=session_id,
                    )
                )
                return
            self.send(
                protocol.receipt(
                    request_id, protocol.RECEIPT_ACCEPTED, session_id=session_id
                )
            )
            # Include the turn id without changing the frozen receipt contract by
            # relying on turn.start, which is published by the worker immediately.
            _ = turn
        elif kind == protocol.CLIENT_ABORT:
            accepted = self.daemon.runtime.abort(message["sessionId"], message["requestId"])
            self.send(
                protocol.receipt(
                    message["requestId"],
                    protocol.RECEIPT_ACCEPTED if accepted else protocol.RECEIPT_REJECTED,
                    message=None if accepted else "No matching active turn",
                    session_id=message["sessionId"],
                )
            )
        elif kind == protocol.CLIENT_APPROVAL_RESPOND:
            approval_id = message["id"]
            # ``allow_always`` is accepted for protocol compatibility only:
            # it is downgraded to a single-call grant and never persisted as
            # an always grant.
            decision = protocol.effective_approval_decision(message["decision"])
            if not self.daemon.approvals.resolve(approval_id, decision):
                self.send(protocol.error(protocol.ERROR_BAD_MESSAGE, "Unknown or resolved approval"))
                return
            self.daemon.store.resolve_approval(approval_id, decision)
        elif kind == protocol.CLIENT_SUBSCRIBE:
            session_id = _checked_session_id(message["sessionId"])
            self.subscribe(session_id, int(message.get("lastSeq", 0)))
        elif kind == protocol.CLIENT_UNSUBSCRIBE:
            # The frozen frame carries no requestId, so the session id doubles
            # as the receipt correlation key (a client may still add one).
            session_id = _checked_session_id(message["sessionId"])
            self.unsubscribe(session_id)
            request_id = message.get("requestId") or session_id
            self.send(
                protocol.receipt(
                    request_id, protocol.RECEIPT_ACCEPTED, session_id=session_id
                )
            )
        else:
            raise protocol.ProtocolError("hello must be the first and only handshake")


def _automation_on_event(kind: str, payload: dict[str, Any]) -> None:
    """本地自动化事件出口：写日志并弹桌面通知（由 lifespan 注入 runner）。"""
    if kind == "briefing":
        title = "每日早报"
        body = str(payload.get("text") or "")
    elif kind == "watch_check":
        title = "监控变化"
        changed = payload.get("changed") or []
        body = f"{len(changed)} 个监控项有变化"
    elif kind == "gateway_check":
        title = "网关巡检"
        available = payload.get("ok") or []
        failed = payload.get("failed") or []
        body = f"网关：当前可用 {len(available)}，{len(failed)} 失败"
    else:
        title = "本地自动化"
        body = str(payload.get("message") or kind)
    logger.info(
        "本地自动化事件 kind=%s body=%s", kind, " ".join(body.split())[:500]
    )
    try:
        from cli import notify

        notify.notify(title, body)
    except Exception:  # noqa: BLE001 - 通知失败不影响 daemon
        logger.exception("本地自动化通知失败：%s", kind)


def create_app(config: DaemonConfig | str | Path | dict[str, Any] | None = None) -> Starlette:
    daemon = Daemon(_config(config))

    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        connection = Connection(daemon, websocket)
        try:
            raw = await websocket.receive_text()
            first = protocol.validate_client_message(protocol.loads(raw))
            if first["type"] != protocol.CLIENT_HELLO:
                raise protocol.ProtocolError("First frame must be hello")
        except WebSocketDisconnect:
            return
        except protocol.ProtocolError as exc:
            await websocket.send_text(protocol.dumps(protocol.error(exc.code, str(exc))))
            await websocket.close(code=1008)
            return
        await connection.run(first)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        scheduler_task = asyncio.create_task(
            daemon.run_schedule_loop(), name="daemon-schedule-loop"
        )
        mail_queue_task = asyncio.create_task(
            daemon.run_mail_queue_loop(), name="daemon-mail-queue-loop"
        )
        automation_task: asyncio.Task[None] | None = None
        if agent_config.get_automation_enabled():
            automation = AutomationRunner(
                cron_parser=parse_cron,
                now_fn=time.time,
                on_event=_automation_on_event,
                data_dir=daemon.config.data_dir,
            )
            automation_task = asyncio.create_task(
                automation.run(), name="daemon-automation-loop"
            )
        try:
            yield
        finally:
            scheduler_task.cancel()
            mail_queue_task.cancel()
            if automation_task is not None:
                automation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await scheduler_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await mail_queue_task
            if automation_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await automation_task
            await asyncio.to_thread(daemon.close)

    async def health_endpoint(request: Request) -> JSONResponse:
        """CLI-P0-02: 轻量、鉴权的存活探针。

        只读进程内常量，不访问模型、文件或网络；桌面端在每次连接/重启后
        用它判定 daemon 是否真正可用。响应不含 token 或任何密钥。
        数据库迁移失败时额外带 ``migrations_warning``（可读提示），
        成功启动的响应形状保持不变。
        """
        payload = {
            "ok": True,
            "pid": os.getpid(),
            "version": DAEMON_VERSION,
            "protocol": protocol.PROTOCOL_VERSION,
        }
        warning = getattr(daemon.store, "migration_warning", None)
        if warning:
            payload["migrations_warning"] = warning
        return JSONResponse(payload)

    async def list_sessions_endpoint(request: Request) -> JSONResponse:
        include_archived = _include_archived(request)
        active_by_session = _session_active_payloads(daemon)
        sessions = [
            {
                "id": session["id"],
                "model": session["model"],
                "permissionMode": session["permission_mode"],
                "mode": session["mode"],
                "title": session["title"],
                "archived": bool(session["archived"]),
                "stateVersion": session["state_version"],
                "createdAt": session["created_at"],
                "updatedAt": session["updated_at"],
                "active": active_by_session.get(session["id"]),
            }
            for session in daemon.store.list_sessions(include_archived)
        ]
        return JSONResponse({"sessions": sessions})

    async def models_endpoint(request: Request) -> JSONResponse:
        try:
            models = await asyncio.to_thread(daemon.model_catalog)
        except provider.ProviderError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        except Exception as exc:  # noqa: BLE001 - provider failure must not crash the app
            logger.exception("读取模型目录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"models": models, "source": "magpie"})

    async def tasks_endpoint(request: Request) -> JSONResponse:
        """P3-3: background tasks known to the in-process task manager."""
        from agent import tasks as agent_tasks

        def _collect() -> tuple[list[dict[str, Any]], int]:
            manager = agent_tasks.get_manager()
            records = [_task_payload(task) for task in manager.tasks()]
            return records, int(manager.active_count)

        try:
            records, active = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - the task manager must not crash the app
            logger.exception("读取后台任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"tasks": records, "active": active})

    async def runs_endpoint(request: Request) -> JSONResponse:
        """B06: persisted run records for one session (newest first).

        ``turns`` is the durable run log; a run is one submitted prompt with
        its terminal status, reply/error, timestamps and tool budget. The
        endpoint is token-authenticated and returns no transport secrets.
        """
        raw_session_id = request.query_params.get("sessionId", "").strip()
        if not raw_session_id:
            return JSONResponse({"error": "sessionId is required"}, status_code=400)
        try:
            session_id = validate_session_id(raw_session_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        limit = DEFAULT_RUNS_LIMIT
        raw_limit = request.query_params.get("limit", "")
        if raw_limit.strip():
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse({"error": "limit must be an integer"}, status_code=400)
            if limit < 1:
                return JSONResponse({"error": "limit must be positive"}, status_code=400)
            limit = min(limit, MAX_RUNS_LIMIT)
        if await asyncio.to_thread(daemon.store.get_session, session_id) is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        try:
            turns = await asyncio.to_thread(daemon.store.list_turns, session_id, limit)
        except Exception as exc:  # noqa: BLE001 - the store must not crash the app
            logger.exception("读取运行记录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        # Tool sequences are read in one batch (chunked inside the store);
        # missing event history must degrade to [] instead of failing the list.
        turn_ids = [str(run.get("id", "")) for run in turns]
        try:
            tool_names = await asyncio.to_thread(
                daemon.store.list_tool_names_by_turns, session_id, turn_ids
            )
        except Exception as exc:  # noqa: BLE001 - run list must survive bad event data
            logger.warning("读取运行工具序列失败，返回空序列：%s", exc)
            tool_names = {}
        return JSONResponse(
            {
                "runs": [
                    _run_payload(
                        run,
                        tool_names.get(str(run.get("id", "")), []),
                    )
                    for run in turns
                ]
            }
        )

    async def list_schedules_endpoint(request: Request) -> JSONResponse:
        """P4-3: all cron schedules (newest creation order from the store)."""
        try:
            rows = await asyncio.to_thread(daemon.schedules.list)
        except Exception as exc:  # noqa: BLE001 - schedule DB must not crash the app
            logger.exception("读取定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        try:
            latest_results = await asyncio.to_thread(
                notifications_store.latest_schedule_results
            )
        except Exception as exc:  # noqa: BLE001 - 结果缺失不能拖垮列表
            logger.warning("读取定时任务最近结果失败：%s", exc)
            latest_results = {}
        return JSONResponse(
            {
                "schedules": [
                    _schedule_payload(
                        row, latest_results.get(str(row.get("id", "")))
                    )
                    for row in rows
                ]
            }
        )

    async def briefing_preset_endpoint(request: Request) -> JSONResponse:
        """F2：GET/PUT /api/briefing-preset 读取/设置每日早报预置任务。"""
        if request.method == "GET":
            try:
                state = await asyncio.to_thread(
                    briefing_preset_store.get_briefing_preset,
                    daemon.config.data_dir,
                    daemon.schedules,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("读取每日早报设置失败")
                return JSONResponse({"error": str(exc)}, status_code=502)
            row = state.get("schedule")
            return JSONResponse(
                {
                    "enabled": bool(state["enabled"]),
                    "time": str(state["time"]),
                    "schedule": _schedule_payload(row) if row else None,
                }
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            logger.exception("更新每日早报设置请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        if "enabled" not in body:
            return JSONResponse({"error": "enabled 不能为空"}, status_code=400)
        enabled = body.get("enabled")
        raw_time = body.get("time")
        try:
            state = await asyncio.to_thread(
                briefing_preset_store.set_briefing_preset,
                daemon.config.data_dir,
                daemon.schedules,
                enabled=enabled,
                time=raw_time,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            logger.exception("更新每日早报设置失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        row = state.get("schedule")
        return JSONResponse(
            {
                "enabled": bool(state["enabled"]),
                "time": str(state["time"]),
                "schedule": _schedule_payload(row) if row else None,
            }
        )

    async def create_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: create a schedule; malformed cron returns 400 with the field."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("创建定时任务请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        session_id = body.get("sessionId")
        prompt = body.get("prompt")
        cron = body.get("cron")
        name = body.get("name", "")
        if not isinstance(session_id, str) or not session_id.strip():
            return JSONResponse({"error": "sessionId 不能为空"}, status_code=400)
        try:
            session_id = validate_session_id(session_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not isinstance(prompt, str) or not prompt.strip():
            return JSONResponse({"error": "prompt 不能为空"}, status_code=400)
        if not isinstance(cron, str) or not cron.strip():
            return JSONResponse({"error": "cron 不能为空"}, status_code=400)
        if not isinstance(name, str):
            return JSONResponse({"error": "name 必须是字符串"}, status_code=400)
        try:
            row = await asyncio.to_thread(
                daemon.schedules.create,
                session_id,
                prompt,
                cron,
                name=name,
                created_by="user",
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("创建定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"schedule": _schedule_payload(row)}, status_code=201)

    async def patch_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: update enabled/prompt/cron; cron validation happens in the store."""
        schedule_id = request.path_params["schedule_id"]
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("更新定时任务请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        if not any(key in body for key in ("enabled", "prompt", "cron")):
            return JSONResponse({"error": "没有可更新字段"}, status_code=400)
        enabled = body.get("enabled") if "enabled" in body else None
        prompt = body.get("prompt") if "prompt" in body else None
        cron = body.get("cron") if "cron" in body else None
        if "enabled" in body and not isinstance(enabled, bool):
            return JSONResponse({"error": "enabled 必须是布尔值"}, status_code=400)
        if "prompt" in body and (
            not isinstance(prompt, str) or not prompt.strip()
        ):
            return JSONResponse({"error": "prompt 不能为空"}, status_code=400)
        if "cron" in body and (not isinstance(cron, str) or not cron.strip()):
            return JSONResponse({"error": "cron 不能为空"}, status_code=400)
        try:
            row = await asyncio.to_thread(
                daemon.schedules.update,
                schedule_id,
                enabled=enabled,
                prompt=prompt,
                cron=cron,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("更新定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if row is None:
            return JSONResponse({"error": "schedule not found"}, status_code=404)
        return JSONResponse({"schedule": _schedule_payload(row)})

    async def delete_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: delete one schedule; unknown id is 404."""
        schedule_id = request.path_params["schedule_id"]
        try:
            deleted = await asyncio.to_thread(
                daemon.schedules.delete, schedule_id
            )
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("删除定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not deleted:
            return JSONResponse({"error": "schedule not found"}, status_code=404)
        return JSONResponse({"deleted": schedule_id})

    async def transcribe_endpoint(request: Request) -> JSONResponse:
        """P4-5: raw audio -> text via the configured OpenAI-compatible upstream."""
        if not transcribe.is_configured():
            return JSONResponse(
                {"error": transcribe.NOT_CONFIGURED_MESSAGE}, status_code=503
            )
        try:
            data = await request.body()
        except Exception as exc:  # noqa: BLE001 - bad body is a client error
            logger.exception("读取音频请求体失败")
            return JSONResponse(
                {"error": f"读取音频失败：{exc}"}, status_code=400
            )
        content_type = request.headers.get("content-type", "")
        language = request.query_params.get("language")
        try:
            text = await asyncio.to_thread(
                transcribe.transcribe_audio,
                data,
                "",
                content_type,
                language,
            )
        except transcribe.TranscribeError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except Exception as exc:  # noqa: BLE001 - unexpected bridge failure
            logger.exception("语音转写失败")
            return JSONResponse(
                {"error": f"语音转写失败：{exc}"}, status_code=500
            )
        return JSONResponse({"text": text})

    async def mcp_status_endpoint(request: Request) -> JSONResponse:
        """P3-3: MCP server status (tools, prompts, errors)."""
        from agent import mcp_bridge

        try:
            status = await asyncio.to_thread(mcp_bridge.get_mcp_status)
        except Exception as exc:  # noqa: BLE001 - a broken MCP bridge must not crash the app
            logger.exception("读取 MCP 状态失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(_mcp_payload(status))

    async def mcp_reload_endpoint(request: Request) -> JSONResponse:
        """P3-3: restart the MCP bridge and report the resulting status."""
        from agent import mcp_bridge

        def _reload() -> dict[str, Any]:
            mcp_bridge.shutdown_mcp()
            mcp_bridge.init_mcp()
            return mcp_bridge.get_mcp_status()

        try:
            status = await asyncio.to_thread(_reload)
        except Exception as exc:  # noqa: BLE001 - a broken MCP bridge must not crash the app
            logger.exception("重载 MCP 失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(_mcp_payload(status))

    async def mcp_servers_endpoint(request: Request) -> JSONResponse:
        """P4-4: list MCP server declarations (``mcp.json``)."""
        from daemon import mcp_admin

        try:
            servers = await asyncio.to_thread(
                mcp_admin.list_servers, daemon.config.data_dir
            )
        except mcp_admin.McpAdminError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001 - a broken config must not crash the app
            logger.exception("读取 MCP 服务器列表失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"servers": servers})

    async def create_mcp_server_endpoint(request: Request) -> JSONResponse:
        """P4-4: add one MCP server declaration."""
        from daemon import mcp_admin

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - invalid JSON is a client error
            logger.exception("新增 MCP 服务器请求体解析失败")
            return JSONResponse({"error": "请求体必须是合法 JSON"}, status_code=400)
        try:
            entry = await asyncio.to_thread(
                mcp_admin.add_server, body, daemon.config.data_dir
            )
        except mcp_admin.McpAdminError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("新增 MCP 服务器失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"server": entry}, status_code=201)

    async def update_mcp_server_endpoint(request: Request) -> JSONResponse:
        """P4-4: update one MCP server declaration (no rename)."""
        from daemon import mcp_admin

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            logger.exception("更新 MCP 服务器请求体解析失败")
            return JSONResponse({"error": "请求体必须是合法 JSON"}, status_code=400)
        name = request.path_params["name"]
        try:
            entry = await asyncio.to_thread(
                mcp_admin.update_server, name, body, daemon.config.data_dir
            )
        except mcp_admin.McpAdminError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("更新 MCP 服务器失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"server": entry})

    async def delete_mcp_server_endpoint(request: Request) -> JSONResponse:
        """P4-4: delete one MCP server declaration."""
        from daemon import mcp_admin

        name = request.path_params["name"]
        try:
            removed = await asyncio.to_thread(
                mcp_admin.delete_server, name, daemon.config.data_dir
            )
        except mcp_admin.McpAdminError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("删除 MCP 服务器失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"deleted": removed.get("name") or name})

    async def test_mcp_server_endpoint(request: Request) -> JSONResponse:
        """P4-4: connect exactly one configured server and report tools."""
        from daemon import mcp_admin

        name = request.path_params["name"]
        try:
            result = await asyncio.to_thread(
                mcp_admin.test_server, name, daemon.config.data_dir
            )
        except mcp_admin.McpAdminError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001 - a failed probe is not a 500
            logger.exception("测试 MCP 服务器失败")
            return JSONResponse(
                {
                    "name": name,
                    "status": "degraded",
                    "tools": [],
                    "toolCount": 0,
                    "error": str(exc),
                }
            )
        return JSONResponse(result)

    async def tools_endpoint(request: Request) -> JSONResponse:
        """阶段 3：工具 / 技能 / 提示词清单（仅摘要，不下发正文与 handler）。"""
        from agent import skills as agent_skills
        from tools import registry as tool_registry

        def _collect() -> dict[str, Any]:
            tools: list[dict[str, Any]] = []
            for schema in tool_registry.get_tool_schemas():
                function = schema.get("function") if isinstance(schema, dict) else None
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "")
                if not name:
                    continue
                entry: dict[str, Any] = {
                    "name": name,
                    "description": str(function.get("description") or ""),
                }
                parameters = function.get("parameters")
                if isinstance(parameters, dict):
                    entry["parameters"] = parameters
                tools.append(entry)
            skills = agent_skills.scan_skills()
            prompts = agent_skills.scan_prompts()
            return {
                "tools": tools,
                "skills": [
                    {
                        "name": str(skill.name),
                        "description": str(skill.description or ""),
                        "source": str(skill.source),
                        **(
                            {
                                "installed": True,
                                "thirdParty": True,
                                "origin": str(getattr(skill, "origin", "") or ""),
                                "ref": str(getattr(skill, "origin_ref", "") or ""),
                            }
                            if getattr(skill, "third_party", False)
                            else {}
                        ),
                    }
                    for skill in skills.skills
                ],
                "prompts": [
                    {
                        "name": str(prompt.name),
                        "description": str(prompt.description or ""),
                        "source": str(prompt.source),
                    }
                    for prompt in prompts.templates
                ],
                "warnings": [str(item) for item in [*skills.warnings, *prompts.warnings]],
            }

        try:
            payload = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - a broken registry must not crash the app
            logger.exception("读取工具清单失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def skill_install_preview_endpoint(request: Request) -> JSONResponse:
        """F4：技能安装预览（只读，不落盘；返回确认 token 与完整文件/SKILL.md）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非法 JSON 回 400，而不是 500
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        source = body.get("source")
        if not isinstance(source, str) or not source.strip():
            return JSONResponse({"error": "source 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            plan = await asyncio.to_thread(agent_skills.prepare_skill_install, source)
        except agent_skills.SkillInstallError as exc:
            return JSONResponse(
                {"error": exc.message, "rejected": exc.rejected, "code": exc.code},
                status_code=400,
            )
        except Exception as exc:  # noqa: BLE001 - 预览失败不拖垮 daemon
            logger.exception("技能安装预览失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(plan.as_dict())

    async def skill_install_confirm_endpoint(request: Request) -> JSONResponse:
        """F4：用户确认预览后安装技能（任何权限模式都必须走到这一步）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        token = body.get("token")
        if not isinstance(token, str) or not token.strip():
            return JSONResponse({"error": "token 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.confirm_skill_install, token)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "invalid_token" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("安装技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def remove_skill_endpoint(request: Request) -> JSONResponse:
        """F4：移除用户目录下已安装的技能。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return JSONResponse({"error": "name 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.remove_installed_skill, name)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("移除技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def delete_skill_endpoint(request: Request) -> JSONResponse:
        """F4：DELETE /api/skills/{name} 移除已安装技能（与 POST /api/skills/remove 等价）。"""
        name = str(request.path_params.get("name") or "").strip()
        if not name:
            return JSONResponse({"error": "name 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.remove_installed_skill, name)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("移除技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def diagnostics_endpoint(request: Request) -> JSONResponse:
        """CLI-P0-01/05: read-only self-check report for the desktop."""
        from agent import diagnostics as agent_diagnostics

        def _collect() -> dict[str, Any]:
            return agent_diagnostics.collect_diagnostics(
                data_dir=daemon.config.data_dir,
                protocol_version=protocol.PROTOCOL_VERSION,
            )

        try:
            report = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - a broken self-check must not crash the app
            logger.exception("读取诊断报告失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(report)

    async def usage_endpoint(request: Request) -> JSONResponse:
        """F10：用量面板数据（今日/本月/上限/按模型拆分），首次达 80% 补发通知。"""
        from agent import usage_limits

        try:
            payload = await asyncio.to_thread(usage_limits.get_report)
        except Exception as exc:  # noqa: BLE001 - usage ledger failure must not crash the app
            logger.exception("读取用量失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def memory_endpoint(request: Request) -> JSONResponse:
        """阶段 3：长期记忆事实与用户偏好；``?q=`` 走混合检索过滤。"""
        from agent import memory as agent_memory

        query = str(request.query_params.get("q") or "").strip()

        def _collect() -> dict[str, Any]:
            source = (
                agent_memory.search_facts(query)
                if query
                else agent_memory.list_facts()
            )
            facts = []
            for fact in source:
                row: dict[str, Any] = {
                    "id": str(fact.get("id") or ""),
                    "text": str(fact.get("text") or ""),
                    "created_at": str(fact.get("created_at") or ""),
                }
                # M13：仅在需要时附带新字段，保持旧客户端/旧测试的响应形状兼容。
                if fact.get("inferred"):
                    row["inferred"] = True
                if fact.get("last_used_at"):
                    row["last_used_at"] = str(fact.get("last_used_at") or "")
                facts.append(row)
            return {"facts": facts, "preferences": agent_memory.load_preferences()}

        try:
            payload = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("读取记忆失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def confirm_memory_fact_endpoint(request: Request) -> JSONResponse:
        """M13：确认一条推断事实（inferred 置 False）。"""
        from agent.memory import facts as facts_module

        fact_id = request.path_params.get("fact_id", "")

        def _confirm() -> dict[str, Any] | None:
            if not facts_module.confirm_fact(fact_id):
                return None
            target = facts_module._normalize_id(fact_id)
            for fact in facts_module.list_facts():
                if str(fact.get("id") or "").lower() == target:
                    return fact
            return {"id": target, "inferred": False}

        try:
            fact = await asyncio.to_thread(_confirm)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("确认记忆事实失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if fact is None:
            return JSONResponse({"error": "事实不存在"}, status_code=404)
        return JSONResponse({"ok": True, "fact": fact})

    async def delete_memory_fact_endpoint(request: Request) -> JSONResponse:
        """M13：删除一条事实记忆。"""
        from agent.memory import facts as facts_module

        fact_id = request.path_params.get("fact_id", "")
        try:
            deleted = await asyncio.to_thread(facts_module.forget_fact, fact_id)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("删除记忆事实失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not deleted:
            return JSONResponse({"error": "事实不存在"}, status_code=404)
        return JSONResponse({"ok": True, "deleted": fact_id})

    async def rule_proposals_endpoint(request: Request) -> JSONResponse:
        """F5：列出待确认规则提议（只列未保存/未忽略的条目）。"""
        try:
            proposals = await asyncio.to_thread(project_rules.list_rule_proposals)
        except Exception as exc:  # noqa: BLE001 - proposal storage must not crash the app
            logger.exception("读取待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"proposals": proposals})

    async def save_rule_proposal_endpoint(request: Request) -> JSONResponse:
        """F5：用户确认保存一条待确认规则（写入项目/用户规则文件）。"""
        proposal_id = request.path_params.get("proposal_id", "")
        try:
            saved = await asyncio.to_thread(
                project_rules.save_rule_proposal, proposal_id
            )
        except Exception as exc:  # noqa: BLE001 - save failure must not crash the app
            logger.exception("保存待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if saved is None:
            return JSONResponse({"error": "待确认规则不存在"}, status_code=404)
        return JSONResponse({"ok": True, "proposal": saved})

    async def dismiss_rule_proposal_endpoint(request: Request) -> JSONResponse:
        """F5：忽略一条待确认规则。"""
        proposal_id = request.path_params.get("proposal_id", "")
        try:
            dismissed = await asyncio.to_thread(
                project_rules.dismiss_rule_proposal, proposal_id
            )
        except Exception as exc:  # noqa: BLE001 - dismiss failure must not crash the app
            logger.exception("忽略待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not dismissed:
            return JSONResponse({"error": "待确认规则不存在"}, status_code=404)
        return JSONResponse({"ok": True, "dismissed": proposal_id})

    async def patch_preferences_endpoint(request: Request) -> JSONResponse:
        """阶段 3：局部更新用户偏好，合并后写回偏好文件。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非法 JSON 由接口回成 400，而不是 500
            logger.exception("更新偏好请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        error = _validate_preferences_patch(body)
        if error is not None:
            return JSONResponse({"error": error}, status_code=400)
        try:
            preferences = await asyncio.to_thread(
                _apply_preferences_patch, dict(body)
            )
        except Exception as exc:  # noqa: BLE001 - 存储故障必须变成 502，不能拖垮进程
            logger.warning("保存用户偏好失败：%s", exc)
            return JSONResponse({"error": f"偏好保存失败：{exc}"}, status_code=502)
        return JSONResponse({"preferences": preferences})

    async def project_rules_endpoint(request: Request) -> JSONResponse:
        """阶段 3：工作区根目录下固定名称的规则文件（只读，正文有上限）。"""
        try:
            files, warnings = await asyncio.to_thread(
                _read_project_rules, agent_config.workspace_base()
            )
        except Exception as exc:  # noqa: BLE001 - unreadable workspace must not crash the app
            logger.exception("读取项目规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"files": files, "warnings": warnings})

    async def logs_endpoint(request: Request) -> JSONResponse:
        """P3-3: tail the agent log or the desktop shell log."""
        name = request.query_params.get("name", "")
        if name not in LOG_NAMES:
            return JSONResponse(
                {"error": f"name must be one of: {', '.join(LOG_NAMES)}"},
                status_code=400,
            )
        raw_lines = request.query_params.get("lines", "")
        limit = DEFAULT_LOG_LINES
        if raw_lines.strip():
            try:
                limit = int(raw_lines)
            except ValueError:
                return JSONResponse({"error": "lines must be an integer"}, status_code=400)
            if limit < 1:
                return JSONResponse({"error": "lines must be positive"}, status_code=400)
            limit = min(limit, MAX_LOG_LINES)
        path = _log_path(daemon.config.data_dir, name)
        if not path.is_file():
            return JSONResponse({"error": f"log file not found: {path}"}, status_code=404)
        try:
            lines = await asyncio.to_thread(_tail_lines, path, limit)
        except OSError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"name": name, "path": str(path), "lines": lines})

    async def get_session_endpoint(request: Request) -> JSONResponse:
        """F8: one page of a session, default the recent 50 turns.

        ``limit`` counts turns (clamped to ``MAX_SESSION_PAGE_LIMIT``) and
        ``before_seq`` walks backwards through older turns. The response
        carries the session summary, the page's turn rows, the page's events
        in ascending seq order, and cursor metadata for lazy loading.
        """
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        limit = DEFAULT_SESSION_PAGE_LIMIT
        raw_limit = request.query_params.get("limit", "")
        if raw_limit.strip():
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse({"error": "limit must be an integer"}, status_code=400)
            if limit < 1:
                return JSONResponse({"error": "limit must be positive"}, status_code=400)
            limit = min(limit, MAX_SESSION_PAGE_LIMIT)
        before_seq: int | None = None
        raw_before = request.query_params.get("before_seq", "")
        if raw_before.strip():
            try:
                before_seq = int(raw_before)
            except ValueError:
                return JSONResponse(
                    {"error": "before_seq must be an integer"}, status_code=400
                )
            if before_seq < 0:
                return JSONResponse(
                    {"error": "before_seq must be non-negative"}, status_code=400
                )
        try:
            session = await asyncio.to_thread(daemon.store.get_session, session_id)
            if session is None:
                return JSONResponse({"error": "session not found"}, status_code=404)
            summary = await asyncio.to_thread(daemon.store.session_summary, session_id)
            page = await asyncio.to_thread(
                daemon.store.list_session_page,
                session_id,
                limit=limit,
                before_seq=before_seq,
            )
        except Exception as exc:  # noqa: BLE001 - the store must not crash the app
            logger.exception("读取会话历史失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        payload: dict[str, Any] = {
            "sessionId": session_id,
            "session": {
                **(summary or {"id": session_id}),
                "createdAt": float(session.get("created_at") or 0),
            },
            "turns": page["turns"],
            "events": page["events"],
            "lastSeq": page["lastSeq"],
            "oldestSeq": page["oldestSeq"],
            "newestSeq": page["newestSeq"],
            "hasMore": page["hasMore"],
            "limit": limit,
        }
        if before_seq is not None:
            payload["beforeSeq"] = before_seq
        return JSONResponse(payload)

    async def patch_session_endpoint(request: Request) -> JSONResponse:
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            body = await request.json()
        except Exception:
            logger.exception("更新会话请求体解析失败")
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"}, status_code=400)
        unknown = set(body) - {"model", "permissionMode", "mode", "title", "archived"}
        if unknown:
            return JSONResponse({"error": f"unknown fields: {', '.join(sorted(unknown))}"}, status_code=400)

        model_set = "model" in body
        permission_set = "permissionMode" in body
        mode_set = "mode" in body
        title_set = "title" in body
        archived_set = "archived" in body
        if not (model_set or permission_set or mode_set or title_set or archived_set):
            return JSONResponse({"error": "no fields to update"}, status_code=400)
        if model_set and (not isinstance(body["model"], str) or not body["model"].strip()):
            return JSONResponse({"error": "model must be a non-empty string"}, status_code=400)
        if permission_set and body["permissionMode"] not in agent_config.PERMISSION_MODES:
            return JSONResponse({"error": "invalid permissionMode"}, status_code=400)
        if mode_set and body["mode"] not in ("normal", "plan"):
            return JSONResponse({"error": "invalid mode"}, status_code=400)
        if title_set:
            title = body["title"]
            if not isinstance(title, str):
                return JSONResponse({"error": "title must be a string"}, status_code=400)
            if len(title) > MAX_SESSION_TITLE_LENGTH:
                return JSONResponse(
                    {"error": f"title must be at most {MAX_SESSION_TITLE_LENGTH} characters"},
                    status_code=400,
                )
        if archived_set and not isinstance(body["archived"], bool):
            return JSONResponse({"error": "archived must be a boolean"}, status_code=400)

        before = daemon.store.get_session(session_id)
        if before is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        summary = daemon.store.update_session_config(
            session_id,
            model=body.get("model"),
            permission_mode=body.get("permissionMode"),
            mode=body.get("mode"),
            title=body.get("title"),
            archived=body.get("archived"),
            model_set=model_set,
            permission_set=permission_set,
            mode_set=mode_set,
            title_set=title_set,
            archived_set=archived_set,
        )
        if summary is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        if permission_set and body["permissionMode"] != before.get("permission_mode"):
            daemon.runtime.clear_session_grants(session_id)
        daemon.events.publish(
            session_id,
            "config",
            protocol.EVENT_SESSION_UPDATED,
            {"id": session_id},
        )
        return JSONResponse(
            {
                "session": {
                    **summary,
                    "createdAt": before["created_at"],
                }
            }
        )

    async def delete_session_endpoint(request: Request) -> JSONResponse:
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if daemon.store.get_session(session_id) is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        # A running turn still writes events, turns and approvals for this
        # session: deleting it now would leave the worker writing into a
        # session that no longer exists. The per-session turn lock also
        # covers the window between "the client sent a prompt" and "the
        # worker registered itself as active", and keeps a new turn from
        # starting while the delete runs.
        lock = daemon.runtime.session_lock(session_id)
        if not lock.acquire(blocking=False):
            return JSONResponse(
                {"error": "session has an active turn"}, status_code=409
            )
        try:
            if daemon.runtime.is_streaming(session_id):
                return JSONResponse(
                    {"error": "session has an active turn"}, status_code=409
                )
            # A pending approval belongs to a turn that is about to be
            # deleted; deny it so no worker waits on an approval for a dead
            # session.
            for pending in daemon.approvals.pending(session_id):
                daemon.approvals.resolve(pending["id"], protocol.APPROVAL_DENY)
            # Drop the in-memory "always allow" grants: a session that reuses
            # the id later must not inherit the trust the deleted one was given.
            daemon.runtime.clear_session_grants(session_id)
            daemon.store.delete_session(session_id)
            _remove_session_directory(daemon.config.data_dir, session_id)
        finally:
            lock.release()
        return JSONResponse({"deleted": session_id})

    async def list_checkpoints_endpoint(request: Request) -> JSONResponse:
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if daemon.store.get_session(session_id) is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        checkpoints = await asyncio.to_thread(
            daemon.store.list_checkpoints, session_id
        )
        return JSONResponse({"checkpoints": checkpoints})

    async def create_checkpoint_endpoint(request: Request) -> JSONResponse:
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw = await request.body()
        body: dict[str, Any] = {}
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                return JSONResponse({"error": "invalid JSON body"}, status_code=400)
            if not isinstance(parsed, dict):
                return JSONResponse({"error": "body must be an object"}, status_code=400)
            body = parsed
        label = body.get("label", "")
        if not isinstance(label, str):
            return JSONResponse({"error": "label must be a string"}, status_code=400)
        if len(label) > MAX_CHECKPOINT_LABEL_LENGTH:
            return JSONResponse(
                {
                    "error": (
                        "label must be at most "
                        f"{MAX_CHECKPOINT_LABEL_LENGTH} characters"
                    )
                },
                status_code=400,
            )
        # A checkpoint snapshots the event log, session config and model
        # history together. Creating one mid-turn would persist a torn state
        # (the worker keeps appending events/history while the snapshot is
        # written), so the same per-session lock restore uses applies here.
        # The lock also closes the window between "a prompt was accepted" and
        # "the worker registered itself as active".
        lock = daemon.runtime.session_lock(session_id)
        if not lock.acquire(blocking=False):
            return JSONResponse(
                {"error": "session has an active turn"}, status_code=409
            )
        try:
            if daemon.runtime.is_streaming(session_id):
                return JSONResponse(
                    {"error": "session has an active turn"}, status_code=409
                )
            checkpoint = await asyncio.to_thread(
                daemon.store.create_checkpoint, session_id, label
            )
        finally:
            lock.release()
        if checkpoint is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        return JSONResponse({"checkpoint": checkpoint}, status_code=201)

    async def restore_checkpoint_endpoint(request: Request) -> JSONResponse:
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        checkpoint_id = request.path_params["checkpoint_id"]
        if daemon.store.get_session(session_id) is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        # A restore rewinds the event log the running turn is appending to;
        # refusing while streaming keeps the worker and the client from
        # pointing past the rewind. The lock also covers the window between
        # "a prompt was accepted" and "the worker registered itself".
        lock = daemon.runtime.session_lock(session_id)
        if not lock.acquire(blocking=False):
            return JSONResponse(
                {"error": "session has an active turn"}, status_code=409
            )
        try:
            if daemon.runtime.is_streaming(session_id):
                return JSONResponse(
                    {"error": "session has an active turn"}, status_code=409
                )
            try:
                result = await asyncio.to_thread(
                    daemon.store.restore_checkpoint, session_id, checkpoint_id
                )
            except HistoryRestoreError as exc:
                # The store rolled the SQLite rewind back; nothing was
                # restored, so do not publish session.updated or claim
                # ``restored``.
                return JSONResponse(
                    {"error": f"could not restore session history: {exc}"},
                    status_code=500,
                )
            if result is None:
                return JSONResponse(
                    {"error": "checkpoint not found"}, status_code=404
                )
            # Pending approvals belong to turns that no longer exist after
            # the rewind; deny them so no worker waits on a dead turn.
            for pending in daemon.approvals.pending(session_id):
                daemon.approvals.resolve(pending["id"], protocol.APPROVAL_DENY)
            daemon.events.publish(
                session_id,
                checkpoint_id,
                protocol.EVENT_SESSION_UPDATED,
                {"id": session_id},
            )
            summary = daemon.store.session_summary(session_id)
        finally:
            lock.release()
        return JSONResponse(
            {
                "checkpoint": result["checkpoint"],
                "session": summary,
                "restored": True,
                "historyRestored": result["historyRestored"],
                "historyWarning": result["historyWarning"],
            }
        )

    async def list_commands_endpoint(request: Request) -> JSONResponse:
        """GET /api/commands：只读命令元信息，不需要令牌；只返回桌面端可用命令。"""
        return JSONResponse(
            [
                {
                    "name": command.name,
                    "description": command.description,
                    "usage": command.usage,
                }
                for command in COMMANDS
                if "desktop" in command.surfaces
            ]
        )

    async def run_command_endpoint(request: Request) -> JSONResponse:
        """POST /api/command：执行斜杠命令并返回纯文本输出。"""
        try:
            body = await request.json()
        except Exception:
            logger.exception("执行命令请求体解析失败")
            return JSONResponse({"error": "invalid json"}, status_code=400)
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return JSONResponse({"error": "text is required"}, status_code=400)
        raw_session_id = body.get("sessionId") if isinstance(body, dict) else None
        session_id: str | None = None
        if raw_session_id is not None:
            if not isinstance(raw_session_id, str) or not raw_session_id.strip():
                return JSONResponse(
                    {"error": "sessionId must be a non-empty string"}, status_code=400
                )
            try:
                session_id = validate_session_id(raw_session_id)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            from cli.commands import CommandContext, dispatch_command
        except Exception as exc:  # noqa: BLE001 - 命令模块不可用时返回可读错误
            logger.warning("命令模块加载失败：%s", exc)
            return JSONResponse(
                {"error": f"commands unavailable: {exc}"}, status_code=500
            )
        # R11：桌面端命令一律标记为 desktop surface；带 sessionId 时绑定该会话。
        ctx = CommandContext(surface="desktop")
        if session_id is not None:
            from .command_session import DesktopCommandSession

            desktop_session = DesktopCommandSession(daemon, session_id)
            ctx = CommandContext(
                session=desktop_session,
                session_manager=desktop_session.session_manager,
                surface="desktop",
            )
        output = await asyncio.to_thread(dispatch_command, text, ctx)
        return JSONResponse(
            {"output": output if isinstance(output, str) else str(output)}
        )

    async def today_endpoint(request: Request) -> JSONResponse:
        """GET /api/today：早报汇总（只读工具，不经过模型）。"""
        from tools import briefing_tools

        try:
            payload = await asyncio.to_thread(briefing_tools.daily_briefing, {})
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("今日早报读取失败：%s", exc)
            return JSONResponse(
                {"error": f"今日早报读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def inbox_endpoint(request: Request) -> JSONResponse:
        """GET /api/inbox：邮件列表（只读工具，不经过模型）。"""
        from tools import mail_tools

        folder = request.query_params.get("folder") or "INBOX"
        raw_limit = request.query_params.get("limit")
        limit = 20
        if raw_limit is not None and raw_limit.strip():
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse(
                    {"error": "limit must be an integer"}, status_code=400
                )
        params = {"folder": folder, "limit": limit}
        try:
            payload = await asyncio.to_thread(mail_tools.mail_list, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("收件箱读取失败：%s", exc)
            return JSONResponse(
                {"error": f"收件箱读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mail_read_endpoint(request: Request) -> JSONResponse:
        """GET /api/mail/read：读取单封邮件正文（只读工具，不经过模型）。"""
        from tools import mail_tools

        raw_uid = (request.query_params.get("uid") or "").strip()
        if not raw_uid.isdigit() or int(raw_uid) <= 0:
            return JSONResponse({"error": "uid 必须是正整数"}, status_code=400)
        params: dict[str, Any] = {"uid": int(raw_uid)}
        folder = (request.query_params.get("folder") or "").strip()
        if folder:
            params["folder"] = folder
        account = (request.query_params.get("account") or "").strip()
        if account:
            params["account"] = account
        try:
            payload = await asyncio.to_thread(mail_tools.mail_read, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("邮件读取失败：%s", exc)
            return JSONResponse(
                {"error": f"邮件读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mail_presets_endpoint(request: Request) -> JSONResponse:
        """GET /api/mail/presets：邮箱服务商预设（公开，不需要 token）。"""
        from tools import mail_tools

        return JSONResponse(mail_tools.MAIL_PROVIDER_PRESETS)

    async def mail_test_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/test：测试账号 IMAP 连接（需要 token）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("测试邮箱请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是账号 JSON 对象"}, status_code=400)
        from tools import mail_tools

        try:
            payload = await asyncio.to_thread(mail_tools.mail_test, body)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("邮箱连接测试失败：%s", type(exc).__name__)
            return JSONResponse({"error": "邮箱连接测试失败"}, status_code=500)
        return JSONResponse(payload)

    async def mail_save_account_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/accounts：保存邮箱账号（密码进 keyring，文件只存引用）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("保存邮箱请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是账号 JSON 对象"}, status_code=400)

        from agent import secrets as secret_store
        from tools import mail_tools

        def _text(key: str) -> str:
            value = body.get(key)
            return value.strip() if isinstance(value, str) else ""

        name = _text("name")
        if not name:
            return JSONResponse({"error": "账号名称不能为空"}, status_code=400)
        if len(name) > 64 or any(
            ch.isspace() or ch in "/\\" or ord(ch) < 32 for ch in name
        ):
            return JSONResponse(
                {"error": "账号名称不能包含空白、斜杠或控制字符（最多 64 字）"},
                status_code=400,
            )

        provider = (_text("provider") or "other").lower()
        preset = mail_tools.MAIL_PROVIDER_PRESETS.get(provider)
        user = _text("user") or _text("email")
        if not user:
            return JSONResponse({"error": "邮箱地址不能为空"}, status_code=400)

        auth_code = ""
        for key in (
            "pass",
            "password",
            "passwd",
            "auth_code",
            "authorization_code",
        ):
            candidate = body.get(key)
            if isinstance(candidate, str) and candidate:
                auth_code = candidate
                break
        if not auth_code:
            return JSONResponse({"error": "授权码不能为空"}, status_code=400)

        imap_host = _text("imap_host") or str((preset or {}).get("imap_host") or "")
        smtp_host = _text("smtp_host") or str((preset or {}).get("smtp_host") or "")
        if not imap_host or not smtp_host:
            return JSONResponse(
                {"error": "「其他」服务商需要填写 IMAP 与 SMTP 服务器地址"},
                status_code=400,
            )

        def _port(key: str, default: Any) -> int:
            raw_port = body.get(key)
            if raw_port is None or raw_port == "":
                port = int(default)
            elif isinstance(raw_port, bool):
                raise ValueError(key)
            elif isinstance(raw_port, int):
                port = raw_port
            elif isinstance(raw_port, str) and raw_port.strip().isdigit():
                port = int(raw_port.strip())
            else:
                raise ValueError(key)
            if not 1 <= port <= 65535:
                raise ValueError(key)
            return port

        try:
            imap_port = _port(
                "imap_port",
                (preset or {}).get("imap_port") or agent_config.MAIL_IMAP_DEFAULT_PORT,
            )
            smtp_port = _port(
                "smtp_port",
                (preset or {}).get("smtp_port") or agent_config.MAIL_SMTP_DEFAULT_PORT,
            )
        except (TypeError, ValueError):
            return JSONResponse(
                {"error": "IMAP/SMTP 端口必须是 1-65535 的整数"}, status_code=400
            )

        ssl_value = body.get("ssl")
        if not isinstance(ssl_value, bool):
            ssl_value = True

        ref = f"secret://mail/{name}"
        if not secret_store.set_secret(ref, auth_code):
            logger.warning("邮箱账号 %s 的授权码保存失败（凭据库不可用）", name)
            return JSONResponse(
                {"error": "无法保存授权码：系统凭据库不可用"},
                status_code=503,
            )

        config_path = agent_config.mail_accounts_file(daemon.config.data_dir)
        existing: list[dict[str, Any]] = []
        try:
            if config_path.is_file():
                raw_existing = config_path.read_text(encoding="utf-8")
                parsed = json.loads(raw_existing) if raw_existing.strip() else []
                if isinstance(parsed, list):
                    existing = [item for item in parsed if isinstance(item, dict)]
        except (OSError, ValueError):
            logger.warning("读取 %s 失败，按空配置重写", config_path.name)
            existing = []

        entry: dict[str, Any] = {
            "name": name,
            "provider": provider,
            "imap_host": imap_host,
            "imap_port": imap_port,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "user": user,
            "pass": ref,
            "ssl": ssl_value,
        }
        replaced = False
        for index, item in enumerate(existing):
            if isinstance(item.get("name"), str) and item.get("name").strip() == name:
                existing[index] = entry
                replaced = True
                break
        if not replaced:
            existing.append(entry)

        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            logger.exception("写入 %s 失败", config_path.name)
            return JSONResponse({"error": "保存邮箱配置失败"}, status_code=500)

        logger.info("已保存邮箱账号配置：%s（服务商 %s）", name, provider)
        public = {
            "name": name,
            "provider": provider,
            "user": user,
            "imap_host": imap_host,
            "imap_port": imap_port,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "ssl": ssl_value,
            "secret_ref": ref,
        }
        return JSONResponse(
            {
                "ok": True,
                "data": public,
                "message": f"已保存邮箱账号 {name}",
            }
        )

    async def calendar_endpoint(request: Request) -> JSONResponse:
        """GET /api/calendar：日程列表（只读工具，不经过模型）。"""
        from tools import calendar_tools

        params: dict[str, Any] = {}
        from_value = request.query_params.get("from")
        to_value = request.query_params.get("to")
        if from_value:
            params["from"] = from_value
        if to_value:
            params["to"] = to_value
        try:
            payload = await asyncio.to_thread(calendar_tools.calendar_list, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("日程读取失败：%s", exc)
            return JSONResponse(
                {"error": f"日程读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def watches_endpoint(request: Request) -> JSONResponse:
        """GET /api/watches：监控项列表（只读工具，不经过模型）。"""
        from tools import watch_tools

        try:
            payload = await asyncio.to_thread(watch_tools.watch_list, {})
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("监控列表读取失败：%s", exc)
            return JSONResponse(
                {"error": f"监控列表读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mobile_pair_endpoint(request: Request) -> JSONResponse:
        """GET /api/mobile/pair：生成手机端配对 URL（含手机端 token）。

        R16：MOBILE_ENABLED 默认关闭，未启用（且手机端实际未在运行）时返回
        503 + 启用提示；找不到 Tailscale 地址或启动失败时把原因带回前端。
        返回体保持 {"url": ...} 兼容旧客户端。
        """
        host = getattr(daemon, "mobile_host", None)
        port = getattr(daemon, "mobile_port", None)
        mobile_token = getattr(daemon, "mobile_token", None)
        if not host:
            startup_error = getattr(daemon, "mobile_error", None)
            if startup_error:
                return JSONResponse(
                    {"error": str(startup_error), "enabled": True},
                    status_code=503,
                )
            if not _mobile_enabled(False):
                return JSONResponse(
                    {
                        "error": mobile_ui.MOBILE_DISABLED_MESSAGE,
                        "enabled": False,
                    },
                    status_code=503,
                )
            try:
                host = mobile_ui.resolve_mobile_host(warn_on_wildcard=False)
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc), "enabled": True},
                    status_code=503,
                )
        if not mobile_token:
            mobile_token = mobile_ui.load_or_create_mobile_token(
                daemon.daemon_dir, main_token=daemon.token
            )
        if port is None:
            port = _mobile_port(None)
        url = mobile_ui.build_mobile_pair_url(
            host,
            int(port),
            mobile_token,
            fallback_address=_lan_ip(),
        )
        return JSONResponse({"url": url})

    async def list_notifications_endpoint(request: Request) -> JSONResponse:
        """GET /api/notifications?unread=&limit=：通知列表与未读数。"""
        raw_unread = request.query_params.get("unread", "").strip().lower()
        unread_only = raw_unread in {"1", "true", "yes", "on"}
        raw_limit = request.query_params.get("limit", "").strip()
        limit = 50
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse(
                    {"error": "limit must be an integer"}, status_code=400
                )
            if limit < 1:
                return JSONResponse(
                    {"error": "limit must be positive"}, status_code=400
                )
        try:
            rows = await asyncio.to_thread(
                notifications_store.list_notifications, limit, unread_only
            )
            unread = await asyncio.to_thread(notifications_store.unread_count)
        except Exception as exc:  # noqa: BLE001
            logger.exception("读取通知列表失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(
            {
                "notifications": [_notification_payload(row) for row in rows],
                "unreadCount": unread,
            }
        )

    async def mark_notification_read_endpoint(request: Request) -> JSONResponse:
        """POST /api/notifications/{id}/read：把一条通知标为已读。"""
        notification_id = str(request.path_params["notification_id"])
        try:
            updated = await asyncio.to_thread(
                notifications_store.mark_read, notification_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("标记通知已读失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not updated:
            return JSONResponse(
                {"error": "notification not found"}, status_code=404
            )
        return JSONResponse({"ok": True, "id": notification_id})

    async def mark_all_notifications_read_endpoint(
        request: Request,
    ) -> JSONResponse:
        """POST /api/notifications/read-all：全部标为已读。"""
        try:
            updated = await asyncio.to_thread(notifications_store.mark_all_read)
        except Exception as exc:  # noqa: BLE001
            logger.exception("全部标记通知已读失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"ok": True, "updated": updated})

    async def list_actions_endpoint(request: Request) -> JSONResponse:
        """GET /api/actions?since=&capability=&session=：操作记录列表。"""
        raw_since = request.query_params.get("since", "").strip()
        since: float | None = None
        if raw_since:
            try:
                since = float(raw_since)
            except ValueError:
                return JSONResponse(
                    {"error": "since 必须是 Unix 时间戳（秒）"}, status_code=400
                )
        capability = request.query_params.get("capability", "").strip() or None
        session_id = request.query_params.get("session", "").strip() or None
        try:
            rows = await asyncio.to_thread(
                actions_store.list_actions,
                since=since,
                capability=capability,
                session_id=session_id,
            )
            pending_map = await asyncio.to_thread(
                mail_queue_store.pending_action_map
            )
        except Exception as exc:  # noqa: BLE001 - 读取失败不拖垮 daemon
            logger.exception("读取操作记录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(
            {
                "actions": [
                    _action_payload(
                        row, pending_map.get(str(row.get("id") or ""))
                    )
                    for row in rows
                ]
            }
        )

    async def withdraw_mail_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/queue/{queue_id}/withdraw：撤回窗口内的延迟邮件。"""
        queue_id = str(request.path_params["queue_id"])
        try:
            result = await asyncio.to_thread(mail_queue_store.withdraw, queue_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("撤回延迟邮件失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if result.get("ok"):
            return JSONResponse({"ok": True, "id": queue_id})
        if result.get("code") == "not_found":
            return JSONResponse(
                {"error": str(result.get("error") or "发信队列项不存在")},
                status_code=404,
            )
        return JSONResponse(
            {"error": str(result.get("error") or "无法撤回")},
            status_code=409,
        )

    async def browser_profile_endpoint(request: Request) -> JSONResponse:
        """F6：GET /api/browser-profile：持久 profile 开关与目录状态。"""
        from tools import browser_tool

        try:
            payload = await asyncio.to_thread(browser_tool.persistent_profile_status)
        except Exception as exc:  # noqa: BLE001 - 状态读取失败不崩 daemon
            logger.exception("读取浏览器 profile 状态失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def clear_browser_profile_endpoint(request: Request) -> JSONResponse:
        """F6：POST /api/browser-profile/clear：设置页一键清除持久 profile。"""
        from tools import browser_tool

        try:
            result = await asyncio.to_thread(browser_tool.clear_persistent_profile)
        except Exception as exc:  # noqa: BLE001 - 清理失败不崩 daemon
            logger.exception("清除浏览器持久 profile 失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if not result.get("ok"):
            return JSONResponse(
                {
                    "error": str(result.get("message") or "清除失败"),
                    "cleared": False,
                    "persistent": bool(data.get("persistent")),
                    "profileDir": str(data.get("profileDir") or ""),
                    "exists": bool(data.get("exists")),
                },
                status_code=502,
            )
        return JSONResponse(
            {
                "ok": True,
                "cleared": bool(data.get("cleared")),
                "persistent": bool(data.get("persistent")),
                "profileDir": str(data.get("profileDir") or ""),
                "exists": bool(data.get("exists")),
            }
        )

    async def clear_actions_endpoint(request: Request) -> JSONResponse:
        """POST /api/actions/clear：清空全部操作记录（设置页/操作记录页用）。"""
        try:
            deleted = await asyncio.to_thread(actions_store.clear_actions)
        except Exception as exc:  # noqa: BLE001
            logger.exception("清空操作记录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"ok": True, "deleted": deleted})

    routes: list[Any] = [
        WebSocketRoute("/ws", websocket_endpoint),
        Route("/api/health", health_endpoint, methods=["GET"]),
        Route("/api/commands", list_commands_endpoint, methods=["GET"]),
        Route("/api/command", run_command_endpoint, methods=["POST"]),
        Route("/api/notifications", list_notifications_endpoint, methods=["GET"]),
        Route("/api/actions", list_actions_endpoint, methods=["GET"]),
        Route("/api/actions/clear", clear_actions_endpoint, methods=["POST"]),
        Route(
            "/api/mail/queue/{queue_id}/withdraw",
            withdraw_mail_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/notifications/read-all",
            mark_all_notifications_read_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/notifications/{notification_id}/read",
            mark_notification_read_endpoint,
            methods=["POST"],
        ),
        Route("/api/today", today_endpoint, methods=["GET"]),
        Route("/api/inbox", inbox_endpoint, methods=["GET"]),
        Route("/api/mail/read", mail_read_endpoint, methods=["GET"]),
        Route("/api/mail/presets", mail_presets_endpoint, methods=["GET"]),
        Route("/api/mail/test", mail_test_endpoint, methods=["POST"]),
        Route(
            "/api/mail/accounts",
            mail_save_account_endpoint,
            methods=["POST"],
        ),
        Route("/api/calendar", calendar_endpoint, methods=["GET"]),
        Route("/api/watches", watches_endpoint, methods=["GET"]),
        Route("/api/mobile/pair", mobile_pair_endpoint, methods=["GET"]),
        Route("/api/sessions", list_sessions_endpoint, methods=["GET"]),
        Route("/api/models", models_endpoint, methods=["GET"]),
        Route("/api/tasks", tasks_endpoint, methods=["GET"]),
        Route("/api/runs", runs_endpoint, methods=["GET"]),
        Route("/api/schedules", list_schedules_endpoint, methods=["GET"]),
        Route("/api/schedules", create_schedule_endpoint, methods=["POST"]),
        Route(
            "/api/briefing-preset",
            briefing_preset_endpoint,
            methods=["GET", "PUT"],
        ),
        Route(
            "/api/schedules/{schedule_id}",
            patch_schedule_endpoint,
            methods=["PATCH"],
        ),
        Route(
            "/api/schedules/{schedule_id}",
            delete_schedule_endpoint,
            methods=["DELETE"],
        ),
        Route("/api/transcribe", transcribe_endpoint, methods=["POST"]),
        Route("/api/tools", tools_endpoint, methods=["GET"]),
        Route("/api/browser-profile", browser_profile_endpoint, methods=["GET"]),
        Route(
            "/api/browser-profile/clear",
            clear_browser_profile_endpoint,
            methods=["POST"],
        ),
        Route("/api/skills/install", skill_install_preview_endpoint, methods=["POST"]),
        Route(
            "/api/skills/install/confirm",
            skill_install_confirm_endpoint,
            methods=["POST"],
        ),
        Route("/api/skills/remove", remove_skill_endpoint, methods=["POST"]),
        Route("/api/skills/{name}", delete_skill_endpoint, methods=["DELETE"]),
        Route("/api/diagnostics", diagnostics_endpoint, methods=["GET"]),
        Route("/api/usage", usage_endpoint, methods=["GET"]),
        Route("/api/memory", memory_endpoint, methods=["GET"]),
        Route(
            "/api/memory/{fact_id}/confirm",
            confirm_memory_fact_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/memory/{fact_id}",
            delete_memory_fact_endpoint,
            methods=["DELETE"],
        ),
        Route("/api/rule-proposals", rule_proposals_endpoint, methods=["GET"]),
        Route(
            "/api/rule-proposals/{proposal_id}/save",
            save_rule_proposal_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/rule-proposals/{proposal_id}/dismiss",
            dismiss_rule_proposal_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/preferences",
            patch_preferences_endpoint,
            methods=["PATCH"],
        ),
        Route("/api/project-rules", project_rules_endpoint, methods=["GET"]),
        Route("/api/mcp", mcp_status_endpoint, methods=["GET"]),
        Route("/api/mcp/reload", mcp_reload_endpoint, methods=["POST"]),
        Route("/api/mcp/servers", mcp_servers_endpoint, methods=["GET"]),
        Route("/api/mcp/servers", create_mcp_server_endpoint, methods=["POST"]),
        Route(
            "/api/mcp/servers/{name}",
            update_mcp_server_endpoint,
            methods=["PUT"],
        ),
        Route(
            "/api/mcp/servers/{name}",
            delete_mcp_server_endpoint,
            methods=["DELETE"],
        ),
        Route(
            "/api/mcp/servers/{name}/test",
            test_mcp_server_endpoint,
            methods=["POST"],
        ),
        Route("/api/logs", logs_endpoint, methods=["GET"]),
        Route(
            "/api/sessions/{session_id}/checkpoints",
            list_checkpoints_endpoint,
            methods=["GET"],
        ),
        Route(
            "/api/sessions/{session_id}/checkpoints",
            create_checkpoint_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/sessions/{session_id}/checkpoints/{checkpoint_id}/restore",
            restore_checkpoint_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/sessions/{session_id}",
            get_session_endpoint,
            methods=["GET"],
        ),
        Route(
            "/api/sessions/{session_id}",
            patch_session_endpoint,
            methods=["PATCH"],
        ),
        Route(
            "/api/sessions/{session_id}",
            delete_session_endpoint,
            methods=["DELETE"],
        ),
    ]
    web_dir = _resolve_web_dir(daemon.config)
    if web_dir.is_dir():
        routes.append(Mount("/", app=StaticFiles(directory=web_dir, html=True), name="web"))
    else:
        async def placeholder(_request: Any) -> HTMLResponse:
            return HTMLResponse(
                "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
                "<title>Personal Agent</title><body><h1>Personal Agent daemon is running</h1>"
                "<p>The desktop web UI is not installed. The WebSocket endpoint is <code>/ws</code>.</p>"
                "</body></html>"
            )

        routes.append(Route("/", placeholder))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(TokenAuthMiddleware, token=daemon.token)
    app.state.daemon = daemon
    app.state.store = daemon.store
    app.state.runtime = daemon.runtime
    app.state.events = daemon.events
    app.state.approvals = daemon.approvals
    return app


def install_skills_prompt_hook() -> bool:
    """daemon 启动路径显式安装技能提示钩子。

    daemon 不会导入 ``cli.commands``，而 ``agent.skills`` 的“导入即安装”
    只在模块被导入时生效；这里显式调用，保证系统提示末尾带 ``[可用技能]``，
    模型不再凭空编造技能名。返回钩子是否已安装；失败只记日志，不阻断启动。
    """
    try:
        from agent import skills as agent_skills

        agent_skills.install_system_prompt_hook()
        return agent_skills.system_prompt_hook_installed()
    except Exception as exc:  # noqa: BLE001 - 技能是增强项，失败不阻断 daemon
        logger.warning("安装技能提示钩子失败（已忽略）：%s", exc)
        return False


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


def serve(
    host: str = "127.0.0.1",
    port: int = 0,
    data_dir: str | Path | None = None,
    web_dir: str | Path | None = None,
    token: str | None = None,
    schedule_tick_seconds: float | None = None,
    mobile: bool = False,
    mobile_port: int | None = None,
) -> None:
    if host != "127.0.0.1":
        raise ValueError("The daemon only binds to 127.0.0.1")
    from agent.logging_setup import setup_logging

    if data_dir is not None:
        daemon_log_path = Path(data_dir) / "daemon.log"
    else:
        daemon_log_path = agent_config.get_settings().daemon_log_file
    setup_logging(log_file=daemon_log_path)
    hook_state = "true" if install_skills_prompt_hook() else "false"
    logger.info("system prompt hook: installed=%s", hook_state)
    # daemon 进程没有初始化根日志器（uvicorn 只配置自己的 logger），
    # 直接输出一行，确保桌面端 shell.log 与终端能看到启动状态。
    print(f"system prompt hook: installed={hook_state}", flush=True)
    app_config: dict[str, Any] = {
        "data_dir": data_dir or get_settings().data_dir,
        "web_dir": Path(web_dir) if web_dir is not None else None,
        "token": token,
    }
    if schedule_tick_seconds is not None:
        app_config["schedule_tick_seconds"] = schedule_tick_seconds
    app = create_app(app_config)
    daemon: Daemon = app.state.daemon
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    mobile_server: uvicorn.Server | None = None
    mobile_sock: socket.socket | None = None
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        actual_port = int(sock.getsockname()[1])
        _atomic_write(daemon.daemon_dir / "port", str(actual_port) + "\n")
        if _mobile_enabled(mobile):
            try:
                mobile_token = mobile_ui.load_or_create_mobile_token(
                    daemon.daemon_dir, main_token=daemon.token
                )
                mobile_host = mobile_ui.resolve_mobile_host()
                requested_port = _mobile_port(mobile_port)
                mobile_app = mobile_ui.create_mobile_app(daemon, mobile_token)
                mobile_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                mobile_sock.setsockopt(
                    socket.SOL_SOCKET, socket.SO_REUSEADDR, 1
                )
                mobile_sock.bind((mobile_host, requested_port))
                mobile_sock.listen(128)
                actual_mobile_port = int(mobile_sock.getsockname()[1])
                daemon.mobile_host = mobile_host
                daemon.mobile_port = actual_mobile_port
                daemon.mobile_token = mobile_token
                daemon.mobile_error = None
                mobile_server = uvicorn.Server(
                    uvicorn.Config(
                        mobile_app,
                        host=mobile_host,
                        port=actual_mobile_port,
                        log_level="info",
                    )
                )
                threading.Thread(
                    target=mobile_server.run,
                    kwargs={"sockets": [mobile_sock]},
                    daemon=True,
                    name="mobile-http",
                ).start()
                pair_url = mobile_ui.build_mobile_pair_url(
                    mobile_host,
                    actual_mobile_port,
                    mobile_token,
                    fallback_address=_lan_ip(),
                )
                print(f"手机只读端已启用：{pair_url}", flush=True)
            except Exception as exc:  # noqa: BLE001 - 手机端失败不影响主 daemon
                daemon.mobile_error = str(exc)
                daemon.mobile_host = None
                daemon.mobile_port = None
                daemon.mobile_token = None
                logger.warning("手机只读端启动失败（已忽略）：%s", exc)
                print(f"手机只读端启动失败：{exc}", flush=True)
                if mobile_sock is not None:
                    with contextlib.suppress(OSError):
                        mobile_sock.close()
                    mobile_sock = None
                mobile_server = None
        server.run(sockets=[sock])
    finally:
        if mobile_server is not None:
            mobile_server.should_exit = True
        if mobile_sock is not None:
            with contextlib.suppress(OSError):
                mobile_sock.close()
        sock.close()
        daemon.close()
