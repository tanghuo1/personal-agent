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
    # P3-3：候选链全部失败时记录尝试过的模型与最后失败原因。``content``
    # 仍保持原有错误常量值（daemon 靠常量判 error_code），补充信息放在这里。
    attempted_models: list[str] = field(default_factory=list)
    error_detail: str = ""


# ---------------------------------------------------------------------------
# L2.4 流式回调契约（规格 3.6）
# ---------------------------------------------------------------------------
# 回调是“被调用方”：llm 只负责按约定调用，不持有任何 UI / 窗口 / 终端引用。
#
#   on_chunk(text)        收到一段增量文本（拼接后等于最终 message.content）
#   on_first_content(ts)  首个内容 / 首个 tool_call 到达的时刻（perf_counter 秒）
#   on_reasoning(text)    收到一段推理增量文本（thinking / reasoning），
#                         拼接后等于最终 message.reasoning_content
#   on_tool_state(name, state)
#                         工具状态变化；state 取值：
#                           "requested" —— 模型请求了该工具（llm 层发出）
#                           "start" / "ok" / "error" / "end" —— graph 层发出
#
# 任一回调抛异常都不得中断主流程：只记 WARNING。
# ---------------------------------------------------------------------------


@dataclass
class StreamCallbacks:
    """流式回调集合；四个回调都可为 None（表示不关心该事件）。

    ``on_reasoning`` 是 W2-B 新增的回调：只有模型返回推理内容时才会被调用，
    默认 None 表示不关心该事件，既有调用方零改动。
    """

    on_chunk: Callable[[str], None] | None = None
    on_first_content: Callable[[float], None] | None = None
    on_tool_state: Callable[[str, str], None] | None = None
    on_reasoning: Callable[[str], None] | None = None
    on_context: Callable[[dict[str, Any]], None] | None = None

    def fire_chunk(self, text: str) -> None:
        """广播一段增量文本；回调异常只记 WARNING。"""
        if self.on_chunk is None or not text:
            return
        try:
            self.on_chunk(text)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式文本回调异常：%s", exc)

    def fire_first_content(self, ts: float) -> None:
        """广播首个内容到达时刻；回调异常只记 WARNING。"""
        if self.on_first_content is None:
            return
        try:
            self.on_first_content(ts)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式首内容回调异常：%s", exc)

    def fire_tool_state(self, name: str, state: str) -> None:
        """广播工具状态；回调异常只记 WARNING。"""
        if self.on_tool_state is None:
            return
        try:
            self.on_tool_state(name, state)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式工具状态回调异常 name=%s state=%s：%s", name, state, exc)

    def fire_reasoning(self, text: str) -> None:
        """广播一段推理增量文本；回调异常只记 WARNING。"""
        if self.on_reasoning is None or not text:
            return
        try:
            self.on_reasoning(text)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式推理回调异常：%s", exc)

    def fire_context(self, snapshot: dict[str, Any]) -> None:
        """广播一次上下文分类快照；回调异常只记 WARNING。"""
        if self.on_context is None:
            return
        try:
            self.on_context(snapshot)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("上下文回调异常：%s", exc)


def normalize_callbacks(source: Any) -> StreamCallbacks:
    """把各种形态的回调源规范化为 :class:`StreamCallbacks`。

    支持：``None``（空回调）、:class:`StreamCallbacks` 本身、字典
    ``{"on_chunk": ..., ...}``，以及带同名属性的任意对象。
    非法类型一律按空回调处理，不抛异常。
    """
    if source is None:
        return StreamCallbacks()
    if isinstance(source, StreamCallbacks):
        return source

    def _pick(name: str) -> Callable[..., Any] | None:
        if isinstance(source, dict):
            value = source.get(name)
        else:
            value = getattr(source, name, None)
        return value if callable(value) else None

    return StreamCallbacks(
        on_chunk=cast("Callable[[str], None] | None", _pick("on_chunk")),
        on_first_content=cast("Callable[[float], None] | None", _pick("on_first_content")),
        on_tool_state=cast("Callable[[str, str], None] | None", _pick("on_tool_state")),
        on_reasoning=cast("Callable[[str], None] | None", _pick("on_reasoning")),
        on_context=cast("Callable[[dict[str, Any]], None] | None", _pick("on_context")),
    )


@dataclass
class StreamFunctionCall:
    """流式组装出的工具调用（function 部分）。"""

    name: str = ""
    arguments: str = ""


@dataclass
class StreamToolCall:
    """流式组装出的工具调用，字段与 openai 的 tool_call 对齐。"""

    id: str = ""
    type: str = "function"
    function: StreamFunctionCall = field(default_factory=StreamFunctionCall)


