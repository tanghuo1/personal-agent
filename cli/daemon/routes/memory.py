"""记忆事实、规则提议、用户偏好与项目规则路由。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent import config as agent_config
from agent import project_rules

from .common import (
    _apply_preferences_patch,
    _read_project_rules,
    _validate_preferences_patch,
)

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
    async def memory_endpoint(request: Request) -> JSONResponse:
        """阶段 3：长期记忆事实与用户偏好；``?q=`` 走混合检索过滤。"""
        from agent import memory as agent_memory

        query = str(request.query_params.get("q") or "").strip()

        def _collect() -> dict[str, Any]:
            source = (
                agent_memory.search_facts(query)
                if query
                else agent_memory.list_facts()
            )
            facts = []
            for fact in source:
                row: dict[str, Any] = {
                    "id": str(fact.get("id") or ""),
                    "text": str(fact.get("text") or ""),
                    "created_at": str(fact.get("created_at") or ""),
                }
                # M13：仅在需要时附带新字段，保持旧客户端/旧测试的响应形状兼容。
                if fact.get("inferred"):
                    row["inferred"] = True
                if fact.get("last_used_at"):
                    row["last_used_at"] = str(fact.get("last_used_at") or "")
                facts.append(row)
            return {"facts": facts, "preferences": agent_memory.load_preferences()}

        try:
            payload = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("读取记忆失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def confirm_memory_fact_endpoint(request: Request) -> JSONResponse:
        """M13：确认一条推断事实（inferred 置 False）。"""
        from agent.memory import facts as facts_module

        fact_id = request.path_params.get("fact_id", "")

        def _confirm() -> dict[str, Any] | None:
            if not facts_module.confirm_fact(fact_id):
                return None
            target = facts_module._normalize_id(fact_id)
            for fact in facts_module.list_facts():
                if str(fact.get("id") or "").lower() == target:
                    return fact
            return {"id": target, "inferred": False}

        try:
            fact = await asyncio.to_thread(_confirm)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("确认记忆事实失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if fact is None:
            return JSONResponse({"error": "事实不存在"}, status_code=404)
        return JSONResponse({"ok": True, "fact": fact})

    async def delete_memory_fact_endpoint(request: Request) -> JSONResponse:
        """M13：删除一条事实记忆。"""
        from agent.memory import facts as facts_module

        fact_id = request.path_params.get("fact_id", "")
        try:
            deleted = await asyncio.to_thread(facts_module.forget_fact, fact_id)
        except Exception as exc:  # noqa: BLE001 - memory storage must not crash the app
            logger.exception("删除记忆事实失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not deleted:
            return JSONResponse({"error": "事实不存在"}, status_code=404)
        return JSONResponse({"ok": True, "deleted": fact_id})

    async def rule_proposals_endpoint(request: Request) -> JSONResponse:
        """F5：列出待确认规则提议（只列未保存/未忽略的条目）。"""
        try:
            proposals = await asyncio.to_thread(project_rules.list_rule_proposals)
        except Exception as exc:  # noqa: BLE001 - proposal storage must not crash the app
            logger.exception("读取待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"proposals": proposals})

    async def save_rule_proposal_endpoint(request: Request) -> JSONResponse:
        """F5：用户确认保存一条待确认规则（写入项目/用户规则文件）。"""
        proposal_id = request.path_params.get("proposal_id", "")
        try:
            saved = await asyncio.to_thread(
                project_rules.save_rule_proposal, proposal_id
            )
        except Exception as exc:  # noqa: BLE001 - save failure must not crash the app
            logger.exception("保存待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if saved is None:
            return JSONResponse({"error": "待确认规则不存在"}, status_code=404)
        return JSONResponse({"ok": True, "proposal": saved})

    async def dismiss_rule_proposal_endpoint(request: Request) -> JSONResponse:
        """F5：忽略一条待确认规则。"""
        proposal_id = request.path_params.get("proposal_id", "")
        try:
            dismissed = await asyncio.to_thread(
                project_rules.dismiss_rule_proposal, proposal_id
            )
        except Exception as exc:  # noqa: BLE001 - dismiss failure must not crash the app
            logger.exception("忽略待确认规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not dismissed:
            return JSONResponse({"error": "待确认规则不存在"}, status_code=404)
        return JSONResponse({"ok": True, "dismissed": proposal_id})

    async def patch_preferences_endpoint(request: Request) -> JSONResponse:
        """阶段 3：局部更新用户偏好，合并后写回偏好文件。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非法 JSON 由接口回成 400，而不是 500
            logger.exception("更新偏好请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        error = _validate_preferences_patch(body)
        if error is not None:
            return JSONResponse({"error": error}, status_code=400)
        try:
            preferences = await asyncio.to_thread(
                _apply_preferences_patch, dict(body)
            )
        except Exception as exc:  # noqa: BLE001 - 存储故障必须变成 502，不能拖垮进程
            logger.warning("保存用户偏好失败：%s", exc)
            return JSONResponse({"error": f"偏好保存失败：{exc}"}, status_code=502)
        return JSONResponse({"preferences": preferences})

    async def project_rules_endpoint(request: Request) -> JSONResponse:
        """阶段 3：工作区根目录下固定名称的规则文件（只读，正文有上限）。"""
        try:
            files, warnings = await asyncio.to_thread(
                _read_project_rules, agent_config.workspace_base()
            )
        except Exception as exc:  # noqa: BLE001 - unreadable workspace must not crash the app
            logger.exception("读取项目规则失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"files": files, "warnings": warnings})

    return [
        Route("/api/memory", memory_endpoint, methods=["GET"]),
        Route(
            "/api/memory/{fact_id}/confirm",
            confirm_memory_fact_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/memory/{fact_id}",
            delete_memory_fact_endpoint,
            methods=["DELETE"],
        ),
        Route("/api/rule-proposals", rule_proposals_endpoint, methods=["GET"]),
        Route(
            "/api/rule-proposals/{proposal_id}/save",
            save_rule_proposal_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/rule-proposals/{proposal_id}/dismiss",
            dismiss_rule_proposal_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/preferences",
            patch_preferences_endpoint,
            methods=["PATCH"],
        ),
        Route("/api/project-rules", project_rules_endpoint, methods=["GET"]),
    ]
