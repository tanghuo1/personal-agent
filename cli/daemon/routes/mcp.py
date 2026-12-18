"""MCP 状态与配置管理、日志读取路由。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .common import (
    DEFAULT_LOG_LINES,
    LOG_NAMES,
    MAX_LOG_LINES,
    _log_path,
    _mcp_payload,
    _tail_lines,
)

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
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

    return [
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
    ]
