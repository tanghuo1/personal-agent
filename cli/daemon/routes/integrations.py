"""只读集成路由：早报、邮件、日历、监控与手机配对。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent import config as agent_config

from .. import mobile as mobile_ui
from .common import _lan_ip, _mobile_enabled, _mobile_port

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
    async def today_endpoint(request: Request) -> JSONResponse:
        """GET /api/today：早报汇总（只读工具，不经过模型）。"""
        from tools import briefing_tools

        try:
            payload = await asyncio.to_thread(briefing_tools.daily_briefing, {})
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("今日早报读取失败：%s", exc)
            return JSONResponse(
                {"error": f"今日早报读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def inbox_endpoint(request: Request) -> JSONResponse:
        """GET /api/inbox：邮件列表（只读工具，不经过模型）。"""
        from tools import mail_tools

        folder = request.query_params.get("folder") or "INBOX"
        raw_limit = request.query_params.get("limit")
        limit = 20
        if raw_limit is not None and raw_limit.strip():
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse(
                    {"error": "limit must be an integer"}, status_code=400
                )
        params = {"folder": folder, "limit": limit}
        try:
            payload = await asyncio.to_thread(mail_tools.mail_list, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("收件箱读取失败：%s", exc)
            return JSONResponse(
                {"error": f"收件箱读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mail_read_endpoint(request: Request) -> JSONResponse:
        """GET /api/mail/read：读取单封邮件正文（只读工具，不经过模型）。"""
        from tools import mail_tools

        raw_uid = (request.query_params.get("uid") or "").strip()
        if not raw_uid.isdigit() or int(raw_uid) <= 0:
            return JSONResponse({"error": "uid 必须是正整数"}, status_code=400)
        params: dict[str, Any] = {"uid": int(raw_uid)}
        folder = (request.query_params.get("folder") or "").strip()
        if folder:
            params["folder"] = folder
        account = (request.query_params.get("account") or "").strip()
        if account:
            params["account"] = account
        try:
            payload = await asyncio.to_thread(mail_tools.mail_read, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("邮件读取失败：%s", exc)
            return JSONResponse(
                {"error": f"邮件读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mail_presets_endpoint(request: Request) -> JSONResponse:
        """GET /api/mail/presets：邮箱服务商预设（公开，不需要 token）。"""
        from tools import mail_tools

        return JSONResponse(mail_tools.MAIL_PROVIDER_PRESETS)

    async def mail_test_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/test：测试账号 IMAP 连接（需要 token）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("测试邮箱请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是账号 JSON 对象"}, status_code=400)
        from tools import mail_tools

        try:
            payload = await asyncio.to_thread(mail_tools.mail_test, body)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("邮箱连接测试失败：%s", type(exc).__name__)
            return JSONResponse({"error": "邮箱连接测试失败"}, status_code=500)
        return JSONResponse(payload)

    async def mail_save_account_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/accounts：保存邮箱账号（密码进 keyring，文件只存引用）。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            logger.exception("保存邮箱请求体解析失败")
            return JSONResponse({"error": "请求体不是合法的 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "请求体必须是账号 JSON 对象"}, status_code=400)

        from agent import secrets as secret_store
        from tools import mail_tools

        def _text(key: str) -> str:
            value = body.get(key)
            return value.strip() if isinstance(value, str) else ""

        name = _text("name")
        if not name:
            return JSONResponse({"error": "账号名称不能为空"}, status_code=400)
        if len(name) > 64 or any(
            ch.isspace() or ch in "/\\" or ord(ch) < 32 for ch in name
        ):
            return JSONResponse(
                {"error": "账号名称不能包含空白、斜杠或控制字符（最多 64 字）"},
                status_code=400,
            )

        provider = (_text("provider") or "other").lower()
        preset = mail_tools.MAIL_PROVIDER_PRESETS.get(provider)
        user = _text("user") or _text("email")
        if not user:
            return JSONResponse({"error": "邮箱地址不能为空"}, status_code=400)

        auth_code = ""
        for key in (
            "pass",
            "password",
            "passwd",
            "auth_code",
            "authorization_code",
        ):
            candidate = body.get(key)
            if isinstance(candidate, str) and candidate:
                auth_code = candidate
                break
        if not auth_code:
            return JSONResponse({"error": "授权码不能为空"}, status_code=400)

        imap_host = _text("imap_host") or str((preset or {}).get("imap_host") or "")
        smtp_host = _text("smtp_host") or str((preset or {}).get("smtp_host") or "")
        if not imap_host or not smtp_host:
            return JSONResponse(
                {"error": "「其他」服务商需要填写 IMAP 与 SMTP 服务器地址"},
                status_code=400,
            )

        def _port(key: str, default: Any) -> int:
            raw_port = body.get(key)
            if raw_port is None or raw_port == "":
                port = int(default)
            elif isinstance(raw_port, bool):
                raise ValueError(key)
            elif isinstance(raw_port, int):
                port = raw_port
            elif isinstance(raw_port, str) and raw_port.strip().isdigit():
                port = int(raw_port.strip())
            else:
                raise ValueError(key)
            if not 1 <= port <= 65535:
                raise ValueError(key)
            return port

        try:
            imap_port = _port(
                "imap_port",
                (preset or {}).get("imap_port") or agent_config.MAIL_IMAP_DEFAULT_PORT,
            )
            smtp_port = _port(
                "smtp_port",
                (preset or {}).get("smtp_port") or agent_config.MAIL_SMTP_DEFAULT_PORT,
            )
        except (TypeError, ValueError):
            return JSONResponse(
                {"error": "IMAP/SMTP 端口必须是 1-65535 的整数"}, status_code=400
            )

        ssl_value = body.get("ssl")
        if not isinstance(ssl_value, bool):
            ssl_value = True

        config_path = agent_config.mail_accounts_file(daemon.config.data_dir)
        existing: list[dict[str, Any]] = []
        if config_path.is_file():
            try:
                raw_existing = config_path.read_text(encoding="utf-8-sig")
                parsed = json.loads(raw_existing) if raw_existing.strip() else []
            except ValueError:
                backup = agent_config.quarantine_corrupt_mail_accounts(config_path)
                backup_name = backup.name if backup is not None else ""
                logger.warning(
                    "邮箱配置文件 %s 已损坏，已备份为 %s，拒绝覆盖",
                    config_path.name,
                    backup_name or "（备份失败）",
                )
                return JSONResponse(
                    {
                        "error": (
                            f"邮箱配置文件 {config_path.name} 已损坏，"
                            f"已备份为 {backup_name or '备份失败'}，请检查后再保存"
                        )
                    },
                    status_code=409,
                )
            except OSError:
                logger.warning("读取 %s 失败，拒绝覆盖", config_path.name)
                return JSONResponse(
                    {"error": f"读取 {config_path.name} 失败，请检查权限后重试"},
                    status_code=500,
                )
            if isinstance(parsed, dict):
                existing = [parsed]
            elif isinstance(parsed, list):
                existing = [item for item in parsed if isinstance(item, dict)]
            else:
                backup = agent_config.quarantine_corrupt_mail_accounts(config_path)
                backup_name = backup.name if backup is not None else ""
                logger.warning(
                    "邮箱配置文件 %s 内容格式非法，已备份为 %s，拒绝覆盖",
                    config_path.name,
                    backup_name or "（备份失败）",
                )
                return JSONResponse(
                    {
                        "error": (
                            f"邮箱配置文件 {config_path.name} 内容格式非法，"
                            f"已备份为 {backup_name or '备份失败'}，请检查后再保存"
                        )
                    },
                    status_code=409,
                )

        ref = f"secret://mail/{name}"
        if not secret_store.set_secret(ref, auth_code):
            logger.warning("邮箱账号 %s 的授权码保存失败（凭据库不可用）", name)
            return JSONResponse(
                {"error": "无法保存授权码：系统凭据库不可用"},
                status_code=503,
            )

        entry: dict[str, Any] = {
            "name": name,
            "provider": provider,
            "imap_host": imap_host,
            "imap_port": imap_port,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "user": user,
            "pass": ref,
            "ssl": ssl_value,
        }
        replaced = False
        for index, item in enumerate(existing):
            if isinstance(item.get("name"), str) and item.get("name").strip() == name:
                existing[index] = entry
                replaced = True
                break
        if not replaced:
            existing.append(entry)

        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            logger.exception("写入 %s 失败", config_path.name)
            return JSONResponse({"error": "保存邮箱配置失败"}, status_code=500)

        logger.info("已保存邮箱账号配置：%s（服务商 %s）", name, provider)
        public = {
            "name": name,
            "provider": provider,
            "user": user,
            "imap_host": imap_host,
            "imap_port": imap_port,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "ssl": ssl_value,
            "secret_ref": ref,
        }
        return JSONResponse(
            {
                "ok": True,
                "data": public,
                "message": f"已保存邮箱账号 {name}",
            }
        )

    async def calendar_endpoint(request: Request) -> JSONResponse:
        """GET /api/calendar：日程列表（只读工具，不经过模型）。"""
        from tools import calendar_tools

        params: dict[str, Any] = {}
        from_value = request.query_params.get("from")
        to_value = request.query_params.get("to")
        if from_value:
            params["from"] = from_value
        if to_value:
            params["to"] = to_value
        try:
            payload = await asyncio.to_thread(calendar_tools.calendar_list, params)
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("日程读取失败：%s", exc)
            return JSONResponse(
                {"error": f"日程读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def watches_endpoint(request: Request) -> JSONResponse:
        """GET /api/watches：监控项列表（只读工具，不经过模型）。"""
        from tools import watch_tools

        try:
            payload = await asyncio.to_thread(watch_tools.watch_list, {})
        except Exception as exc:  # noqa: BLE001 - 工具异常转可读 500
            logger.warning("监控列表读取失败：%s", exc)
            return JSONResponse(
                {"error": f"监控列表读取失败：{exc}"}, status_code=500
            )
        return JSONResponse(payload)

    async def mobile_pair_endpoint(request: Request) -> JSONResponse:
        """GET /api/mobile/pair：生成手机端配对 URL（含手机端 token）。

        R16：MOBILE_ENABLED 默认关闭，未启用（且手机端实际未在运行）时返回
        503 + 启用提示；找不到 Tailscale 地址或启动失败时把原因带回前端。
        返回体保持 {"url": ...} 兼容旧客户端。
        """
        host = getattr(daemon, "mobile_host", None)
        port = getattr(daemon, "mobile_port", None)
        mobile_token = getattr(daemon, "mobile_token", None)
        if not host:
            startup_error = getattr(daemon, "mobile_error", None)
            if startup_error:
                return JSONResponse(
                    {"error": str(startup_error), "enabled": True},
                    status_code=503,
                )
            if not _mobile_enabled(False):
                return JSONResponse(
                    {
                        "error": mobile_ui.MOBILE_DISABLED_MESSAGE,
                        "enabled": False,
                    },
                    status_code=503,
                )
            try:
                host = mobile_ui.resolve_mobile_host(warn_on_wildcard=False)
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc), "enabled": True},
                    status_code=503,
                )
        if not mobile_token:
            mobile_token = mobile_ui.load_or_create_mobile_token(
                daemon.daemon_dir, main_token=daemon.token
            )
        if port is None:
            port = _mobile_port(None)
        url = mobile_ui.build_mobile_pair_url(
            host,
            int(port),
            mobile_token,
            fallback_address=_lan_ip(),
        )
        return JSONResponse({"url": url})

    return [
        Route("/api/today", today_endpoint, methods=["GET"]),
        Route("/api/inbox", inbox_endpoint, methods=["GET"]),
        Route("/api/mail/read", mail_read_endpoint, methods=["GET"]),
        Route("/api/mail/presets", mail_presets_endpoint, methods=["GET"]),
        Route("/api/mail/test", mail_test_endpoint, methods=["POST"]),
        Route(
            "/api/mail/accounts",
            mail_save_account_endpoint,
            methods=["POST"],
        ),
        Route("/api/calendar", calendar_endpoint, methods=["GET"]),
        Route("/api/watches", watches_endpoint, methods=["GET"]),
        Route("/api/mobile/pair", mobile_pair_endpoint, methods=["GET"]),
    ]
