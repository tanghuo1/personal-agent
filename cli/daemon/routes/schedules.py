"""定时任务、早报预置与语音转写路由。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import briefing_preset as briefing_preset_store
from .. import notifications as notifications_store
from .. import transcribe
from ..runtime import validate_session_id
from .common import _schedule_payload

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
    async def list_schedules_endpoint(request: Request) -> JSONResponse:
        """P4-3: all cron schedules (newest creation order from the store)."""
        try:
            rows = await asyncio.to_thread(daemon.schedules.list)
        except Exception as exc:  # noqa: BLE001 - schedule DB must not crash the app
            logger.exception("读取定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        try:
            latest_results = await asyncio.to_thread(
                notifications_store.latest_schedule_results
            )
        except Exception as exc:  # noqa: BLE001 - 结果缺失不能拖垮列表
            logger.warning("读取定时任务最近结果失败：%s", exc)
            latest_results = {}
        return JSONResponse(
            {
                "schedules": [
                    _schedule_payload(
                        row, latest_results.get(str(row.get("id", "")))
                    )
                    for row in rows
                ]
            }
        )

    async def create_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: create a schedule; malformed cron returns 400 with the field."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("创建定时任务请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        session_id = body.get("sessionId")
        prompt = body.get("prompt")
        cron = body.get("cron")
        name = body.get("name", "")
        if not isinstance(session_id, str) or not session_id.strip():
            return JSONResponse({"error": "sessionId 不能为空"}, status_code=400)
        try:
            session_id = validate_session_id(session_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not isinstance(prompt, str) or not prompt.strip():
            return JSONResponse({"error": "prompt 不能为空"}, status_code=400)
        if not isinstance(cron, str) or not cron.strip():
            return JSONResponse({"error": "cron 不能为空"}, status_code=400)
        if not isinstance(name, str):
            return JSONResponse({"error": "name 必须是字符串"}, status_code=400)
        try:
            row = await asyncio.to_thread(
                daemon.schedules.create,
                session_id,
                prompt,
                cron,
                name=name,
                created_by="user",
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("创建定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"schedule": _schedule_payload(row)}, status_code=201)

    async def briefing_preset_endpoint(request: Request) -> JSONResponse:
        """F2：GET/PUT /api/briefing-preset 读取/设置每日早报预置任务。"""
        if request.method == "GET":
            try:
                state = await asyncio.to_thread(
                    briefing_preset_store.get_briefing_preset,
                    daemon.config.data_dir,
                    daemon.schedules,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("读取每日早报设置失败")
                return JSONResponse({"error": str(exc)}, status_code=502)
            row = state.get("schedule")
            return JSONResponse(
                {
                    "enabled": bool(state["enabled"]),
                    "time": str(state["time"]),
                    "schedule": _schedule_payload(row) if row else None,
                }
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            logger.exception("更新每日早报设置请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        if "enabled" not in body:
            return JSONResponse({"error": "enabled 不能为空"}, status_code=400)
        enabled = body.get("enabled")
        raw_time = body.get("time")
        try:
            state = await asyncio.to_thread(
                briefing_preset_store.set_briefing_preset,
                daemon.config.data_dir,
                daemon.schedules,
                enabled=enabled,
                time=raw_time,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            logger.exception("更新每日早报设置失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        row = state.get("schedule")
        return JSONResponse(
            {
                "enabled": bool(state["enabled"]),
                "time": str(state["time"]),
                "schedule": _schedule_payload(row) if row else None,
            }
        )

    async def patch_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: update enabled/prompt/cron; cron validation happens in the store."""
        schedule_id = request.path_params["schedule_id"]
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("更新定时任务请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        if not any(key in body for key in ("enabled", "prompt", "cron")):
            return JSONResponse({"error": "没有可更新字段"}, status_code=400)
        enabled = body.get("enabled") if "enabled" in body else None
        prompt = body.get("prompt") if "prompt" in body else None
        cron = body.get("cron") if "cron" in body else None
        if "enabled" in body and not isinstance(enabled, bool):
            return JSONResponse({"error": "enabled 必须是布尔值"}, status_code=400)
        if "prompt" in body and (
            not isinstance(prompt, str) or not prompt.strip()
        ):
            return JSONResponse({"error": "prompt 不能为空"}, status_code=400)
        if "cron" in body and (not isinstance(cron, str) or not cron.strip()):
            return JSONResponse({"error": "cron 不能为空"}, status_code=400)
        try:
            row = await asyncio.to_thread(
                daemon.schedules.update,
                schedule_id,
                enabled=enabled,
                prompt=prompt,
                cron=cron,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("更新定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if row is None:
            return JSONResponse({"error": "schedule not found"}, status_code=404)
        return JSONResponse({"schedule": _schedule_payload(row)})

    async def delete_schedule_endpoint(request: Request) -> JSONResponse:
        """P4-3: delete one schedule; unknown id is 404."""
        schedule_id = request.path_params["schedule_id"]
        try:
            deleted = await asyncio.to_thread(
                daemon.schedules.delete, schedule_id
            )
        except Exception as exc:  # noqa: BLE001 - store failure is a 502
            logger.exception("删除定时任务失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not deleted:
            return JSONResponse({"error": "schedule not found"}, status_code=404)
        return JSONResponse({"deleted": schedule_id})

    async def transcribe_endpoint(request: Request) -> JSONResponse:
        """P4-5: raw audio -> text via the configured OpenAI-compatible upstream."""
        if not transcribe.is_configured():
            return JSONResponse(
                {"error": transcribe.NOT_CONFIGURED_MESSAGE}, status_code=503
            )
        try:
            data = await request.body()
        except Exception as exc:  # noqa: BLE001 - bad body is a client error
            logger.exception("读取音频请求体失败")
            return JSONResponse(
                {"error": f"读取音频失败：{exc}"}, status_code=400
            )
        content_type = request.headers.get("content-type", "")
        language = request.query_params.get("language")
        try:
            text = await asyncio.to_thread(
                transcribe.transcribe_audio,
                data,
                "",
                content_type,
                language,
            )
        except transcribe.TranscribeError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except Exception as exc:  # noqa: BLE001 - unexpected bridge failure
            logger.exception("语音转写失败")
            return JSONResponse(
                {"error": f"语音转写失败：{exc}"}, status_code=500
            )
        return JSONResponse({"text": text})

    return [
        Route("/api/schedules", list_schedules_endpoint, methods=["GET"]),
        Route("/api/schedules", create_schedule_endpoint, methods=["POST"]),
        Route(
            "/api/briefing-preset",
            briefing_preset_endpoint,
            methods=["GET", "PUT"],
        ),
        Route(
            "/api/schedules/{schedule_id}",
            patch_schedule_endpoint,
            methods=["PATCH"],
        ),
        Route(
            "/api/schedules/{schedule_id}",
            delete_schedule_endpoint,
            methods=["DELETE"],
        ),
        Route("/api/transcribe", transcribe_endpoint, methods=["POST"]),
    ]
