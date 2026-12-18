"""会话路由：列表、详情分页、配置更新、删除与检查点（F8/P3）。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent import config as agent_config

from .. import protocol
from ..runtime import validate_session_id
from ..store import HistoryRestoreError
from .common import (
    DEFAULT_SESSION_PAGE_LIMIT,
    MAX_CHECKPOINT_LABEL_LENGTH,
    MAX_SESSION_PAGE_LIMIT,
    MAX_SESSION_TITLE_LENGTH,
    _include_archived,
    _remove_session_directory,
    _session_active_payloads,
)

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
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

    return [
        Route("/api/sessions", list_sessions_endpoint, methods=["GET"]),
    ]


def build_detail_routes(daemon: Any) -> list[Route]:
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

    return [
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
