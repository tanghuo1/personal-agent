"""WebSocket 传输层：单连接事件队列与每会话订阅流。"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import threading
from collections.abc import Callable
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from . import protocol
from .redaction import redact_params
from .runtime import BusyError, RequestConflictError, validate_session_id

logger = logging.getLogger("daemon.server")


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
            params = redact_params(data.get("params"))
            request = protocol.approval_request(
                data["id"],
                data["tool"],
                params,
                risk=data.get("risk"),
                session_id=event.get("sessionId"),
                preview=data.get("preview"),
            )
            self.send_threadsafe(request)
            if "params" in data:
                event = {**event, "data": {**data, "params": params}}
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
            params = redact_params(data.get("params"))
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
