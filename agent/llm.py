"""OpenAI 兼容模型客户端封装（规格 3.1.2）。

本模块只负责“发消息、拿回复”，不读写记忆、不执行工具、不依赖 graph。
所有异常都被转换为可读回复对象，保证命令行主循环不崩溃。

为阶段 2 预留：``chat`` 已支持 ``tools`` / ``tool_choice`` 参数，
并返回原始 ``message`` 对象（含 ``content`` 与可选 ``tool_calls``）。
"""

from __future__ import annotations

import atexit
import importlib
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from openai import (  # pyright: ignore[reportMissingImports]
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    OpenAI,
    OpenAIError,
    PermissionDeniedError,
)

from . import config, provider

logger = logging.getLogger(__name__)

# httpx 为 openai 的传递依赖，未直接声明在 requirements.txt，故动态导入；
# 本机网关构造客户端时使用 trust_env=False 绕过系统代理。
_httpx = importlib.import_module("httpx")

AUTH_ERROR_MESSAGE = "API Key 或接口鉴权无效，请检查网关密钥与 OPENAI_API_KEY 配置。"
TIMEOUT_ERROR_MESSAGE = "模型请求超时或网络异常，请稍后重试。"
GATEWAY_ERROR_MESSAGE = "模型网关暂不可用，请确认 Magpie 网关已启动并检查 MAGPIE_BASE_URL。"
GENERIC_ERROR_MESSAGE = "模型服务暂时不可用，请稍后重试。"


@dataclass
class ChatMessage:
    """异常兜底消息，字段与 openai 返回的 message 对齐，便于上层统一处理。"""

    content: str
    role: str = "assistant"
    tool_calls: list[Any] | None = None


# ---------------------------------------------------------------------------
# F4：最近一次用量的进程内快照（不改变 chat() 返回结构）
# - ``_last_usage``：最近一次成功响应的 usage（input/output/total）。
# - ``_session_usage``：本进程累计，供 /clear 重置与状态栏会话 token 展示。
# 网关没给 usage 时不写快照、不编造数字。
# ---------------------------------------------------------------------------
_last_usage: dict[str, int | None] | None = None
_session_usage: dict[str, int] = {"input": 0, "output": 0, "total": 0}


def _usage_number(usage: Any, *names: str) -> int | None:
    """从 usage 对象/字典中取第一个可用的非负整数；缺失返回 None。"""
    for name in names:
        value = getattr(usage, name, None)
        if value is None and isinstance(usage, dict):
            value = usage.get(name)
        if isinstance(value, bool):
            continue
        if isinstance(value, float) and not math.isfinite(value):
            continue
        if isinstance(value, (int, float)):
            return int(value)
    return None


def _extract_usage(response: Any) -> dict[str, int | None] | None:
    """从模型响应中提取 usage；网关未返回任何 token 字段时返回 None。"""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")
    if usage is None:
        return None
    input_tokens = _usage_number(usage, "prompt_tokens", "input_tokens")
    output_tokens = _usage_number(usage, "completion_tokens", "output_tokens")
    total = _usage_number(usage, "total_tokens")
    # total 缺失且输入/输出都齐备时才补算，避免用半个数据拼出假总数。
    if total is None and input_tokens is not None and output_tokens is not None:
        total = input_tokens + output_tokens
    if input_tokens is None and output_tokens is None and total is None:
        return None
    return {"input": input_tokens, "output": output_tokens, "total": total}


def _record_usage(response: Any) -> None:
    """记录一次成功响应的 usage（覆盖“最近一次”，并累加到会话）。"""
    global _last_usage
    usage = _extract_usage(response)
    if usage is None:
        return
    _last_usage = usage
    for key in ("input", "output", "total"):
        value = usage.get(key)
        if value is not None:
            _session_usage[key] += value


def get_last_usage() -> dict[str, int | None] | None:
    """返回最近一次成功响应的 usage 副本；无数据返回 None。"""
    return dict(_last_usage) if _last_usage is not None else None


def get_session_usage() -> dict[str, int]:
    """返回本进程累计 usage 副本（input/output/total）。"""
    return dict(_session_usage)


