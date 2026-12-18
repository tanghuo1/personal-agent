"""OpenAI 兼容模型客户端封装（规格 3.1.2）。

本模块只负责“发消息、拿回复”，不读写记忆、不执行工具、不依赖 graph。
所有异常都被转换为可读回复对象，保证命令行主循环不崩溃。

为阶段 2 预留：``chat`` 已支持 ``tools`` / ``tool_choice`` 参数，
并返回原始 ``message`` 对象（含 ``content`` 与可选 ``tool_calls``）。

L2.4 流式后端（规格 3.6）：``chat`` 新增可选 ``stream`` 与 ``callbacks``：

- 默认 ``stream=False``，非流式路径与既有调用方完全兼容；
- ``stream=True`` 时逐块拼接 ``delta.content``、合并 ``delta.tool_calls`` 分片，
  组装成与既有返回同构的 message-like 对象；
- 回调只负责“被调用”：``on_chunk(text)`` / ``on_first_content(ts)`` /
  ``on_tool_state(name, state)``；本模块不持有任何 UI 引用；
- 网关不支持流式时整段兜底返回，TTFT 留空（不伪造）。

W2-B：thinking / reasoning 数据源。

- 流式：OpenAI 兼容流的 ``delta.reasoning_content``（或 ``delta.reasoning``）
  分片拼接成 ``reasoning_content``，并通过新回调 ``on_reasoning(text)`` 增量广播；
- 非流式：返回的 message 上补一个 ``reasoning_content`` 属性（有则带，无则空串）；
- usage：可选带 ``reasoning_tokens``（网关给了才有，没有就不出现这个键）。
"""

from __future__ import annotations

import atexit
import contextvars
import importlib
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, cast

