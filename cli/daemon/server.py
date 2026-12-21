"""Loopback-only Starlette WebSocket transport for the desktop daemon.

路由按业务组拆到 :mod:`daemon.routes`，状态/连接/共享辅助分别位于
``daemon.state`` 与 ``daemon.connection``；本模块保留原有公开导入路径。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from agent import config as agent_config
from agent import project_rules, provider
from agent.config import get_settings

from . import mobile as mobile_ui
from . import protocol
from .automation import AutomationRunner
from .connection import (
    MAX_REPLAY_EVENTS,
    MAX_SUBSCRIPTIONS_PER_CONNECTION,
    _CRITICAL_EVENT_NAMES,
    Connection,
    _SessionStream,
    _checked_session_id,
    _token_matches,
)
from .routes import build_routes
from .routes.common import (
    DEFAULT_LOG_LINES,
    DEFAULT_RUNS_LIMIT,
    DEFAULT_SESSION_PAGE_LIMIT,
    LOG_NAMES,
    MAX_CHECKPOINT_LABEL_LENGTH,
    MAX_LOG_LINES,
    MAX_PREFERENCE_EXTRA_KEYS,
    MAX_PREFERENCE_NAME_LENGTH,
    MAX_PREFERENCE_TONE_LENGTH,
    MAX_RUNS_LIMIT,
    MAX_SESSION_PAGE_LIMIT,
    MAX_SESSION_TITLE_LENGTH,
    PREFERENCES_FIELDS,
    PREFERENCES_PERSONAS,
    PREFERENCES_REPLY_LENGTHS,
    PREFERENCES_STRUCTURES,
    _PREFERENCES_WRITE_LOCK,
    _action_payload,
    _apply_preferences_patch,
    _include_archived,
    _lan_ip,
    _log_path,
    _mcp_payload,
    _mobile_enabled,
    _mobile_port,
    _notification_payload,
    _read_project_rules,
    _remove_session_directory,
    _run_payload,
    _schedule_payload,
    _session_active_payloads,
    _tail_lines,
    _task_payload,
    _validate_preferences_patch,
)
from .schedule import parse_cron
from .state import Daemon, DaemonConfig, _config
from .token_perms import restrict_token_file
from .version import DAEMON_VERSION, _package_version

# 兼容既有测试/调用方：规则文件白名单与上限由共享模块定义。
PROJECT_RULE_FILES = project_rules.PROJECT_RULE_FILES
MAX_PROJECT_RULE_BYTES = project_rules.MAX_PROJECT_RULE_BYTES

logger = logging.getLogger("daemon.server")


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
        from .runtime_state import (
            enter_daemon_runtime,
            enter_mail_queue_runtime,
            exit_daemon_runtime,
            exit_mail_queue_runtime,
        )

        enter_daemon_runtime()
        enter_mail_queue_runtime()
        try:
            yield
        finally:
            exit_daemon_runtime()
            scheduler_task.cancel()
            mail_queue_task.cancel()
            if automation_task is not None:
                automation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await scheduler_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await mail_queue_task
            exit_mail_queue_runtime()
            if automation_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await automation_task
            await asyncio.to_thread(daemon.close)

    routes: list[Any] = [
        WebSocketRoute("/ws", websocket_endpoint),
        *build_routes(daemon),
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
