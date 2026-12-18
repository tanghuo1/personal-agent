"""LLM 流式响应组装与推理文本提取（由 :mod:`agent.llm` 集中 re-export）。"""

from __future__ import annotations

import logging
import time
from typing import Any

from openai import (  # pyright: ignore[reportMissingImports]
    BadRequestError,
    UnprocessableEntityError,
)

from .llm_types import (
    GENERIC_ERROR_MESSAGE,
    ChatMessage,
    StreamCallbacks,
    StreamFunctionCall,
    StreamMessage,
    StreamToolCall,
)
from .llm_usage import _extract_usage, _record_metrics, _record_usage

logger = logging.getLogger("agent.llm")


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """从 dict 或对象按字段名取值（兼容 openai 模型对象与 dict）。"""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


# ---------------------------------------------------------------------------
# W2-B：推理（thinking / reasoning）内容提取
# ---------------------------------------------------------------------------
# 不同网关的字段名不统一：
#   - OpenAI 兼容主流写法：``delta.reasoning_content``（DeepSeek 等）；
#   - 部分网关/代理：``delta.reasoning``；
#   - 非流式 message 上同名字段同样处理。
# 取到第一个非空字符串即采用；都没有就是“没有推理内容”，不编造。
REASONING_FIELDS: tuple[str, ...] = ("reasoning_content", "reasoning")


def _extract_reasoning(obj: Any) -> str:
    """从 delta / message 中取推理文本；没有则返回空串。"""
    for name in REASONING_FIELDS:
        value = _field(obj, name, None)
        if isinstance(value, str) and value:
            return value
    return ""


def _attach_reasoning(message: Any, text: str) -> None:
    """给返回的 message 补上 ``reasoning_content`` 字段（有则带，无则空串）。

    参数：
        message 为返回给上层的 message 对象（可能是 openai 模型对象或 dict）；
        text 为已取到的推理文本（可能为空串）。
    返回：None。字段写不进去时静默忽略（不能因此让调用失败）。
    """
    if message is None:
        return
    try:
        current = _field(message, "reasoning_content", None)
    except Exception:  # noqa: BLE001 - 异常对象一律当作“没这个字段”
        current = None
    if isinstance(current, str):
        return  # 已经有值（哪怕是空串），不覆盖。
    try:
        if isinstance(message, dict):
            message["reasoning_content"] = text
        else:
            setattr(message, "reasoning_content", text)
    except Exception as exc:  # noqa: BLE001 - 只读对象写不进去也不能失败
        logger.debug("写入 reasoning_content 失败，已忽略：%s", exc)


def _merge_tool_call_fragment(
    store: dict[int, dict[str, str]], fragment: Any
) -> str | None:
    """合并一个 ``delta.tool_calls`` 分片，返回该工具名（已知时）。

    合并规则（规格 3.6 第 2 条）：
    - ``index`` 决定归属哪个工具调用；
    - ``id`` / ``type`` 取最后一次非空值；
    - ``function.name`` 累加（重复下发同一名字时不重复拼接）；
    - ``function.arguments`` 逐段累加。
    """
    index = _field(fragment, "index", None)
    if not isinstance(index, int) or isinstance(index, bool):
        index = 0
    entry = store.setdefault(
        index, {"id": "", "type": "function", "name": "", "arguments": ""}
    )

    call_id = _field(fragment, "id", None)
    if call_id:
        entry["id"] = str(call_id)
    call_type = _field(fragment, "type", None)
    if call_type:
        entry["type"] = str(call_type)

    function = _field(fragment, "function", None)
    if function is not None:
        raw_name = _field(function, "name", None)
        if raw_name:
            name = str(raw_name)
            if not entry["name"]:
                entry["name"] = name
            elif not entry["name"].endswith(name):
                # 名字被拆成多段下发时累加；重复下发整名时不重复拼接。
                entry["name"] += name
        raw_args = _field(function, "arguments", None)
        if raw_args:
            entry["arguments"] += str(raw_args)

    return entry["name"] or None


def _looks_like_full_response(response: Any) -> bool:
    """判断响应是否为整段（非流式）响应而不是 chunk 迭代器。"""
    return hasattr(response, "choices")


def _open_stream(
    client: Any, kwargs: dict[str, Any]
) -> tuple[Any | None, Any | None]:
    """尝试以流式方式发起请求。

    返回 ``(chunks, full_response)``：
    - ``(iterator, None)``：正常拿到流式 chunk 迭代器；
    - ``(None, response)``：网关/客户端不支持流式（返回了整段响应），
      调用方应整段兜底返回（TTFT 留空）。

    参数错误类异常（400/422/TypeError）视为“网关不支持该参数”，会降级重试；
    其它异常照常抛出，由上层统一转换为可读错误。
    """
    base = dict(kwargs)
    attempts: list[dict[str, Any]] = [
        {**base, "stream": True, "stream_options": {"include_usage": True}},
        {**base, "stream": True},
    ]
    last_error: Exception | None = None
    for request_kwargs in attempts:
        try:
            response = client.chat.completions.create(**request_kwargs)
        except (BadRequestError, UnprocessableEntityError, TypeError, ValueError) as exc:
            last_error = exc
            logger.warning("网关拒绝流式参数，降级重试：%s", exc)
            continue
        if _looks_like_full_response(response):
            logger.warning("网关未返回流式数据，已整段兜底")
            return None, response
        return response, None

    # 网关不支持流式：整段兜底（TTFT 留空）。
    logger.warning("网关不支持流式请求，已整段兜底：%s", last_error)
    return None, client.chat.completions.create(**base)


