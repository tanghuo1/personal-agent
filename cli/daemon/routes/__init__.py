"""daemon 路由包：按业务组拆分，``build_routes`` 保持原有路由注册顺序。"""

from __future__ import annotations

from typing import Any

from starlette.routing import Route

from . import (
    core,
    integrations,
    mcp,
    memory,
    notifications,
    overview,
    parked,
    schedules,
    sessions,
    tools,
)


def build_routes(daemon: Any) -> list[Route]:
    """返回 HTTP 路由（不含 WebSocket 与静态资源挂载）。"""
    routes: list[Route] = []
    routes.extend(core.build_routes(daemon))
    routes.extend(notifications.build_routes(daemon))
    routes.extend(parked.build_routes(daemon))
    routes.extend(integrations.build_routes(daemon))
    routes.extend(sessions.build_routes(daemon))
    routes.extend(overview.build_routes(daemon))
    routes.extend(schedules.build_routes(daemon))
    routes.extend(tools.build_routes(daemon))
    routes.extend(memory.build_routes(daemon))
    routes.extend(mcp.build_routes(daemon))
    routes.extend(sessions.build_detail_routes(daemon))
    return routes
