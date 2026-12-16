"""通知外部推送渠道（H3）：Email / Bark / ntfy / 飞书 Webhook。

配置来自环境变量（统一经 :mod:`agent.config` 读取）：

- ``PUSH_CHANNELS``：逗号分隔的启用渠道（email / bark / ntfy / feishu），
  默认空 = 不推送；
- ``BARK_KEY``、``NTFY_TOPIC``、``FEISHU_WEBHOOK_URL``：各渠道凭据；
- ``QUIET_HOURS``：免打扰时段，形如 ``23:00-08:00``，默认空 = 不启用。

所有 pusher 的 :meth:`Pusher.send` 都返回 bool，失败只记日志不抛异常。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.parse
from datetime import datetime, time as dt_time
from typing import Any

import httpx  # pyright: ignore[reportMissingImports]

from agent import config as _config

logger = logging.getLogger(__name__)


class Pusher:
    """推送渠道基类。"""

    name = "base"

    def send(self, title: str, body: str) -> bool:
        """推送一条通知；成功返回 True，失败返回 False。"""
        raise NotImplementedError


def _http_post(url: str, data: bytes, headers: dict[str, str] | None = None) -> bool:
    """发送一次 HTTP POST；2xx 返回 True，任何异常返回 False。

    请求走 httpx，客户端参数复用 ``tools.web_tools._client_options``
    （``trust_env=False``，仅显式 ``OUTBOUND_PROXY`` 生效）。推送目标是用户
    配置的固定服务地址，不做 SSRF 校验。
    """
    try:
        from tools import outbound_policy, web_tools

        options = web_tools._client_options(
            url,
            _config.get_push_timeout(),
            follow_redirects=True,
            strict_transport=True,
        )
        if "proxy" not in options:
            options["transport"] = outbound_policy.make_transport()
        request_headers: dict[str, str | bytes] = {}
        for name, value in (headers or {}).items():
            text = str(value)
            try:
                text.encode("ascii")
            except UnicodeEncodeError:
                # httpx 对 str 头值按 ASCII 编码；中文标题按 UTF-8 原始字节发送。
                request_headers[name] = text.encode("utf-8")
            else:
                request_headers[name] = text
        with httpx.Client(**options) as client:
            response = client.post(
                url, content=data, headers=request_headers
            )
        return 200 <= response.status_code < 300
    except Exception as exc:  # noqa: BLE001 - 推送失败不能影响主流程
        logger.warning("外部推送请求失败：%s", exc)
        return False


class EmailPusher(Pusher):
    """邮件推送：复用 mail_tools 的 SMTP，把通知发给自己（第一个账号的 user）。"""

    name = "email"

    def __init__(self, account: dict[str, Any] | None = None) -> None:
        self._account = account

    def send(self, title: str, body: str) -> bool:
        try:
            account = self._account
            if account is None:
                accounts = _config.get_mail_accounts()
                if not accounts:
                    logger.warning("EmailPusher 未配置邮箱账号（MAIL_ACCOUNTS 为空）")
                    return False
                account = accounts[0]
            user = str(account.get("user") or "").strip()
            if not user:
                return False
            params: dict[str, Any] = {
                "to": user,
                "subject": str(title or ""),
                "body": str(body or ""),
            }
            account_name = str(account.get("name") or "").strip()
            if account_name:
                params["account"] = account_name
            from tools.mail_tools import mail_send

            result = mail_send(params)
            if not isinstance(result, dict):
                return False
            return bool(result.get("ok"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("EmailPusher 发送失败：%s", exc)
            return False


class BarkPusher(Pusher):
    """Bark 推送：POST https://api.day.app/<key>/<title>/<body>。"""

    name = "bark"

    def __init__(self, key: str | None = None) -> None:
        self._key = key

    def send(self, title: str, body: str) -> bool:
        key = (self._key if self._key is not None else _config.get_bark_key()).strip()
        if not key:
            logger.warning("BarkPusher 未配置 BARK_KEY")
            return False
        quoted_key = urllib.parse.quote(key, safe="")
        quoted_title = urllib.parse.quote(str(title or ""), safe="")
        quoted_body = urllib.parse.quote(str(body or ""), safe="")
        url = f"https://api.day.app/{quoted_key}/{quoted_title}/{quoted_body}"
        return _http_post(url, b"")


