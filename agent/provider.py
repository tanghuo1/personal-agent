"""Magpie 网关配置、模型列表与会话模型解析（规格 CLI v2 4.3）。

本模块只服务配置与模型客户端：不依赖 graph / memory / tools，
不做模型推理，也不读写记忆文件。
"""
from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from . import config

logger = logging.getLogger(__name__)

# 动态导入：httpx 由运行环境提供，避免静态分析器因解释器环境差异误报。
_httpx = importlib.import_module("httpx")


class ProviderError(Exception):
    """Provider 层异常基类，上层可捕获并转成可读中文提示。"""


class GatewayUnavailableError(ProviderError):
    """网关未启动、连接失败或请求超时。"""


class GatewayResponseError(ProviderError):
    """网关响应异常：状态码、JSON 解析或字段结构不符。"""


class ProviderConfigError(ProviderError):
    """模型配置缺失或会话模型输入非法。"""


@dataclass(frozen=True)
class GatewaySettings:
    """网关连接配置与会话默认模型的不可变快照。"""

    base_url: str
    api_key: str
    default_model: str


# 当前会话模型；仅在进程内保存，不持久化。
_active_model: str | None = None


def get_gateway_settings() -> GatewaySettings:
    """读取当前环境变量，返回 Magpie 网关配置快照。

    参数：无。
    返回：GatewaySettings（base_url / api_key / default_model）。
    """
    settings = config.get_settings()
    return GatewaySettings(
        base_url=settings.magpie_base_url,
        api_key=settings.magpie_api_key,
        default_model=settings.default_model,
    )


def is_local_base_url(base_url: str) -> bool:
    """判断网关地址是否指向本机；本机地址必须绕过系统代理。

    参数：base_url 为网关地址字符串。
    返回：主机为 127.0.0.1 / localhost / ::1 时返回 True。
    """
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _normalize_models(payload: Any) -> list[str]:
    """把网关返回体归一化为模型 id 列表，兼容 id / name / model 字段。"""
    if isinstance(payload, dict):
        data = payload.get("data")
    elif isinstance(payload, list):
        data = payload
    else:
        data = None
    if not isinstance(data, list):
        raise GatewayResponseError("模型列表响应结构异常：缺少 data 数组")

    models: list[str] = []
    for item in data:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            name = ""
            for key in ("id", "name", "model"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    break
        else:
            name = ""
        if name and name not in models:
            models.append(name)
    return models


def list_models() -> list[str]:
    """请求 GET {base_url}/models 并返回归一化后的模型 id 列表。

    参数：无。
    返回：模型 id 字符串列表；本机地址自动绕过系统代理，协议以配置为准。
    异常：GatewayUnavailableError / GatewayResponseError。
    """
    gateway = get_gateway_settings()
    url = gateway.base_url.rstrip("/") + "/models"
    timeout = config.get_settings().request_timeout

    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if is_local_base_url(gateway.base_url):
        client_kwargs["trust_env"] = False

    try:
        with _httpx.Client(**client_kwargs) as client:
            response = client.get(url)
    except _httpx.HTTPError as exc:
        raise GatewayUnavailableError(
            f"模型网关暂不可用，无法连接 {url}：{exc}"
        ) from exc

    if response.status_code != 200:
        raise GatewayResponseError(
            f"模型网关返回异常状态码 {response.status_code}：{url}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise GatewayResponseError(f"模型网关返回内容不是合法 JSON：{url}") from exc

    models = _normalize_models(payload)
    logger.info("网关模型列表拉取成功 url=%s count=%d", url, len(models))
    return models


def get_active_model() -> str | None:
    """返回当前会话模型；未设置返回 None。"""
    return _active_model


def set_active_model(model: str) -> None:
    """设置当前会话模型（仅进程内生效）。

    参数：model 为模型名，去除首尾空白后保存。
    异常：model 非字符串或为空白时抛 ProviderConfigError。
    """
    global _active_model
    if not isinstance(model, str) or not model.strip():
        raise ProviderConfigError("模型名不能为空，请提供有效的模型 id")
    _active_model = model.strip()


def resolve_model() -> str:
    """按 会话模型 → DEFAULT_MODEL → AGENT_MODEL 顺序解析最终模型名。

    参数：无。
    返回：解析出的模型名字符串。
    异常：三者均为空时抛 ProviderConfigError（可读中文提示）。
    """
    active = get_active_model()
    if active:
        return active

    settings = config.get_settings()
    if settings.default_model:
        return settings.default_model
    if settings.model:
        return settings.model

    raise ProviderConfigError(
        "未配置模型：请设置 DEFAULT_MODEL 或 AGENT_MODEL，或使用 /model 指定会话模型。"
    )