def _finalize_full_response(
    response: Any, model: str | None, started: float, callbacks: StreamCallbacks
) -> Any:
    """整段兜底：把非流式响应按“一次性到达”处理。

    - 不触发 ``on_first_content``（TTFT 留空，不伪造）；
    - 整段内容作为一次 ``on_chunk`` 广播，保证只监听 chunk 的上层也能拿到文本；
    - 若响应里带推理内容，作为一次 ``on_reasoning`` 广播（与流式行为一致）；
    - usage / 耗时照常记录。
    """
    elapsed = time.perf_counter() - started
    choices = getattr(response, "choices", None)
    if not choices:
        logger.warning("模型返回空 choices duration=%.3fs", elapsed)
        return ChatMessage(content=GENERIC_ERROR_MESSAGE)
    choice = choices[0]
    message = getattr(choice, "message", None)
    if message is None:
        logger.warning("模型响应缺少 message 字段 duration=%.3fs", elapsed)
        return ChatMessage(content=GENERIC_ERROR_MESSAGE)
    _record_usage(response, model=model)
    _record_metrics(
        duration_s=elapsed,
        usage=_extract_usage(response),
        first_content_at=None,
    )
    reasoning = _extract_reasoning(message)
    if reasoning:
        callbacks.fire_reasoning(reasoning)
    _attach_reasoning(message, reasoning)
    text = getattr(message, "content", None)
    if isinstance(text, str) and text:
        callbacks.fire_chunk(text)
    logger.info(
        "模型请求完成（整段兜底）model=%s duration=%.3fs finish_reason=%s",
        model,
        elapsed,
        getattr(choice, "finish_reason", None),
    )
    return message


class _StreamState:
    """流式累积状态（文本、推理分片、工具分片、finish_reason、usage、首内容时刻）。"""

    def __init__(self) -> None:
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_store: dict[int, dict[str, str]] = {}
        self.finish_reason: str | None = None
        self.usage: Any = None
        self.first_content_at: float | None = None
        self.reported_tools: set[str] = set()


def _apply_chunk(chunk: Any, state: _StreamState, callbacks: StreamCallbacks) -> None:
    """处理一个 chunk：取 usage、拼接文本与推理、合并工具分片、记 finish_reason。"""
    chunk_usage = _field(chunk, "usage", None)
    if chunk_usage is not None:
        state.usage = chunk_usage

    for choice in _field(chunk, "choices", None) or []:
        delta = _field(choice, "delta", None)
        if delta is None:
            continue

        # W2-B：推理增量（thinking / reasoning）。
        # 推理先于正文到达很常见，但它不是“内容”：不触发 on_first_content，
        # 以免 TTFT 被推理耗时污染；只拼接到 reasoning_content 并广播。
        reasoning = _extract_reasoning(delta)
        if reasoning:
            state.reasoning_parts.append(reasoning)
            callbacks.fire_reasoning(reasoning)

        text = _field(delta, "content", None)
        if isinstance(text, str) and text:
            state.content_parts.append(text)
            _mark_first_content(state, callbacks)
            callbacks.fire_chunk(text)

        for fragment in _field(delta, "tool_calls", None) or []:
            name = _merge_tool_call_fragment(state.tool_store, fragment)
            _mark_first_content(state, callbacks)
            if name and name not in state.reported_tools:
                state.reported_tools.add(name)
                callbacks.fire_tool_state(name, "requested")

        reason = _field(choice, "finish_reason", None)
        if reason:
            state.finish_reason = str(reason)


def _mark_first_content(state: _StreamState, callbacks: StreamCallbacks) -> None:
    """记录首个内容 / 首个 tool_call 到达时刻（只记一次）。"""
    if state.first_content_at is not None:
        return
    state.first_content_at = time.perf_counter()
    callbacks.fire_first_content(state.first_content_at)


def _consume_stream(
    chunks: Any, model: str | None, started: float, callbacks: StreamCallbacks
) -> StreamMessage:
    """消费流式 chunk，拼接文本与推理、合并工具调用分片并组装成 message-like 返回。

    - ``delta.content`` 逐块拼接并广播 ``on_chunk``；
    - ``delta.reasoning_content`` / ``delta.reasoning`` 逐块拼接并广播
      ``on_reasoning``；
    - ``delta.tool_calls`` 按 index 合并（id / type / name / arguments）；
    - ``finish_reason`` 取最后一个非空值；
    - ``usage`` 流式可能缺失，缺失就是 None（不补 0）；缺失时也不写用量快照。
    """
    state = _StreamState()
    for chunk in chunks:
        _apply_chunk(chunk, state, callbacks)

    elapsed = time.perf_counter() - started
    usage = _extract_usage({"usage": state.usage}) if state.usage is not None else None
    if usage is not None:
        _record_usage({"usage": state.usage}, model=model)
    _record_metrics(
        duration_s=elapsed,
        usage=usage,
        first_content_at=state.first_content_at,
    )

    tool_calls: list[StreamToolCall] | None = None
    if state.tool_store:
        tool_calls = [
            StreamToolCall(
                id=entry["id"],
                type=entry["type"] or "function",
                function=StreamFunctionCall(
                    name=entry["name"], arguments=entry["arguments"]
                ),
            )
            for _, entry in sorted(state.tool_store.items())
        ]

    content = "".join(state.content_parts)
    reasoning = "".join(state.reasoning_parts)
    logger.info(
        "模型流式请求完成 model=%s duration=%.3fs finish_reason=%s "
        "content_len=%d reasoning_len=%d tool_calls=%d has_usage=%s",
        model,
        elapsed,
        state.finish_reason,
        len(content),
        len(reasoning),
        len(tool_calls or []),
        usage is not None,
    )
    return StreamMessage(
        content=content or None,
        role="assistant",
        tool_calls=tool_calls,
        finish_reason=state.finish_reason,
        reasoning_content=reasoning,
        usage=usage,
    )