from openai import (  # pyright: ignore[reportMissingImports]
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    OpenAI,
    OpenAIError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

from . import config, provider

logger = logging.getLogger(__name__)

# httpx 为 openai 的传递依赖，未直接声明在 requirements.txt，故动态导入；
# 本机网关构造客户端时使用 trust_env=False 绕过系统代理。
_httpx = importlib.import_module("httpx")


from .llm_types import (  # noqa: F401
    AUTH_ERROR_MESSAGE,
    GATEWAY_ERROR_MESSAGE,
    GENERIC_ERROR_MESSAGE,
    TIMEOUT_ERROR_MESSAGE,
    ChatMessage,
    StreamCallbacks,
    StreamFunctionCall,
    StreamMessage,
    StreamToolCall,
    normalize_callbacks,
)
from .llm_usage import (  # noqa: F401
    _LAST_USAGE,
    _extract_usage,
    _last_metrics,
    _record_metrics,
    _record_request_start,
    _record_usage,
    _resolve_usage_model,
    _session_usage,
    _usage_number,
    _usage_reasoning_tokens,
    get_last_metrics,
    get_last_usage,
    get_session_usage,
    reset_metrics,
    reset_usage,
)
from .llm_stream import (  # noqa: F401
    REASONING_FIELDS,
    _StreamState,
    _apply_chunk,
    _attach_reasoning,
    _consume_stream,
    _extract_reasoning,
    _field,
    _finalize_full_response,
    _looks_like_full_response,
    _mark_first_content,
    _merge_tool_call_fragment,
    _open_stream,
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



# ---------------------------------------------------------------------------
# P3-3：候选模型链与“生效模型”进程内缓存
# P6-2：按请求主模型索引的降级别名表（显式 model 路径）
# ---------------------------------------------------------------------------
_EFFECTIVE_MODEL: str | None = None
_EFFECTIVE_MODEL_LOCK = threading.Lock()

#: 主模型别名：requested_model -> (working_model, expires_at[monotonic])。
_MODEL_ALIASES: dict[str, tuple[str, float]] = {}
#: 已打过“走别名”日志的 primary -> working_model（同一映射只打一次）。
_ALIAS_LOGGED: dict[str, str] = {}
_ALIAS_LOCK = threading.RLock()
MODEL_ALIAS_TTL_SECONDS = 600.0
MODEL_ALIAS_MAX_ENTRIES = 32


def get_effective_model() -> str | None:
    """返回本进程最近一次成功调用的模型名；从未成功过返回 None。"""
    with _EFFECTIVE_MODEL_LOCK:
        return _EFFECTIVE_MODEL


def reset_effective_model() -> None:
    """清空生效模型缓存与别名表（测试或配置切换时使用）。"""
    global _EFFECTIVE_MODEL
    with _EFFECTIVE_MODEL_LOCK:
        _EFFECTIVE_MODEL = None
    with _ALIAS_LOCK:
        _MODEL_ALIASES.clear()
        _ALIAS_LOGGED.clear()


def _remember_effective_model(model: str) -> None:
    global _EFFECTIVE_MODEL
    with _EFFECTIVE_MODEL_LOCK:
        _EFFECTIVE_MODEL = str(model or "") or None


def _clear_effective_model() -> None:
    """只清“生效模型”缓存；别名按 primary 单独管理，避免多会话串台。"""
    global _EFFECTIVE_MODEL
    with _EFFECTIVE_MODEL_LOCK:
        _EFFECTIVE_MODEL = None


def _alias_ttl() -> float:
    """别名 TTL（秒）：``MODEL_ALIAS_TTL`` 可配，<=0 表示关闭别名。"""
    raw = (os.getenv("MODEL_ALIAS_TTL") or "").strip()
    if not raw:
        return MODEL_ALIAS_TTL_SECONDS
    try:
        return float(raw)
    except ValueError:
        return MODEL_ALIAS_TTL_SECONDS


def _remember_alias(primary: str, fallback: str) -> None:
    """记录/刷新 primary -> fallback 别名；TTL<=0 或相同模型时不写。"""
    primary = str(primary or "").strip()
    fallback = str(fallback or "").strip()
    if not primary or not fallback or primary == fallback:
        return
    ttl = _alias_ttl()
    if ttl <= 0:
        return
    expires_at = time.monotonic() + ttl
    with _ALIAS_LOCK:
        previous = _MODEL_ALIASES.get(primary)
        _MODEL_ALIASES[primary] = (fallback, expires_at)
        # 同一映射的 TTL 刷新不重复打日志；换到另一个 fallback 才重新打。
        if previous is None or previous[0] != fallback:
            _ALIAS_LOGGED.pop(primary, None)
        while len(_MODEL_ALIASES) > MODEL_ALIAS_MAX_ENTRIES:
            oldest = min(_MODEL_ALIASES, key=lambda key: _MODEL_ALIASES[key][1])
            _MODEL_ALIASES.pop(oldest, None)
            _ALIAS_LOGGED.pop(oldest, None)


def _lookup_alias(primary: str) -> str | None:
    """返回未过期别名对应的 fallback；过期/未命中返回 None。"""
    primary = str(primary or "").strip()
    if not primary:
        return None
    with _ALIAS_LOCK:
        entry = _MODEL_ALIASES.get(primary)
        if entry is None:
            return None
        working, expires_at = entry
        if _alias_ttl() <= 0 or time.monotonic() >= expires_at:
            _MODEL_ALIASES.pop(primary, None)
            _ALIAS_LOGGED.pop(primary, None)
            return None
        if _ALIAS_LOGGED.get(primary) != working:
            logger.warning(
                "model alias: %s -> %s（TTL 内跳过主模型）", primary, working
            )
            _ALIAS_LOGGED[primary] = working
        return working


def _forget_alias(primary: str) -> None:
    primary = str(primary or "").strip()
    if not primary:
        return
    with _ALIAS_LOCK:
        _MODEL_ALIASES.pop(primary, None)
        _ALIAS_LOGGED.pop(primary, None)


@dataclass
class _AttemptFailure:
    """单次模型调用的失败结果与可重试分类。"""

    content: str
    retryable: bool
    reason: str


def _candidate_models(
    model: str | None, settings: config.Settings
) -> tuple[list[str], str | None, str | None]:
    """构造候选模型链：显式模型/缓存模型/解析模型 + MODEL_FALLBACKS（去重）。

    P6-2：显式 model 命中未过期别名时，用 fallback 顶替主模型排到最前，
    并从链尾去掉原主模型——同一轮后续调用不再重撞挂掉的主模型。
    返回 ``(candidates, primary_error, requested_primary)``。
    """
    explicit = str(model or "").strip()
    primary_error: str | None = None
    if explicit:
        primary: str | None = explicit
    else:
        primary = get_effective_model()
        if not primary:
            primary, primary_error = _request_model(None)
    alias = _lookup_alias(primary) if explicit and primary else None
    head = alias or primary
    candidates: list[str] = []
    for item in ([head] if head else []) + list(
        settings.model_fallbacks or ()
    ):
        name = str(item or "").strip()
        if name and name not in candidates:
            candidates.append(name)
    if alias and primary in candidates:
        candidates.remove(primary)
    return candidates, primary_error, primary


def _fallback_detail(attempted: list[str], failure: _AttemptFailure | None) -> str:
    models = "、".join(attempted) or "（无）"
    if failure is None:
        return f"已尝试模型：{models}"
    return f"已尝试模型：{models}；最后错误：{failure.reason}"


def _chat_once(
    use_model: str,
    *,
    settings: config.Settings,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    tool_choice: Any | None,
    stream: bool,
    callbacks: Any | None,
    is_local: bool,
    caller_id: str,
    timeout: float | None = None,
) -> tuple[Any, _AttemptFailure | None]:
    """尝试一次模型调用：成功返回 ``(message, None)``，失败返回 ``(None, failure)``。"""
    effective_timeout = (
        float(timeout)
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0
        else settings.request_timeout
    )
    kwargs: dict[str, Any] = {
        "model": use_model,
        "messages": messages,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
        "timeout": effective_timeout,
    }
    if tools:
        kwargs["tools"] = tools
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice

    started = time.perf_counter()
    _record_request_start(started)
    callback_set = normalize_callbacks(callbacks)
    try:
        client = get_client()
        # 只记录模型名、消息条数与工具数量，不记录消息正文或 Key。
        logger.info(
            "模型请求开始 model=%s messages=%d tools=%d caller=%s stream=%s",
            use_model,
            len(messages),
            len(tools or []),
            caller_id or "(openai)",
            bool(stream),
        )
        if stream:
            chunks, full_response = _open_stream(client, kwargs)
            if full_response is not None:
                # 网关不支持流式：整段兜底，TTFT 留空。
                return (
                    _finalize_full_response(
                        full_response, use_model, started, callback_set
                    ),
                    None,
                )
            return _consume_stream(chunks, use_model, started, callback_set), None
        response = client.chat.completions.create(**kwargs)
        elapsed = time.perf_counter() - started
        if not response.choices:
            logger.warning("模型返回空 choices duration=%.3fs", elapsed)
            return None, _AttemptFailure(GENERIC_ERROR_MESSAGE, True, "empty choices")
        choice = response.choices[0]
        message = choice.message
        # F4：记录 usage（不改变返回值），供 CLI 底部状态栏展示。
        _record_usage(response, model=use_model)
        # 规格 9.1 / 9.2：非流式请求没有“首个内容块到达”的中间事件，
        # 因此 TTFT 留空（不伪造）；耗时与 TPS 照常记录。
        _record_metrics(
            duration_s=elapsed,
            usage=_extract_usage(response),
            first_content_at=None,
        )
        tool_calls = getattr(message, "tool_calls", None) or []
        # W2-B：非流式也统一带上 reasoning_content 字段（有则带，无则空串），
        # 这样上层不需要区分流式与非流式就能拿到推理文本。
        reasoning = _extract_reasoning(message)
        _attach_reasoning(message, reasoning)
        logger.info(
            "模型请求完成 model=%s duration=%.3fs finish_reason=%s "
            "has_tool_calls=%s tool_calls=%d has_reasoning=%s",
            use_model,
            elapsed,
            getattr(choice, "finish_reason", None),
            bool(tool_calls),
            len(tool_calls),
            bool(reasoning),
        )
        return message, None
    except (AuthenticationError, PermissionDeniedError) as exc:
        logger.warning(
            "模型鉴权失败 duration=%.3fs：%s", time.perf_counter() - started, exc
        )
        return None, _AttemptFailure(AUTH_ERROR_MESSAGE, False, f"auth: {exc}")
    except (APITimeoutError, APIConnectionError, _httpx.HTTPError) as exc:
        logger.warning(
            "模型请求超时或网络异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        # 本机网关不可达时给出针对性的可读提示。
        return None, _AttemptFailure(
            GATEWAY_ERROR_MESSAGE if is_local else TIMEOUT_ERROR_MESSAGE,
            True,
            f"timeout/network: {exc}",
        )
    except NotFoundError as exc:
        logger.warning(
            "模型不存在（404） duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE, True, f"model not found (404): {exc}"
        )
    except RateLimitError as exc:
        logger.warning(
            "模型限流（429） duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE, True, f"rate limited (429): {exc}"
        )
    except InternalServerError as exc:
        logger.warning(
            "模型服务 5xx duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE, True, f"server error (5xx): {exc}"
        )
    except (BadRequestError, UnprocessableEntityError) as exc:
        logger.error(
            "模型请求参数错误（不可重试） duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE, False, f"bad request: {exc}"
        )
    except OpenAIError as exc:
        status = getattr(exc, "status_code", None)
        retryable = bool(
            status == 404
            or status == 429
            or (isinstance(status, int) and status >= 500)
        )
        logger.error(
            "模型服务异常 duration=%.3fs status=%s：%s",
            time.perf_counter() - started,
            status,
            exc,
            exc_info=True,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE,
            retryable,
            f"{type(exc).__name__} status={status}: {exc}",
        )
    except Exception as exc:  # 兜底：任何意外异常都不得冒泡到主循环
        logger.error(
            "模型调用未知异常 duration=%.3fs：%s",
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        return None, _AttemptFailure(
            GENERIC_ERROR_MESSAGE, True, f"{type(exc).__name__}: {exc}"
        )


def chat(
    messages: list[dict[str, Any]],
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any | None = None,
    stream: bool = False,
    callbacks: Any | None = None,
    timeout: float | None = None,
) -> Any:
    """调用 ``chat.completions.create`` 并返回原始 ``message`` 对象。

    参数：
        messages: OpenAI 消息列表。
        model: 覆盖配置中的模型名；为 ``None`` 时优先复用本进程最近一次
            成功的模型，其次按 ``DEFAULT_MODEL`` / ``config.json`` /
            ``AGENT_MODEL`` 解析。
        tools: 阶段 2 的 function calling 工具 schema 列表。
        tool_choice: 透传给接口的工具选择策略。
        stream: 是否走流式（默认 False，非流式路径与既有行为完全一致）。
        callbacks: 流式回调集合；支持 :class:`StreamCallbacks`、字典
            ``{"on_chunk", "on_first_content", "on_tool_state", "on_reasoning"}``
            或带同名属性的对象。本函数只调用回调，不持有任何 UI 引用。
        timeout: 本次请求的超时秒数（可选）；为 ``None`` 时使用
            ``REQUEST_TIMEOUT`` 配置。M9 早报成文用它限制为 20 秒。

    返回：
        成功时为原始 ``message``（可读 ``content`` / ``tool_calls`` /
            ``reasoning_content``）；
        流式时为内容等价的 :class:`StreamMessage`（字段同构）；
        失败时为 :class:`ChatMessage` 兜底对象，``content`` 为可读提示
            （保持原有错误常量值），``attempted_models`` / ``error_detail``
            记录候选链尝试过的模型与最后错误。

    P3-3：主模型遇到超时/网络错误/5xx/429/404/空 choices/未知异常时，按
    ``MODEL_FALLBACKS`` 顺序换下一个候选；401/403 与 400/422 参数错误不换模型。
    """
    settings = config.get_settings()
    base_url, token, is_local, caller_id = _connection_settings()
    if not token:
        return ChatMessage(content=AUTH_ERROR_MESSAGE)

    explicit = bool(str(model or "").strip())
    candidates, primary_error, requested = _candidate_models(model, settings)
    requested = str(requested or "").strip()
    if not candidates:
        return ChatMessage(content=primary_error or GENERIC_ERROR_MESSAGE)

    attempted: list[str] = []
    last_failure: _AttemptFailure | None = None
    for index, candidate in enumerate(candidates):
        attempted.append(candidate)
        result, failure = _chat_once(
            candidate,
            settings=settings,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            stream=stream,
            callbacks=callbacks,
            is_local=is_local,
            caller_id=caller_id,
            timeout=timeout,
        )
        if failure is None:
            if explicit:
                # P6-2：主模型失败换到 fallback 成功后写别名；主模型自己成功
                # 则清掉它可能残留的旧别名。
                if requested:
                    if candidate != requested:
                        _remember_alias(requested, candidate)
                    else:
                        _forget_alias(requested)
            else:
                # 只有调用方没显式指定 model 时才记住生效模型，避免覆盖显式选择。
                _remember_effective_model(candidate)
            return result
        last_failure = failure
        if not failure.retryable:
            _clear_effective_model()
            if explicit and requested:
                _forget_alias(requested)
            return ChatMessage(
                content=failure.content,
                attempted_models=attempted,
                error_detail=_fallback_detail(attempted, failure),
            )
        if index + 1 < len(candidates):
            logger.warning(
                "fallback: %s -> %s reason=%s",
                candidate,
                candidates[index + 1],
                failure.reason,
            )

    _clear_effective_model()
    if explicit and requested:
        # fallback 也失败：清掉别名，下次回到正常候选链重新探测主模型。
        _forget_alias(requested)
    detail = _fallback_detail(attempted, last_failure)
    logger.warning("模型候选链全部失败：%s", detail)
    return ChatMessage(
        content=last_failure.content if last_failure else GENERIC_ERROR_MESSAGE,
        attempted_models=attempted,
        error_detail=detail,

    )
