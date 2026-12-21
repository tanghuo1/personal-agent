"""局域网只读手机端 + 审批（P5-1）。

独立的 Starlette app，只有以下能力：
- ``GET /``：手机端单文件页面；
- ``GET /api/summary``：会话列表 + 运行中回合；
- ``GET /api/sessions/{id}/transcript``：最近 N 轮只读转录；
- ``GET /api/approvals``：当前 pending 审批；
- ``POST /api/approvals/{id}``：唯一写操作（allow / deny）。

鉴权使用独立 token（``<daemon_dir>/mobile-token``），主 daemon token 打这个
app 一律 401。没有任何发消息、改会话、删会话、checkpoint、MCP、preferences
或 schedules 路由。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import tempfile
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from . import protocol
from .mobile_auth import AuthTracker
from .redaction import redact_params

logger = logging.getLogger(__name__)

MOBILE_TOKEN_FILENAME = "mobile-token"
MOBILE_HOST_AUTO = "auto"
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
MOBILE_HOST_NO_TAILSCALE_MESSAGE = (
    "未找到 Tailscale 地址，请显式设置 MOBILE_HOST"
)
MOBILE_DISABLED_MESSAGE = (
    "手机端未启用：请设置 MOBILE_ENABLED=1 后重启守护进程"
)
MAX_APPROVAL_PARAMS_CHARS = 2000
DEFAULT_TRANSCRIPT_LIMIT = 50
MAX_TRANSCRIPT_LIMIT = 100


def _mobile_html_path() -> Path:
    """手机页文件路径：仓库 ``desktop/mobile/index.html``（可用环境变量覆盖目录）。"""
    override = os.getenv("PERSONAL_AGENT_MOBILE_DIR", "").strip()
    if override:
        return Path(override) / "index.html"
    return Path(__file__).resolve().parents[2] / "desktop" / "mobile" / "index.html"


def list_local_ipv4_addresses() -> list[str]:
    """枚举本机 IPv4 地址（标准库实现；测试可替换此函数）。"""
    addresses: list[str] = []
    try:
        infos = socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM
        )
    except OSError:
        infos = []
    for info in infos:
        try:
            addr = info[4][0]
        except (IndexError, TypeError):
            continue
        if isinstance(addr, str) and addr not in addresses:
            addresses.append(addr)
    return addresses


def resolve_mobile_host(
    raw: str | None = None, *, warn_on_wildcard: bool = True
) -> str:
    """解析手机端监听地址。

    ``auto``（默认）只选择本机 Tailscale 网段（100.64.0.0/10）地址；
    找不到时抛 :class:`ValueError`，消息提示显式设置 MOBILE_HOST。
    显式 ``0.0.0.0`` 允许监听，但启动时记一次 warning。
    """
    value = (
        raw if raw is not None else os.getenv("MOBILE_HOST", "")
    ).strip() or MOBILE_HOST_AUTO
    if value.lower() == MOBILE_HOST_AUTO:
        for addr in list_local_ipv4_addresses():
            try:
                parsed = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if parsed in TAILSCALE_NETWORK:
                return addr
        raise ValueError(MOBILE_HOST_NO_TAILSCALE_MESSAGE)
    if value == "0.0.0.0" and warn_on_wildcard:
        logger.warning(
            "MOBILE_HOST=0.0.0.0：手机端将监听所有网络接口，请确保仅在可信网络使用"
        )
    return value


def build_mobile_pair_url(
    host: str, port: int, token: str, *, fallback_address: str = "127.0.0.1"
) -> str:
    """生成配对 URL：``http://<地址>:<端口>/#token=<token>``。"""
    value = str(host or "").strip()
    address = (
        str(fallback_address or "127.0.0.1")
        if value in {"", "0.0.0.0", "::", MOBILE_HOST_AUTO}
        else value
    )
    return f"http://{address}:{int(port)}/#token={token}"


