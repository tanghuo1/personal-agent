"""Loopback-only Starlette WebSocket transport for the desktop daemon."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import secrets
import socket
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from agent import config as agent_config

from agent.config import get_settings

from . import protocol
from .approvals import ApprovalRegistry
from .events import EventHub
from .runtime import BusyError, Runtime
from .store import Store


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
        self.events = EventHub(self.store)
        self.approvals = ApprovalRegistry()
        self.runtime = Runtime(
            self.store,
            self.events,
            self.approvals,
            data_dir=config.data_dir,
            approval_timeout=config.approval_timeout,
        )

    def close(self) -> None:
        self.runtime.close()


class Connection:
    """One authenticated socket; all writes pass through one asyncio queue."""

    def __init__(self, daemon: Daemon, websocket: WebSocket) -> None:
        self.daemon = daemon
        self.websocket = websocket
        self.loop = asyncio.get_running_loop()
        self.outgoing: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.unsubscribers: dict[str, Any] = {}

    def send(self, message: dict[str, Any]) -> None:
        protocol.validate_server_message(message)
        self.outgoing.put_nowait(message)

    def send_threadsafe(self, message: dict[str, Any]) -> None:
        self.loop.call_soon_threadsafe(self.send, message)

    async def writer(self) -> None:
        while (message := await self.outgoing.get()) is not None:
            await self.websocket.send_text(protocol.dumps(message))

    def subscribe(self, session_id: str, after_seq: int = 0) -> None:
        if session_id in self.unsubscribers:
            return

        def receive(event: dict[str, Any]) -> None:
            if event["name"] == protocol.EVENT_APPROVAL_REQUEST:
                data = event["data"]
                request = protocol.approval_request(
                    data["id"],
                    data["tool"],
                    data.get("params"),
                    risk=data.get("risk"),
                    session_id=event.get("sessionId"),
                )
                self.send_threadsafe(request)
            self.send_threadsafe(event)

        backlog, unsubscribe = self.daemon.events.subscribe_replay(
            session_id, after_seq, receive
        )
        for event in backlog:
            self.send(event)
        self.unsubscribers[session_id] = unsubscribe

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
        if not hmac.compare_digest(str(first["token"]), self.daemon.token):
            await self.websocket.send_text(
                protocol.dumps(protocol.error(protocol.ERROR_BAD_TOKEN, "Invalid daemon token"))
            )
            await self.websocket.close(code=1008)
            return
        session_id = first.get("sessionId", "default")
        last_seq = first.get("lastSeq", 0)
        if not isinstance(session_id, str) or not isinstance(last_seq, int) or isinstance(last_seq, bool):
            await self.websocket.send_text(
                protocol.dumps(protocol.error(protocol.ERROR_BAD_MESSAGE, "Invalid hello cursor"))
            )
            await self.websocket.close(code=1008)
            return
        if self.daemon.store.get_session(session_id) is None:
            settings = get_settings()
            self.daemon.store.upsert_session(
                session_id,
                model=settings.default_model or settings.model,
                permission_mode=settings.permission_mode,
            )
        writer = asyncio.create_task(self.writer())
        try:
            self.send(protocol.welcome(self.daemon.runtime_id, self.daemon.epoch))
            self.send(self.snapshot(session_id))
            self.subscribe(session_id, last_seq)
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
            for unsubscribe in self.unsubscribers.values():
                unsubscribe()
            await self.outgoing.put(None)
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await writer

    async def handle(self, message: dict[str, Any]) -> None:
        kind = message["type"]
        if kind == protocol.CLIENT_PROMPT:
            request_id = message["requestId"]
            session_id = message["sessionId"]
            self.subscribe(session_id)
            try:
                turn = self.daemon.runtime.start_turn(
                    session_id,
                    request_id,
                    message["text"],
                    model=message.get("model"),
                    permission_mode=message.get("permission"),
                    mode=message.get("mode", "normal"),
                )
            except BusyError:
                self.send(
                    protocol.receipt(
                        request_id, protocol.RECEIPT_REJECTED, message="Session already has an active turn"
                    )
                )
                self.send(protocol.error(protocol.ERROR_BUSY, "Session is busy", request_id=request_id))
                return
            except ValueError as exc:
                self.send(protocol.receipt(request_id, protocol.RECEIPT_REJECTED, message=str(exc)))
                return
            self.send(protocol.receipt(request_id, protocol.RECEIPT_ACCEPTED))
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
                )
            )
        elif kind == protocol.CLIENT_APPROVAL_RESPOND:
            approval_id = message["id"]
            decision = message["decision"]
            if not self.daemon.approvals.resolve(approval_id, decision):
                self.send(protocol.error(protocol.ERROR_BAD_MESSAGE, "Unknown or resolved approval"))
                return
            self.daemon.store.resolve_approval(approval_id, decision)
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

    routes: list[Any] = [WebSocketRoute("/ws", websocket_endpoint)]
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