class NtfyPusher(Pusher):
    """ntfy 推送：POST https://ntfy.sh/<topic>，正文即 body，Title 放 header。"""

    name = "ntfy"

    def __init__(self, topic: str | None = None) -> None:
        self._topic = topic

    def send(self, title: str, body: str) -> bool:
        topic = (self._topic if self._topic is not None else _config.get_ntfy_topic()).strip()
        if not topic:
            logger.warning("NtfyPusher 未配置 NTFY_TOPIC")
            return False
        url = f"https://ntfy.sh/{urllib.parse.quote(topic, safe='')}"
        headers = {"Title": str(title or "")}
        return _http_post(url, str(body or "").encode("utf-8"), headers)


class FeishuWebhookPusher(Pusher):
    """飞书机器人 Webhook：POST JSON 文本消息。"""

    name = "feishu"

    def __init__(self, webhook_url: str | None = None) -> None:
        self._webhook_url = webhook_url

    def send(self, title: str, body: str) -> bool:
        url = (
            self._webhook_url
            if self._webhook_url is not None
            else _config.get_feishu_webhook_url()
        ).strip()
        if not url:
            logger.warning("FeishuWebhookPusher 未配置 FEISHU_WEBHOOK_URL")
            return False
        payload = {
            "msg_type": "text",
            "content": {"text": f"{title or ''}\n{body or ''}"},
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return _http_post(url, data, {"Content-Type": "application/json; charset=utf-8"})


def build_pushers(channels: tuple[str, ...] | list[str] | None = None) -> list[Pusher]:
    """按渠道名构建 pusher 实例列表（未知渠道忽略）。

    参数：channels 省略时读取 ``PUSH_CHANNELS``。
    """
    names = _config.get_push_channels() if channels is None else tuple(channels)
    factories: dict[str, type[Pusher]] = {
        "email": EmailPusher,
        "bark": BarkPusher,
        "ntfy": NtfyPusher,
        "feishu": FeishuWebhookPusher,
        "feishu_webhook": FeishuWebhookPusher,
        "feishu-webhook": FeishuWebhookPusher,
    }
    pushers: list[Pusher] = []
    seen: set[str] = set()
    for raw in names:
        name = str(raw).strip().lower()
        factory = factories.get(name)
        if factory is None or name in seen:
            continue
        seen.add(name)
        pushers.append(factory())
    return pushers


def _parse_clock(text: str) -> tuple[int, int] | None:
    """解析 ``HH:MM``，非法返回 None。"""
    parts = str(text or "").strip().split(":")
    if len(parts) != 2 or not all(part.strip().isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def in_quiet_hours(now: datetime | dt_time | float | int | None = None) -> bool:
    """判断给定时刻是否落在 ``QUIET_HOURS`` 免打扰时段内。

    参数：now 可为 datetime / time / 时间戳（秒）；省略时取当前本地时间。
          配置为空或格式非法时返回 False（不启用免打扰）。
    返回：在免打扰时段内返回 True。
    """
    raw = _config.get_quiet_hours().strip()
    if not raw:
        return False
    start_text, separator, end_text = raw.partition("-")
    if not separator:
        return False
    start = _parse_clock(start_text)
    end = _parse_clock(end_text)
    if start is None or end is None:
        return False

    if isinstance(now, datetime):
        current = now.hour * 60 + now.minute
    elif isinstance(now, dt_time):
        current = now.hour * 60 + now.minute
    else:
        timestamp = float(now) if now is not None else time.time()
        moment = datetime.fromtimestamp(timestamp)
        current = moment.hour * 60 + moment.minute

    start_min = start[0] * 60 + start[1]
    end_min = end[0] * 60 + end[1]
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= current < end_min
    # 跨午夜，例如 23:00-08:00。
    return current >= start_min or current < end_min


def dispatch_push(title: str, body: str, *, source: str = "") -> list[str]:
    """向已配置的外部渠道推送；返回推送成功的渠道名列表。

    免打扰时段内或 ``PUSH_CHANNELS`` 为空时直接返回空列表，不做任何请求。
    """
    if in_quiet_hours(None):
        logger.info("免打扰时段内，跳过外部推送（source=%s）", source)
        return []
    pushers = build_pushers()
    if not pushers:
        return []
    delivered: list[str] = []
    for pusher in pushers:
        try:
            if pusher.send(title, body):
                delivered.append(pusher.name)
        except Exception as exc:  # noqa: BLE001 - 单个渠道失败不影响其它渠道
            logger.warning("推送渠道 %s 执行失败：%s", pusher.name, exc)
    return delivered


__all__ = [
    "BarkPusher",
    "EmailPusher",
    "FeishuWebhookPusher",
    "NtfyPusher",
    "Pusher",
    "build_pushers",
    "dispatch_push",
    "in_quiet_hours",
]