def load_or_create_mobile_token(
    daemon_dir: Path, *, main_token: str | None = None
) -> str:
    """读取或生成手机端 token，原子写入 ``<daemon_dir>/mobile-token``。

    与主 daemon token 必须不同；若文件里恰好是主 token（旧文件/手工写坏），
    会重新生成并覆盖。
    """
    directory = Path(daemon_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MOBILE_TOKEN_FILENAME
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""

    collision = bool(
        main_token and token and hmac.compare_digest(token, str(main_token))
    )
    if not token or collision:
        token = secrets.token_urlsafe(24)
        while main_token and hmac.compare_digest(token, str(main_token)):
            token = secrets.token_urlsafe(24)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{MOBILE_TOKEN_FILENAME}.", suffix=".tmp", dir=str(directory)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(token + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
    try:
        path.chmod(0o600)
    except OSError:
        pass
    # L6：Windows 上收紧 token 文件 ACL（非 Windows 跳过，失败只警告）。
    from .token_perms import restrict_token_file

    restrict_token_file(path)
    return token


def _daemon_version() -> str:
    try:
        from .server import DAEMON_VERSION

        return str(DAEMON_VERSION)
    except Exception:  # noqa: BLE001 - 版本只用于展示
        return "0.0.0"


def _active_payloads(daemon: Any) -> dict[str, dict[str, Any]]:
    """复用主 daemon 的运行中回合快照逻辑。"""
    try:
        from .server import _session_active_payloads

        return _session_active_payloads(daemon)
    except Exception:  # noqa: BLE001 - active 是增强项
        return {}


def _unauthorized() -> JSONResponse:
    return JSONResponse({"error": "unauthorized"}, status_code=401)


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


def _truncate_params(params: Any) -> tuple[str, bool]:
    try:
        text = json.dumps(params, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(params)
    if len(text) <= MAX_APPROVAL_PARAMS_CHARS:
        return text, False
    return text[:MAX_APPROVAL_PARAMS_CHARS], True


def create_mobile_app(daemon: Any, token: str) -> Starlette:
    """创建只读手机端 app；``daemon`` 为主 daemon 实例。"""
    expected = str(token or "")
    auth_tracker = AuthTracker()

    def _client_ip(request: Request) -> str:
        client = request.client
        host = getattr(client, "host", None) if client is not None else None
        return str(host or "unknown")

    def authorized(request: Request) -> bool:
        if not expected:
            return False
        candidates = [
            request.headers.get("x-pa-mobile-token", ""),
            request.query_params.get("t", ""),
        ]
        for supplied in candidates:
            if supplied and hmac.compare_digest(
                supplied.encode("utf-8"), expected.encode("utf-8")
            ):
                return True
        return False

    def auth_error(request: Request) -> JSONResponse | None:
        """通过返回 None；失败按来源 IP 计数，锁定时回 429。"""
        ip = _client_ip(request)
        if auth_tracker.is_locked(ip):
            return JSONResponse(
                {"error": "too many failed attempts, try again later"},
                status_code=429,
            )
        if authorized(request):
            auth_tracker.reset(ip)
            return None
        auth_tracker.record_failure(ip)
        return _unauthorized()

    async def index(request: Request) -> Any:
        denied = auth_error(request)
        if denied is not None:
            return denied
        path = _mobile_html_path()
        try:
            html = path.read_text(encoding="utf-8")
        except OSError as exc:
            return JSONResponse(
                {"error": f"手机页面不可用：{exc}"}, status_code=503
            )
        return HTMLResponse(html)

    async def summary(request: Request) -> Any:
        denied = auth_error(request)
        if denied is not None:
            return denied
        active_by_session = _active_payloads(daemon)
        sessions: list[dict[str, Any]] = []
        try:
            rows = daemon.store.list_sessions(True)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=500)
        for row in rows:
            session_id = str(row.get("id") or "")
            active = active_by_session.get(session_id)
            sessions.append(
                {
                    "id": session_id,
                    "title": str(row.get("title") or session_id),
                    "status": str((active or {}).get("status") or "idle"),
                    "updatedAt": float(row.get("updated_at") or 0.0),
                    "active": active,
                }
            )
        return JSONResponse(
            {
                "sessions": sessions,
                "activeCount": sum(1 for item in sessions if item["active"]),
                "daemon": {"version": _daemon_version()},
            }
        )

    async def transcript(request: Request) -> Any:
        denied = auth_error(request)
        if denied is not None:
            return denied
        raw_session_id = request.path_params.get("session_id", "")
        try:
            from .runtime import validate_session_id

            session_id = validate_session_id(str(raw_session_id))
        except ValueError as exc:
            return _bad_request(str(exc))
        raw_limit = request.query_params.get("limit", str(DEFAULT_TRANSCRIPT_LIMIT)).strip()
        try:
            limit = int(raw_limit)
        except ValueError:
            return _bad_request("limit must be an integer")
        if limit < 1:
            return _bad_request("limit must be positive")
        limit = min(limit, MAX_TRANSCRIPT_LIMIT)
        try:
            session = daemon.store.get_session(session_id)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=500)
        if session is None:
            return JSONResponse({"error": "session not found"}, status_code=404)
        try:
            turns = daemon.store.list_turns(session_id, limit)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=500)
        items = [
            {
                "id": str(turn.get("id") or ""),
                "prompt": str(turn.get("prompt") or ""),
                "reply": turn.get("reply"),
                "status": str(turn.get("status") or ""),
                "startedAt": (
                    float(turn["started_at"])
                    if turn.get("started_at") is not None
                    else None
                ),
                "finishedAt": (
                    float(turn["finished_at"])
                    if turn.get("finished_at") is not None
                    else None
                ),
            }
            for turn in reversed(turns)
        ]
        return JSONResponse({"sessionId": session_id, "turns": items})

    async def approvals(request: Request) -> Any:
        denied = auth_error(request)
        if denied is not None:
            return denied
        items: list[dict[str, Any]] = []
        for item in daemon.approvals.pending(None):
            denial = item.get("denial") if isinstance(item.get("denial"), dict) else {}
            params_text, truncated = _truncate_params(
                redact_params(item.get("params") or {})
            )
            entry: dict[str, Any] = {
                "id": str(item.get("id") or ""),
                "tool": str(item.get("tool") or ""),
                "sessionId": item.get("sessionId"),
                "turnId": item.get("turnId"),
                "risk": str(denial.get("risk") or "confirmation"),
                "params": params_text,
                "paramsTruncated": truncated,
            }
            if isinstance(item.get("preview"), dict):
                entry["preview"] = item["preview"]
            items.append(entry)
        return JSONResponse({"approvals": items, "count": len(items)})

    async def decide_approval(request: Request) -> Any:
        denied = auth_error(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _bad_request("body must be valid JSON")
        if not isinstance(body, dict):
            return _bad_request("body must be an object")
        decision = body.get("decision")
        if decision not in ("allow", "deny"):
            return _bad_request("decision must be 'allow' or 'deny'")
        approval_id = str(request.path_params.get("approval_id") or "")
        wire = (
            protocol.APPROVAL_ALLOW_ONCE
            if decision == "allow"
            else protocol.APPROVAL_DENY
        )
        pending = daemon.approvals.get(approval_id)
        if pending is None:
            row = None
            try:
                row = daemon.store.get_approval(approval_id)
            except Exception:  # noqa: BLE001
                row = None
            if row is None or row.get("status") != "pending":
                return JSONResponse({"error": "approval not found"}, status_code=404)
            # store 里还 pending、内存 registry 里已经没了：刚好被超时摘掉。
            return JSONResponse({"error": "approval expired"}, status_code=409)
        if not daemon.approvals.resolve(approval_id, wire):
            return JSONResponse({"error": "approval expired"}, status_code=409)
        daemon.store.resolve_approval(approval_id, wire)
        return JSONResponse(
            {"ok": True, "id": approval_id, "decision": decision}
        )

    app = Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/summary", summary, methods=["GET"]),
            Route(
                "/api/sessions/{session_id}/transcript",
                transcript,
                methods=["GET"],
            ),
            Route("/api/approvals", approvals, methods=["GET"]),
            Route(
                "/api/approvals/{approval_id}",
                decide_approval,
                methods=["POST"],
            ),
        ]
    )
    app.state.auth_tracker = auth_tracker
    return app


__all__ = [
    "MAX_APPROVAL_PARAMS_CHARS",
    "MOBILE_HOST_AUTO",
    "MOBILE_HOST_NO_TAILSCALE_MESSAGE",
    "MOBILE_TOKEN_FILENAME",
    "TAILSCALE_NETWORK",
    "build_mobile_pair_url",
    "create_mobile_app",
    "list_local_ipv4_addresses",
    "load_or_create_mobile_token",
    "resolve_mobile_host",
]