def reset_usage() -> None:
    """清空最近一次与累计 usage（``/clear`` 调用）。"""
    global _last_usage
    _last_usage = None
    for key in _session_usage:
        _session_usage[key] = 0


# ---------------------------------------------------------------------------
# 指标（规格 UI-replica-v3 9.1 / 9.2）
# ---------------------------------------------------------------------------
# 记录最近一次模型请求的：
#   request_started_at —— 请求发出时刻（perf_counter 秒）；
#   first_content_at   —— 首个非空内容 / 首个 tool_call 到达时刻；
#   duration_s         —— 回复完整返回后的生成耗时；
#   output_tokens      —— 本次响应输出 token（网关没给就是 None）；
#   ttft_s             —— 首 token 延迟（非流式没有中间事件时为 None，不伪造）；
#   tps                —— 输出 token / 生成耗时（缺任一输入时为 None）。
# 缺失的字段一律留 None，由渲染层决定“省略而不是显示 0”。
# ---------------------------------------------------------------------------
_last_metrics: dict[str, float | int | None] = {
    "request_started_at": None,
    "first_content_at": None,
    "duration_s": None,
    "output_tokens": None,
    "ttft_s": None,
    "tps": None,
}


def get_last_metrics() -> dict[str, float | int | None]:
    """返回最近一次模型请求的指标副本；没有数据时各字段均为 ``None``。"""
    return dict(_last_metrics)


def reset_metrics() -> None:
    """清空指标快照（``/clear`` 或新一轮请求开始时调用）。"""
    for key in _last_metrics:
        _last_metrics[key] = None


def _record_request_start(started_at: float) -> None:
    """记录请求发出时刻（后续 TTFT 的基准）。"""
    _last_metrics["request_started_at"] = float(started_at)


def _record_metrics(
    *,
    duration_s: float | None,
    usage: dict[str, int | None] | None,
    first_content_at: float | None = None,
) -> None:
    """记录一次请求的耗时与吞吐指标。

    参数：
        duration_s 为生成耗时（回复完整返回后的耗时）；
        usage 为本次响应的 usage（可为 ``None``）；
        first_content_at 为首个非空内容 / 首个 tool_call 到达时刻；
        非流式调用没有中间事件时传 ``None``，此时 TTFT 留空而不是伪造。
    """
    output_tokens = usage.get("output") if isinstance(usage, dict) else None
    started_at = _last_metrics.get("request_started_at")
    ttft_s: float | None = None
    if first_content_at is not None and isinstance(started_at, (int, float)):
        ttft_s = max(0.0, float(first_content_at) - float(started_at))
    tps: float | None = None
    if (
        isinstance(output_tokens, int)
        and not isinstance(output_tokens, bool)
        and output_tokens > 0
        and isinstance(duration_s, (int, float))
        and not isinstance(duration_s, bool)
        and float(duration_s) > 0
    ):
        tps = float(output_tokens) / float(duration_s)
    _last_metrics.update(
        {
            "first_content_at": first_content_at,
            "duration_s": duration_s,
            "output_tokens": output_tokens,
            "ttft_s": ttft_s,
            "tps": tps,
        }
    )


def _connection_settings() -> tuple[str, str, bool, str]:
    """解析连接配置：优先 Magpie 网关，取不到再回退 OPENAI_*。

    参数：无。
    返回：(base_url, bearer 令牌, 是否为本机网关, 调用方标识) 四元组。
          调用方标识在回退 OPENAI_* 时为空串。
    """
    try:
        gateway = provider.get_gateway_settings()
        if gateway.is_ready:
            return (
                gateway.base_url,
                gateway.auth_token,
                provider.is_local_base_url(gateway.base_url),
                gateway.caller_id,
            )
    except Exception as exc:  # 网关配置读取失败不能中断对话
        logger.warning("读取 Magpie 网关配置失败，回退 OPENAI_*：%s", exc)
    settings = config.get_settings()
    return settings.base_url, settings.api_key, False, ""


_client_cache: tuple[tuple[str, str, bool, str], Any] | None = None


