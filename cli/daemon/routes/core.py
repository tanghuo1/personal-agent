"""核心路由：健康检查、命令清单与桌面端斜杠命令执行。"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent.commands_core import COMMANDS

from .. import protocol
from ..runtime import validate_session_id
from ..version import DAEMON_VERSION

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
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
            from cli.commands import CommandContext, dispatch, parse_command
        except Exception as exc:  # noqa: BLE001 - 命令模块不可用时返回可读错误
            logger.warning("命令模块加载失败：%s", exc)
            return JSONResponse(
                {"error": f"commands unavailable: {exc}"}, status_code=500
            )
        # R11：桌面端命令一律标记为 desktop surface；带 sessionId 时绑定该会话。
        ctx = CommandContext(surface="desktop", data_dir=str(daemon.config.data_dir))
        if session_id is not None:
            from ..command_session import DesktopCommandSession

            desktop_session = DesktopCommandSession(daemon, session_id)
            ctx = CommandContext(
                session=desktop_session,
                session_manager=desktop_session.session_manager,
                surface="desktop",
                data_dir=str(daemon.config.data_dir),
            )
        parsed = parse_command(text)
        if parsed is None:
            output = ""
            target_session_id = None
        else:
            name, args = parsed
            outcome = await asyncio.to_thread(dispatch, name, args, ctx)
            output = outcome.output
            target_session_id = outcome.session_id
        payload: dict[str, Any] = {
            "output": output if isinstance(output, str) else str(output)
        }
        # B1：/session new|switch 返回目标会话 id，桌面端据此切换界面。
        if target_session_id:
            payload["sessionId"] = target_session_id
        return JSONResponse(payload)

    return [
        Route("/api/health", health_endpoint, methods=["GET"]),
        Route("/api/commands", list_commands_endpoint, methods=["GET"]),
        Route("/api/command", run_command_endpoint, methods=["POST"]),
    ]
