"""工具/技能清单、浏览器 profile、技能安装与诊断用量路由。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import protocol

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
    async def tools_endpoint(request: Request) -> JSONResponse:
        """阶段 3：工具 / 技能 / 提示词清单（仅摘要，不下发正文与 handler）。"""
        from agent import skills as agent_skills
        from tools import registry as tool_registry

        def _collect() -> dict[str, Any]:
            tools: list[dict[str, Any]] = []
            for schema in tool_registry.get_tool_schemas():
                function = schema.get("function") if isinstance(schema, dict) else None
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "")
                if not name:
                    continue
                entry: dict[str, Any] = {
                    "name": name,
                    "description": str(function.get("description") or ""),
                }
                parameters = function.get("parameters")
                if isinstance(parameters, dict):
                    entry["parameters"] = parameters
                tools.append(entry)
            skills = agent_skills.scan_skills()
            prompts = agent_skills.scan_prompts()
            return {
                "tools": tools,
                "skills": [
                    {
                        "name": str(skill.name),
                        "description": str(skill.description or ""),
                        "source": str(skill.source),
                        **(
                            {
                                "installed": True,
                                "thirdParty": True,
                                "origin": str(getattr(skill, "origin", "") or ""),
                                "ref": str(getattr(skill, "origin_ref", "") or ""),
                            }
                            if getattr(skill, "third_party", False)
                            else {}
                        ),
                    }
                    for skill in skills.skills
                ],
                "prompts": [
                    {
                        "name": str(prompt.name),
                        "description": str(prompt.description or ""),
                        "source": str(prompt.source),
                    }
                    for prompt in prompts.templates
                ],
                "warnings": [str(item) for item in [*skills.warnings, *prompts.warnings]],
            }

        try:
            payload = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - a broken registry must not crash the app
            logger.exception("读取工具清单失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def browser_profile_endpoint(request: Request) -> JSONResponse:
        """F6：GET /api/browser-profile：持久 profile 开关与目录状态。"""
        from tools import browser_tool

        try:
            payload = await asyncio.to_thread(browser_tool.persistent_profile_status)
        except Exception as exc:  # noqa: BLE001 - 状态读取失败不崩 daemon
            logger.exception("读取浏览器 profile 状态失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    async def clear_browser_profile_endpoint(request: Request) -> JSONResponse:
        """F6：POST /api/browser-profile/clear：设置页一键清除持久 profile。"""
        from tools import browser_tool

        try:
            result = await asyncio.to_thread(browser_tool.clear_persistent_profile)
        except Exception as exc:  # noqa: BLE001 - 清理失败不崩 daemon
            logger.exception("清除浏览器持久 profile 失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if not result.get("ok"):
            return JSONResponse(
                {
                    "error": str(result.get("message") or "清除失败"),
                    "cleared": False,
                    "persistent": bool(data.get("persistent")),
                    "profileDir": str(data.get("profileDir") or ""),
                    "exists": bool(data.get("exists")),
                },
                status_code=502,
            )
        return JSONResponse(
            {
                "ok": True,
                "cleared": bool(data.get("cleared")),
                "persistent": bool(data.get("persistent")),
                "profileDir": str(data.get("profileDir") or ""),
                "exists": bool(data.get("exists")),
            }
        )

    async def skill_install_preview_endpoint(request: Request) -> JSONResponse:
        """F4：技能安装预览（只读，不落盘；返回确认 token 与完整文件/SKILL.md）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非法 JSON 回 400，而不是 500
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        source = body.get("source")
        if not isinstance(source, str) or not source.strip():
            return JSONResponse({"error": "source 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            plan = await asyncio.to_thread(agent_skills.prepare_skill_install, source)
        except agent_skills.SkillInstallError as exc:
            return JSONResponse(
                {"error": exc.message, "rejected": exc.rejected, "code": exc.code},
                status_code=400,
            )
        except Exception as exc:  # noqa: BLE001 - 预览失败不拖垮 daemon
            logger.exception("技能安装预览失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(plan.as_dict())

    async def skill_install_confirm_endpoint(request: Request) -> JSONResponse:
        """F4：用户确认预览后安装技能（任何权限模式都必须走到这一步）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        token = body.get("token")
        if not isinstance(token, str) or not token.strip():
            return JSONResponse({"error": "token 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.confirm_skill_install, token)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "invalid_token" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("安装技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def remove_skill_endpoint(request: Request) -> JSONResponse:
        """F4：移除用户目录下已安装的技能。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return JSONResponse({"error": "name 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.remove_installed_skill, name)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("移除技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def delete_skill_endpoint(request: Request) -> JSONResponse:
        """F4：DELETE /api/skills/{name} 移除已安装技能（与 POST /api/skills/remove 等价）。"""
        name = str(request.path_params.get("name") or "").strip()
        if not name:
            return JSONResponse({"error": "name 必须是非空字符串"}, status_code=400)
        from agent import skills as agent_skills

        try:
            result = await asyncio.to_thread(agent_skills.remove_installed_skill, name)
        except agent_skills.SkillInstallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("移除技能失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    async def diagnostics_endpoint(request: Request) -> JSONResponse:
        """CLI-P0-01/05: read-only self-check report for the desktop."""
        from agent import diagnostics as agent_diagnostics

        def _collect() -> dict[str, Any]:
            return agent_diagnostics.collect_diagnostics(
                data_dir=daemon.config.data_dir,
                protocol_version=protocol.PROTOCOL_VERSION,
            )

        try:
            report = await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001 - a broken self-check must not crash the app
            logger.exception("读取诊断报告失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(report)

    async def usage_endpoint(request: Request) -> JSONResponse:
        """F10：用量面板数据（今日/本月/上限/按模型拆分），首次达 80% 补发通知。"""
        from agent import usage_limits

        try:
            payload = await asyncio.to_thread(usage_limits.get_report)
        except Exception as exc:  # noqa: BLE001 - usage ledger failure must not crash the app
            logger.exception("读取用量失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(payload)

    return [
        Route("/api/tools", tools_endpoint, methods=["GET"]),
        Route("/api/browser-profile", browser_profile_endpoint, methods=["GET"]),
        Route(
            "/api/browser-profile/clear",
            clear_browser_profile_endpoint,
            methods=["POST"],
        ),
        Route("/api/skills/install", skill_install_preview_endpoint, methods=["POST"]),
        Route(
            "/api/skills/install/confirm",
            skill_install_confirm_endpoint,
            methods=["POST"],
        ),
        Route("/api/skills/remove", remove_skill_endpoint, methods=["POST"]),
        Route("/api/skills/{name}", delete_skill_endpoint, methods=["DELETE"]),
        Route("/api/diagnostics", diagnostics_endpoint, methods=["GET"]),
        Route("/api/usage", usage_endpoint, methods=["GET"]),
    ]
