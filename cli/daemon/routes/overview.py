"""模型目录、后台任务与运行记录路由（只读概览）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent import provider

from ..runtime import validate_session_id
from .common import (
    DEFAULT_RUNS_LIMIT,
    MAX_RUNS_LIMIT,
    _run_payload,
    _task_payload,
)

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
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

    return [
        Route("/api/models", models_endpoint, methods=["GET"]),
        Route("/api/tasks", tasks_endpoint, methods=["GET"]),
        Route("/api/runs", runs_endpoint, methods=["GET"]),
    ]
