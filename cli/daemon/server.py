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

from agent import project_rules, provider
from agent.config import get_settings

# 兼容既有测试/调用方：规则文件白名单与上限由共享模块定义。
PROJECT_RULE_FILES = project_rules.PROJECT_RULE_FILES
MAX_PROJECT_RULE_BYTES = project_rules.MAX_PROJECT_RULE_BYTES

from . import protocol
from .approvals import ApprovalRegistry
from .events import EventHub
from .runtime import (
    BusyError,
    RequestConflictError,
    Runtime,
    validate_session_id,
)
from .store import HistoryRestoreError, Store

logger = logging.getLogger(__name__)


def _package_version() -> str:
    """安装版本；源码态未安装元数据时给一个稳定的非空值。"""
    try:
        return importlib.metadata.version("personal-agent-cli")
    except Exception:  # noqa: BLE001 - version metadata damage must not break serve
        return "0.0.0"


#: /api/health 的版本字段；在导入时读取一次，请求路径不做文件/网络 I/O。
DAEMON_VERSION = _package_version()

# A single socket may watch this many sessions at most; beyond that the
# connection is a misbehaving client and must not keep the daemon busy.
MAX_SUBSCRIPTIONS_PER_CONNECTION = 64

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


def _run_payload(run: dict[str, Any]) -> dict[str, Any]:
    """Map one persisted turn (run record) to the B06 wire shape.

    Only user-facing fields are exposed: the daemon token, headers, or any
    other transport secret never enters a run record.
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
        "budget": {
            "limit": int(budget_limit) if budget_limit is not None else None,
            "used": int(run.get("toolCalls") or 0),
            "exhausted": bool(run.get("budgetExhausted")),
        },
    }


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
        # Turns left "running" belong to a process that died: close them
        # before anything looks at the session, or the session looks busy
        # forever.
        self.recovered_turns = self.store.recover_running_turns()
        if self.recovered_turns:
            logger.warning(
                "Recovered %d turn(s) left running by a previous daemon",
                self.recovered_turns,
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

    def __init__(self, sink: Callable[[dict[str, Any]], None]) -> None:
        self._lock = threading.Lock()
        self._sink = sink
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
        except Exception:  # noqa: BLE001 - a dead client must not stop a turn
            pass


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
        self.loop.call_soon_threadsafe(self.send, message)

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

    def subscribe(self, session_id: str, after_seq: int = 0) -> None:
        """Subscribe to a session: snapshot first, then the missing events.

        Idempotent: an already-subscribed session keeps its single live
        registration but still replays the requested window (clients drop
        duplicates by ``(sessionId, seq)``).
        """
        stream = self.subscriptions.get(session_id)
        if stream is None:
            if len(self.subscriptions) >= MAX_SUBSCRIPTIONS_PER_CONNECTION:
                raise protocol.ProtocolError(
                    f"Too many subscriptions (max {MAX_SUBSCRIPTIONS_PER_CONNECTION})",
                    protocol.ERROR_BAD_MESSAGE,
                )
            stream = _SessionStream(self._emit_event)
            self.subscriptions[session_id] = stream
            stream.hold()
            backlog, unsubscribe = self.daemon.events.subscribe_replay(
                session_id, after_seq, stream.offer
            )
            self._unsubscribers[session_id] = unsubscribe
        else:
            stream.hold()
            backlog = self.daemon.events.replay(session_id, after_seq)
        self.send(self.snapshot(session_id))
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

    def snapshot(self, session_id: str) -> dict[str, Any]:
        session = self.daemon.store.get_session(session_id)
        state_version = int((session or {}).get("state_version", 0))
        return protocol.snapshot(
            session_id,
            state_version=state_version,
            last_seq=self.daemon.events.last_seq(session_id),
            is_streaming=self.daemon.runtime.is_streaming(session_id),
            pending_approvals=self.daemon.approvals.pending(session_id),
        )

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
        yield
        await asyncio.to_thread(daemon.close)

    async def health_endpoint(request: Request) -> JSONResponse:
        """CLI-P0-02: 轻量、鉴权的存活探针。

        只读进程内常量，不访问模型、文件或网络；桌面端在每次连接/重启后
        用它判定 daemon 是否真正可用。响应不含 token 或任何密钥。
        """
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(
            {
                "ok": True,
                "pid": os.getpid(),
                "version": DAEMON_VERSION,
                "protocol": protocol.PROTOCOL_VERSION,
            }
        )

    async def list_sessions_endpoint(request: Request) -> JSONResponse:
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        include_archived = _include_archived(request)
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
            }
            for session in daemon.store.list_sessions(include_archived)
        ]
        return JSONResponse({"sessions": sessions})

    async def models_endpoint(request: Request) -> JSONResponse:
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            models = await asyncio.to_thread(daemon.model_catalog)
        except provider.ProviderError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        except Exception as exc:  # noqa: BLE001 - provider failure must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"models": models, "source": "magpie"})

    async def tasks_endpoint(request: Request) -> JSONResponse:
        """P3-3: background tasks known to the in-process task manager."""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from agent import tasks as agent_tasks

        def _collect() -> tuple[list[dict[str, Any]], int]:
            manager = agent_tasks.get_manager()
            records = [_task_payload(task) for task in manager.tasks()]
            return records, int(manager.active_count)

        try:
            records, active = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - the task manager must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"tasks": records, "active": active})

    async def runs_endpoint(request: Request) -> JSONResponse:
        """B06: persisted run records for one session (newest first).

        ``turns`` is the durable run log; a run is one submitted prompt with
        its terminal status, reply/error, timestamps and tool budget. The
        endpoint is token-authenticated and returns no transport secrets.
        """
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"runs": [_run_payload(run) for run in turns]})

    async def mcp_status_endpoint(request: Request) -> JSONResponse:
        """P3-3: MCP server status (tools, prompts, errors)."""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from agent import mcp_bridge

        try:
            status = await asyncio.to_thread(mcp_bridge.get_mcp_status)
        except Exception as exc:  # noqa: BLE001 - a broken MCP bridge must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(_mcp_payload(status))

    async def mcp_reload_endpoint(request: Request) -> JSONResponse:
        """P3-3: restart the MCP bridge and report the resulting status."""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from agent import mcp_bridge

        def _reload() -> dict[str, Any]:
            mcp_bridge.shutdown_mcp()
            mcp_bridge.init_mcp()
            return mcp_bridge.get_mcp_status()

        try:
            status = await asyncio.to_thread(_reload)
        except Exception as exc:  # noqa: BLE001 - a broken MCP bridge must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(_mcp_payload(status))

    async def tools_endpoint(request: Request) -> JSONResponse:
        """阶段 3：工具 / 技能 / 提示词清单（仅摘要，不下发正文与 handler）。"""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def diagnostics_endpoint(request: Request) -> JSONResponse:
        """CLI-P0-01/05: read-only self-check report for the desktop."""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from agent import diagnostics as agent_diagnostics

        def _collect() -> dict[str, Any]:
            return agent_diagnostics.collect_diagnostics(
                data_dir=daemon.config.data_dir,
                protocol_version=protocol.PROTOCOL_VERSION,
            )

        try:
            report = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - a broken self-check must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(report)

    async def memory_endpoint(request: Request) -> JSONResponse:
        """阶段 3：长期记忆事实与用户偏好。"""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from agent import memory as agent_memory

        def _collect() -> dict[str, Any]:
            facts = [
                {
                    "id": str(fact.get("id") or ""),
                    "text": str(fact.get("text") or ""),
                    "created_at": str(fact.get("created_at") or ""),
                }
                for fact in agent_memory.list_facts()
            ]
            return {"facts": facts, "preferences": agent_memory.load_preferences()}

        try:
            payload = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def patch_preferences_endpoint(request: Request) -> JSONResponse:
        """阶段 3：局部更新用户偏好，合并后写回偏好文件。"""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非法 JSON 由接口回成 400，而不是 500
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
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            files, warnings = await asyncio.to_thread(
                _read_project_rules, agent_config.workspace_root()
            )
        except Exception as exc:  # noqa: BLE001 - unreadable workspace must not crash the app
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"files": files, "warnings": warnings})

    async def logs_endpoint(request: Request) -> JSONResponse:
        """P3-3: tail the agent log or the desktop shell log."""
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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

    async def patch_session_endpoint(request: Request) -> JSONResponse:
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            session_id = validate_session_id(request.path_params["session_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            body = await request.json()
        except Exception:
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
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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
        supplied = request.headers.get("x-pa-token", "")
        if not _token_matches(supplied, daemon.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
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

    routes: list[Any] = [
        WebSocketRoute("/ws", websocket_endpoint),
        Route("/api/health", health_endpoint, methods=["GET"]),
        Route("/api/sessions", list_sessions_endpoint, methods=["GET"]),
        Route("/api/models", models_endpoint, methods=["GET"]),
        Route("/api/tasks", tasks_endpoint, methods=["GET"]),
        Route("/api/runs", runs_endpoint, methods=["GET"]),
        Route("/api/tools", tools_endpoint, methods=["GET"]),
        Route("/api/diagnostics", diagnostics_endpoint, methods=["GET"]),
        Route("/api/memory", memory_endpoint, methods=["GET"]),
        Route(
            "/api/preferences",
            patch_preferences_endpoint,
            methods=["PATCH"],
        ),
        Route("/api/project-rules", project_rules_endpoint, methods=["GET"]),
        Route("/api/mcp", mcp_status_endpoint, methods=["GET"]),
        Route("/api/mcp/reload", mcp_reload_endpoint, methods=["POST"]),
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
    app.state.daemon = daemon
    app.state.store = daemon.store
    app.state.runtime = daemon.runtime
    app.state.events = daemon.events
    app.state.approvals = daemon.approvals
    return app


def serve(
    host: str = "127.0.0.1",
    port: int = 0,
    data_dir: str | Path | None = None,
    web_dir: str | Path | None = None,
    token: str | None = None,
) -> None:
    if host != "127.0.0.1":
        raise ValueError("The daemon only binds to 127.0.0.1")
    app = create_app(
        {
            "data_dir": data_dir or get_settings().data_dir,
            "web_dir": Path(web_dir) if web_dir is not None else None,
            "token": token,
        }
    )
    daemon: Daemon = app.state.daemon
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        actual_port = int(sock.getsockname()[1])
        _atomic_write(daemon.daemon_dir / "port", str(actual_port) + "\n")
        server.run(sockets=[sock])
    finally:
        sock.close()
        daemon.close()
