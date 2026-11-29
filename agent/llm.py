"""OpenAI 兼容模型客户端封装（规格 3.1.2）。

本模块只负责“发消息、拿回复”，不读写记忆、不执行工具、不依赖 graph。
所有异常都被转换为可读回复对象，保证命令行主循环不崩溃。

为阶段 2 预留：``chat`` 已支持 ``tools`` / ``tool_choice`` 参数，
并返回原始 ``message`` 对象（含 ``content`` 与可选 ``tool_calls``）。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    OpenAI,
    OpenAIError,
    PermissionDeniedError,
)

from . import config

logger = logging.getLogger(__name__)

AUTH_ERROR_MESSAGE = "API Key 或接口鉴权无效，请检查 OPENAI_API_KEY 与 OPENAI_BASE_URL 配置。"
TIMEOUT_ERROR_MESSAGE = "模型请求超时或网络异常，请稍后重试。"
GENERIC_ERROR_MESSAGE = "模型服务暂时不可用，请稍后重试。"


@dataclass
class ChatMessage:
    """异常兜底消息，字段与 openai 返回的 message 对齐，便于上层统一处理。"""

    content: str
    role: str = "assistant"
    tool_calls: list[Any] | None = None


_client_cache: tuple[tuple[str, str], OpenAI] | None = None


def get_client() -> OpenAI:
    """按当前配置构造（并复用）OpenAI 客户端。

    密钥或 base_url 变化时自动重建。
    """
    settings = config.get_settings()
    if not settings.api_key:
        raise ValueError("缺少 OPENAI_API_KEY")

    global _client_cache
    cache_key = (settings.api_key, settings.base_url)
    if _client_cache is None or _client_cache[0] != cache_key:
        _client_cache = (
            cache_key,
            OpenAI(api_key=settings.api_key, base_url=settings.base_url),
        )
    return _client_cache[1]


def chat(
    messages: list[dict[str, Any]],
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any | None = None,
) -> Any:
    """调用 ``chat.completions.create`` 并返回原始 ``message`` 对象。

    参数：
        messages: OpenAI 消息列表。
        model: 覆盖配置中的模型名；为 ``None`` 时使用 ``AGENT_MODEL``。
        tools: 阶段 2 的 function calling 工具 schema 列表。
        tool_choice: 透传给接口的工具选择策略。

    返回：
        成功时为原始 ``message``（可读 ``content`` / ``tool_calls``）；
        失败时为 :class:`ChatMessage` 兜底对象，``content`` 为可读提示。
    """
    settings = config.get_settings()
    if not settings.api_key:
        return ChatMessage(content=AUTH_ERROR_MESSAGE)

    use_model = model or settings.model
    kwargs: dict[str, Any] = {
        "model": use_model,
        "messages": messages,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
        "timeout": settings.request_timeout,
    }
    if tools:
        kwargs["tools"] = tools
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice

    started = time.perf_counter()
    try:
        client = get_client()
        # 只记录模型名、消息条数与工具数量，不记录消息正文或 Key。
        logger.info(
            "模型请求开始 model=%s messages=%d tools=%d",
            use_model,
            len(messages),
            len(tools or []),
        )
        response = client.chat.completions.create(**kwargs)
        elapsed = time.perf_counter() - started
        if not response.choices:
            logger.warning("模型返回空 choices duration=%.3fs", elapsed)
            return ChatMessage(content=GENERIC_ERROR_MESSAGE)
        choice = response.choices[0]
        message = choice.message
        tool_calls = getattr(message, "tool_calls", None) or []
        logger.info(
            "模型请求完成 model=%s duration=%.3fs finish_reason=%s "
            "has_tool_calls=%s tool_calls=%d",
            use_model,
            elapsed,
            getattr(choice, "finish_reason", None),
            bool(tool_calls),
            len(tool_calls),
        )
        return message
    except (AuthenticationError, PermissionDeniedError) as exc:
        logger.warning("模型鉴权失败 duration=%.3fs：%s", time.perf_counter() - started, exc)
        return ChatMessage(content=AUTH_ERROR_MESSAGE)
    except (APITimeoutError, APIConnectionError) as exc:
        logger.warning(
            "模型请求超时或网络异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        return ChatMessage(content=TIMEOUT_ERROR_MESSAGE)
    except OpenAIError as exc:
        logger.error(
            "模型服务异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        return ChatMessage(content=GENERIC_ERROR_MESSAGE)
    except Exception as exc:  # 兜底：任何意外异常都不得冒泡到主循环
        logger.error(
            "模型调用未知异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        return ChatMessage(content=GENERIC_ERROR_MESSAGE)