def close_client() -> None:
    """关闭并清除缓存的 OpenAI 客户端（含其 httpx 连接池）。

    P2-1 / P3-6：客户端只复用、不泄漏——进程退出、配置变更或显式调用时
    关闭底层 httpx 连接，避免连接持续堆积。重复调用是安全的。
    """
    global _client_cache
    if _client_cache is None:
        return
    client = _client_cache[1]
    _client_cache = None
    try:
        client.close()
    except Exception as exc:  # 关闭失败不应影响主流程
        logger.debug("关闭模型客户端失败，已忽略：%s", exc)


atexit.register(close_client)


def _build_client(
    base_url: str, token: str, is_local: bool, caller_id: str
) -> Any:
    """构造 OpenAI 客户端；本机网关绕过系统代理并声明调用方标识。

    参数：base_url 为网关地址；token 为 Bearer 令牌；is_local 表示本机地址；
          caller_id 为调用方标识（G1）。
    返回：可复用的 OpenAI 客户端实例。
    """
    kwargs: dict[str, Any] = {"api_key": token, "base_url": base_url}
    headers: dict[str, str] = {}
    if caller_id:
        # Magpie 未识别令牌时以 User-Agent 回退归类，两处保持同一标识。
        headers["User-Agent"] = caller_id
    if headers:
        kwargs["default_headers"] = headers
    if is_local:
        kwargs["http_client"] = _httpx.Client(trust_env=False)
    return OpenAI(**kwargs)


def get_client() -> Any:
    """按当前配置构造（并复用）OpenAI 客户端。

    网关地址优先；本机地址使用 trust_env=False 的 httpx 客户端绕过系统代理。
    连接配置变化时重建客户端，并关闭旧客户端避免连接泄漏。
    """
    base_url, token, is_local, caller_id = _connection_settings()
    if not token:
        raise ValueError("缺少 API Key：请配置 MAGPIE_API_KEY 或 OPENAI_API_KEY")

    global _client_cache
    cache_key = (base_url, token, is_local, caller_id)
    if _client_cache is None or _client_cache[0] != cache_key:
        close_client()
        _client_cache = (cache_key, _build_client(base_url, token, is_local, caller_id))
    return _client_cache[1]


def _request_model(model: str | None) -> tuple[str | None, str | None]:
    """确定本轮模型名，返回 (模型名, 错误信息)。

    参数：model 为调用方显式指定的模型名，可为 None。
    返回：成功时 (模型名, None)；解析失败时 (None, 可读错误)。
    """
    if model is not None and model.strip():
        return model.strip(), None
    try:
        return provider.resolve_model(), None
    except provider.ProviderError as exc:
        return None, str(exc)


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
    base_url, token, is_local, caller_id = _connection_settings()
    if not token:
        return ChatMessage(content=AUTH_ERROR_MESSAGE)

    # 未显式指定模型时按 provider 优先级解析（会话模型 → 默认模型）。
    use_model, model_error = _request_model(model)
    if model_error:
        return ChatMessage(content=model_error)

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
    _record_request_start(started)
    try:
        client = get_client()
        # 只记录模型名、消息条数与工具数量，不记录消息正文或 Key。
        logger.info(
            "模型请求开始 model=%s messages=%d tools=%d caller=%s",
            use_model,
            len(messages),
            len(tools or []),
            caller_id or "(openai)",
        )
        response = client.chat.completions.create(**kwargs)
        elapsed = time.perf_counter() - started
        if not response.choices:
            logger.warning("模型返回空 choices duration=%.3fs", elapsed)
            return ChatMessage(content=GENERIC_ERROR_MESSAGE)
        choice = response.choices[0]
        message = choice.message
        # F4：记录 usage（不改变返回值），供 CLI 底部状态栏展示。
        _record_usage(response)
        # 规格 9.1 / 9.2：非流式请求没有“首个内容块到达”的中间事件，
        # 因此 TTFT 留空（不伪造）；耗时与 TPS 照常记录。
        _record_metrics(
            duration_s=elapsed,
            usage=_extract_usage(response),
            first_content_at=None,
        )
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
    except (APITimeoutError, APIConnectionError, _httpx.HTTPError) as exc:
        logger.warning(
            "模型请求超时或网络异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        # 本机网关不可达时给出针对性的可读提示。
        return ChatMessage(
            content=GATEWAY_ERROR_MESSAGE if is_local else TIMEOUT_ERROR_MESSAGE
        )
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