@dataclass
class StreamMessage:
    """流式组装出的助手消息，字段与 openai 的 message 对齐。

    ``content`` 为所有 ``delta.content`` 拼接结果；``tool_calls`` 为合并后的
    工具调用列表（没有工具调用时为 ``None``）；``finish_reason`` 可能为 None
    （流式未给出时不做任何编造）。

    W2-B：``reasoning_content`` 为所有推理分片（``delta.reasoning_content``
    或 ``delta.reasoning``）的拼接结果，没有推理内容时是空串；
    ``usage`` 为本次响应的用量快照（含可选 ``reasoning_tokens``），没有时为 None。
    """

    content: str | None = None
    role: str = "assistant"
    tool_calls: list[StreamToolCall] | None = None
    finish_reason: str | None = None
    reasoning_content: str = ""
    usage: dict[str, int | None] | None = None


# ---------------------------------------------------------------------------
# F4：最近一次用量的进程内快照（不改变 chat() 返回结构）
# - ``_last_usage``：最近一次成功响应的 usage（input/output/total）。
# - ``_session_usage``：本进程累计，供 /clear 重置与状态栏会话 token 展示。
# 网关没给 usage 时不写快照、不编造数字。
# ---------------------------------------------------------------------------
# 最近一次 usage 按线程/上下文隔离：daemon 会让两个会话并发跑 turn，
# 进程级变量会把 A 的用量挂到 B 上。accumulated 仍保持进程级给 /clear 统计。
_LAST_USAGE: contextvars.ContextVar[dict[str, int | None] | None] = contextvars.ContextVar(
    "pa_last_usage", default=None
)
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


def _usage_reasoning_tokens(usage: Any) -> int | None:
    """从 usage 中取推理 token 数；网关没给返回 None（不补 0）。

    兼容两种位置：
    - ``usage.reasoning_tokens``（部分兼容网关直接给）；
    - ``usage.completion_tokens_details.reasoning_tokens``（OpenAI 标准位置）。
    """
    direct = _usage_number(usage, "reasoning_tokens")
    if direct is not None:
        return direct
    for holder_name in ("completion_tokens_details", "output_tokens_details"):
        holder = getattr(usage, holder_name, None)
        if holder is None and isinstance(usage, dict):
            holder = usage.get(holder_name)
        if holder is None:
            continue
        value = _usage_number(holder, "reasoning_tokens")
        if value is not None:
            return value
    return None


def _extract_usage(response: Any) -> dict[str, int | None] | None:
    """从模型响应中提取 usage；网关未返回任何 token 字段时返回 None。

    ``reasoning_tokens`` 是可选键：网关给了才出现，没给就不出现（不编造）。
    """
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
        # 没有普通 token 时，只要给了推理 token 也算“有 usage”。
        reasoning_tokens = _usage_reasoning_tokens(usage)
        if reasoning_tokens is None:
            return None
        return {"input": None, "output": None, "total": None, "reasoning_tokens": reasoning_tokens}
    result: dict[str, int | None] = {
        "input": input_tokens,
        "output": output_tokens,
        "total": total,
    }
    reasoning_tokens = _usage_reasoning_tokens(usage)
    if reasoning_tokens is not None:
        result["reasoning_tokens"] = reasoning_tokens
    return result


def _resolve_usage_model(response: Any, model: str | None) -> str | None:
    if isinstance(model, str) and model.strip():
        return model.strip()
    raw = None
    if isinstance(response, dict):
        raw = response.get("model")
    else:
        raw = getattr(response, "model", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _record_usage(response: Any, model: str | None = None) -> None:
    """记录一次成功响应的 usage（覆盖“最近一次”，并累加到会话）。"""
    usage = _extract_usage(response)
    if usage is None:
        return
    _LAST_USAGE.set(usage)
    for key in ("input", "output", "total"):
        value = usage.get(key)
        if value is not None:
            _session_usage[key] += value
    # L7：把本次 token 累加到本地日/月用量台账（配置了上限时生效）。
    try:
        tokens = usage.get("total")
        if tokens is None:
            tokens = (usage.get("input") or 0) + (usage.get("output") or 0)
        if tokens:
            from . import usage_limits

            usage_limits.record_usage(
                int(tokens), model=_resolve_usage_model(response, model)
            )
    except Exception as exc:  # noqa: BLE001 - 用量统计失败不影响对话
        logger.debug("记录本地用量上限台账失败（已忽略）：%s", exc)


def get_last_usage() -> dict[str, int | None] | None:
    """返回当前上下文最近一次成功响应的 usage 副本；无数据返回 None。"""
    usage = _LAST_USAGE.get()
    return dict(usage) if usage is not None else None


def get_session_usage() -> dict[str, int]:
    """返回本进程累计 usage 副本（input/output/total）。"""
    return dict(_session_usage)


def reset_usage() -> None:
    """清空最近一次与累计 usage（``/clear`` 调用）。"""
    _LAST_USAGE.set(None)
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