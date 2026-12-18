"""Magpie 用量数据层（由 :mod:`agent.provider` 集中 re-export）。"""

from __future__ import annotations

import logging
import math
from typing import Any

from . import config
from .provider import (
    GatewayResponseError,
    GatewayUnavailableError,
    ProviderConfigError,
    _httpx,
    gateway_headers,
    get_gateway_settings,
    is_local_base_url,
)

logger = logging.getLogger("agent.provider")


DEFAULT_USAGE_PERIOD = "30d"
USAGE_SUMMARY_PATH = "/magpie/usage"
USAGE_REQUESTS_PATH = "/magpie/usage/requests"
# 网关侧单次最多返回 500 行；这里限到 200，避免 CLI 一次拉爆终端。
USAGE_REQUESTS_MAX_LIMIT = 200


def _usage_period(period: Any) -> str:
    """归一化统计区间：空白或非字符串回落到 ``30d``。"""
    text = period.strip() if isinstance(period, str) else ""
    return text or DEFAULT_USAGE_PERIOD


def _usage_int_param(
    name: str,
    value: Any,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    """校验分页类整数参数，非法值转可读中文异常。

    参数：name 为参数名（用于报错）；value 为调用方传入值；
          minimum / maximum 为闭区间上下限，maximum 为 None 表示不设上限。
    返回：校验通过的 int。
    异常：ProviderConfigError（值不是整数或越界）。
    """
    if isinstance(value, bool):
        raise ProviderConfigError(f"{name} 必须是整数：{value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ProviderConfigError(f"{name} 必须是整数：{value!r}") from exc
    if number < minimum:
        raise ProviderConfigError(f"{name} 不能小于 {minimum}：{number}")
    if maximum is not None and number > maximum:
        raise ProviderConfigError(f"{name} 不能大于 {maximum}：{number}")
    return number


def _usage_request(path: str, params: dict[str, Any]) -> Any:
    """带鉴权头发起一次用量 GET，返回解析后的 JSON。

    参数：path 为 ``/magpie/...`` 路径；params 为查询参数。
    返回：响应 JSON（类型由网关决定，调用方自行校验结构）。
    异常：ProviderConfigError（缺网关地址）、GatewayUnavailableError（连不上 / 超时）、
          GatewayResponseError（非 200 或内容不是合法 JSON）。
    """
    gateway = get_gateway_settings()
    base = (gateway.base_url or "").strip().rstrip("/")
    if not base:
        raise ProviderConfigError("未配置 Magpie 网关地址：请设置 MAGPIE_BASE_URL")
    url = base + path
    timeout = config.get_settings().request_timeout

    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if is_local_base_url(base):
        client_kwargs["trust_env"] = False
    # G1 一致：Authorization: Bearer magpie-<caller_id>，用量按该标识归类。
    headers = gateway_headers(gateway.caller_id, gateway.api_key)

    try:
        with _httpx.Client(**client_kwargs) as client:
            response = client.get(url, params=params, headers=headers)
    except _httpx.HTTPError as exc:
        raise GatewayUnavailableError(
            f"用量网关暂不可用，无法连接 {url}：{exc}"
        ) from exc

    if response.status_code != 200:
        raise GatewayResponseError(
            f"用量接口返回异常状态码 {response.status_code}：{url}"
        )

    try:
        return response.json()
    except ValueError as exc:
        raise GatewayResponseError(
            f"用量接口返回内容不是合法 JSON：{url}"
        ) from exc


def _usage_field(entry: Any, *keys: str) -> Any:
    """按候选字段名依次取值，取第一个存在且非 None 的值。

    参数：entry 为 dict（非 dict 直接返回 None）；keys 为字段名候选。
    返回：取到的原始值；全部缺失返回 None（不编造默认值）。
    """
    if not isinstance(entry, dict):
        return None
    for key in keys:
        value = entry.get(key)
        if value is not None:
            return value
    return None


def _usage_number(entry: Any, *keys: str) -> int | float | None:
    """取数值字段；缺失或无法解析返回 None（不把缺字段当 0）。

    ``nan`` / ``inf`` 这类非有限值也归为 None：它们无法用于展示，也不应被当成真实数据。
    """
    value = _usage_field(entry, *keys)
    if isinstance(value, bool):
        return None
    number: int | float | None = None
    if isinstance(value, (int, float)):
        number = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            number = int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                return None
    if number is None:
        return None
    if isinstance(number, float) and not math.isfinite(number):
        return None
    return number


def _usage_int(entry: Any, *keys: str) -> int | None:
    """取整数字段；缺失、NaN 或无法转换返回 None。"""
    value = _usage_number(entry, *keys)
    return int(value) if isinstance(value, (int, float)) else None


def _usage_text(entry: Any, *keys: str) -> str | None:
    """取文本字段；缺失、空白或非字符串返回 None。"""
    value = _usage_field(entry, *keys)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _usage_cost(entry: Any) -> float | None:
    """取费用字段并统一为 float；缺失或非有限值返回 None（费用字段缺失时不显示成本）。"""
    value = _usage_number(entry, "cost", "total_cost", "cost_usd")
    return float(value) if isinstance(value, (int, float)) else None


def _usage_scope(payload: dict[str, Any], caller_id: str) -> tuple[dict[str, Any], str]:
    """从汇总响应中挑出归属于 caller_id 的数值来源。

    网关的 ``/magpie/usage`` 忽略 ``agent=`` 参数，但会返回 ``agents[]`` 分项；
    因此优先从分项里取本 Agent 的数值，取不到就返回空 dict（不拿全网关数字顶替）。
    只有网关根本没给 ``agents[]``（旧版本结构）时才退回顶层字段，并把 scope
    标为 ``gateway``，让调用方知道这不是按 Agent 过滤后的数字。

    参数：payload 为汇总响应；caller_id 为调用方标识。
    返回：(数值来源 dict, scope)，scope 为 ``agent`` 或 ``gateway``。
    """
    agents = payload.get("agents")
    if isinstance(agents, list):
        for item in agents:
            if isinstance(item, dict) and _usage_text(item, "id") == caller_id:
                return item, "agent"
        return {}, "agent"
    return payload, "gateway"


def get_usage_summary(period: str = DEFAULT_USAGE_PERIOD) -> dict[str, Any]:
    """读取本 Agent 的用量汇总：``GET {base_url}/magpie/usage``。

    参数：period 为统计区间（如 ``30d``、``7d``）；空白或非字符串用 ``30d``。
    返回：dict，固定含 period / since / agent / scope / calls / input / output /
          cache_read / cache_write / cost / errors；网关没给的字段为 None。
          scope 为 ``agent`` 表示数值确实取自本 Agent 分项，``gateway`` 表示
          网关未提供分项、数值是全网关汇总（调用方应据此提示未过滤）。
    异常：ProviderConfigError / GatewayUnavailableError / GatewayResponseError。
    """
    gateway = get_gateway_settings()
    caller = (gateway.caller_id or "").strip()
    if not caller:
        raise ProviderConfigError("缺少调用方标识：请设置 MAGPIE_CALLER_ID")
    clean_period = _usage_period(period)

    # agent= 一并带上：当前网关忽略它，但按规格 5.2 只应读取本 Agent 的记录，
    # 网关日后支持过滤时无需改代码。
    payload = _usage_request(
        USAGE_SUMMARY_PATH, {"period": clean_period, "agent": caller}
    )
    if not isinstance(payload, dict):
        raise GatewayResponseError("用量汇总响应结构异常：应为 JSON 对象")

    entry, scope = _usage_scope(payload, caller)
    summary = {
        "period": _usage_text(payload, "period") or clean_period,
        "since": _usage_text(payload, "since"),
        "agent": caller,
        "scope": scope,
        "calls": _usage_number(entry, "calls", "requests", "count"),
        "input": _usage_number(entry, "input", "input_tokens", "prompt_tokens"),
        "output": _usage_number(entry, "output", "output_tokens", "completion_tokens"),
        "cache_read": _usage_number(
            entry, "cache_read", "cached_tokens", "cache_read_tokens"
        ),
        "cache_write": _usage_number(entry, "cache_write", "cache_write_tokens"),
        "cost": _usage_cost(entry),
        "errors": _usage_number(entry, "errors"),
    }
    logger.info(
        "用量汇总读取成功 agent=%s period=%s scope=%s calls=%s url=%s",
        caller,
        summary["period"],
        scope,
        summary["calls"],
        gateway.base_url.rstrip("/") + USAGE_SUMMARY_PATH,
    )
    return summary


def _normalize_usage_record(item: Any) -> dict[str, Any] | None:
    """归一化单条请求记录；非 dict 返回 None（丢弃无法解读的条目）。"""
    if not isinstance(item, dict):
        return None
    status = _usage_int(item, "status", "status_code")
    return {
        "time": _usage_text(item, "t", "time", "timestamp"),
        "model": _usage_text(item, "model", "served", "req", "route"),
        "provider": _usage_text(item, "provider", "providerName"),
        "status": status,
        "input": _usage_number(item, "in", "input", "prompt_tokens"),
        "output": _usage_number(item, "out", "output", "completion_tokens"),
        "cache_read": _usage_number(item, "cache_read", "cached_tokens"),
        "cache_write": _usage_number(item, "cache_write", "cache_write_tokens"),
        "cost": _usage_cost(item),
        "duration_ms": _usage_number(item, "ms", "duration_ms", "latency_ms"),
        "session": _usage_text(item, "session", "native_session", "session_id"),
        "agent": _usage_text(item, "agent", "agentName"),
        "endpoint": _usage_text(item, "ep", "endpoint"),
        "request_id": _usage_text(item, "rid", "request_id"),
    }


def get_usage_requests(
    limit: int = 20,
    offset: int = 0,
    period: str = DEFAULT_USAGE_PERIOD,
    agent: str | None = None,
) -> dict[str, Any]:
    """读取逐条请求记录：``GET {base_url}/magpie/usage/requests``。

    参数：limit 为返回条数（1–200）；offset 为起始偏移（≥0）；period 为统计区间；
          agent 为过滤用的调用方标识，None 或空白时回落到 ``MAGPIE_CALLER_ID``，
          保证默认只读到本 Agent 的记录（规格 5.2：不展示其他应用的私有请求）。
    返回：dict，含 period / agent / limit / offset / total / count / records；
          records 每条含 time / model / provider / status / input / output /
          cache_read / cache_write / cost / duration_ms / session / agent /
          endpoint / request_id，网关没给的字段为 None。
    异常：ProviderConfigError（参数非法或缺少标识）、GatewayUnavailableError、
          GatewayResponseError。
    """
    gateway = get_gateway_settings()
    clean_period = _usage_period(period)
    clean_limit = _usage_int_param(
        "limit", limit, minimum=1, maximum=USAGE_REQUESTS_MAX_LIMIT
    )
    clean_offset = _usage_int_param("offset", offset, minimum=0)
    caller = (agent or "").strip() or (gateway.caller_id or "").strip()
    if not caller:
        raise ProviderConfigError("缺少调用方标识：请设置 MAGPIE_CALLER_ID")

    payload = _usage_request(
        USAGE_REQUESTS_PATH,
        {
            "period": clean_period,
            "limit": clean_limit,
            "offset": clean_offset,
            "agent": caller,
        },
    )
    if not isinstance(payload, dict):
        raise GatewayResponseError("用量请求记录响应结构异常：应为 JSON 对象")

    rows = payload.get("rows")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise GatewayResponseError("用量请求记录响应结构异常：rows 应为数组")

    records = [
        record
        for record in (_normalize_usage_record(item) for item in rows)
        if record is not None
    ]
    total = _usage_int(payload, "total")
    reported_offset = _usage_int(payload, "offset")
    result = {
        "period": _usage_text(payload, "period") or clean_period,
        "agent": caller,
        "limit": clean_limit,
        "offset": clean_offset if reported_offset is None else reported_offset,
        "total": total,
        "count": len(records),
        "records": records,
    }
    logger.info(
        "用量请求记录读取成功 agent=%s period=%s count=%d total=%s url=%s",
        caller,
        result["period"],
        result["count"],
        result["total"],
        gateway.base_url.rstrip("/") + USAGE_REQUESTS_PATH,
    )
    return result

