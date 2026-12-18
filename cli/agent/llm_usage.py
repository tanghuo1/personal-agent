"""LLM 用量与请求指标记录（由 :mod:`agent.llm` 集中 re-export）。"""

from __future__ import annotations

import contextvars
import logging
import math
from typing import Any

logger = logging.getLogger("agent.llm")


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
