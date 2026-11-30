"""Magpie 网关配置、模型列表、会话模型解析与用量数据层。

覆盖规格 CLI v2 4.3（配置与模型客户端）与 CLI v3 5.2（``/usage`` 数据契约）。
本模块只服务配置与网关客户端：不依赖 graph / memory / tools，
不做模型推理，也不读写记忆文件；用量函数只取数并归一化，不缓存、不做 UI。
"""
from __future__ import annotations

import importlib
import logging
import math
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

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
    # G1：调用方标识，随每个网关请求声明，Magpie 用量页据此归类本 Agent。
    caller_id: str = config.DEFAULT_MAGPIE_CALLER_ID

    @property
    def auth_token(self) -> str:
        """发往网关的 Authorization Bearer 令牌（见 gateway_auth_token）。"""
        return gateway_auth_token(self.api_key, self.caller_id)

    @property
    def is_ready(self) -> bool:
        """base_url 与可用令牌齐备即可发起请求（P2-4：不要求模型名）。"""
        return bool(self.base_url and self.auth_token)


# Magpie 实测（2026-11，本机 3425 网关）：调用方标识只从
# ``Authorization: Bearer magpie-<caller_id>`` 识别，用量记录里的 agent /
# agentName 字段就是 <caller_id>；未命中该形态时才回退解析 User-Agent。
GATEWAY_CALLER_PREFIX = "magpie-"

# 本机主机名集合（规格 4.5）：大小写不敏感，裸主机与完整 URL 都接受。
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


# 当前会话模型；仅在进程内保存，不持久化。
_active_model: str | None = None


def get_gateway_settings() -> GatewaySettings:
    """读取当前环境变量，返回 Magpie 网关配置快照。

    参数：无。
    返回：GatewaySettings（base_url / api_key / default_model / caller_id）。
    """
    settings = config.get_settings()
    return GatewaySettings(
        base_url=settings.magpie_base_url,
        api_key=settings.magpie_api_key,
        default_model=settings.default_model,
        caller_id=getattr(
            settings, "magpie_caller_id", config.DEFAULT_MAGPIE_CALLER_ID
        ),
    )


def gateway_auth_token(api_key: str, caller_id: str) -> str:
    """计算发往网关的 Bearer 令牌（G1 调用方标识）。

    鉴权头优先级（本机 Magpie 网关实测结论）：

    1. ``caller_id`` 非空：令牌为 ``magpie-<caller_id>``，
       即 ``Authorization: Bearer magpie-<caller_id>``。
       Magpie 网关只按这个形态识别调用方，用量页里的 agent / agentName
       就是 ``<caller_id>``（默认值得到 ``magpie-personal-agent``）。
    2. ``caller_id`` 为空：令牌回退为配置的 ``MAGPIE_API_KEY``，
       即 ``Authorization: Bearer <MAGPIE_API_KEY>``（本机占位 Key 免校验）。

    参数：api_key 为配置的网关占位密钥（MAGPIE_API_KEY）；caller_id 为调用方标识。
    返回：按上述优先级计算出的 Bearer 令牌（不含 ``Bearer `` 前缀）。
    """
    caller = (caller_id or "").strip()
    if caller:
        return f"{GATEWAY_CALLER_PREFIX}{caller}"
    return (api_key or "").strip()


def gateway_headers(caller_id: str, api_key: str) -> dict[str, str]:
    """构造发往网关的请求头（G1：鉴权 + 调用方标识）。

    鉴权头优先级与 :func:`gateway_auth_token` 一致：

    - ``caller_id`` 非空 → ``Authorization: Bearer magpie-<caller_id>``；
    - ``caller_id`` 为空 → ``Authorization: Bearer <MAGPIE_API_KEY>``。

    ``caller_id`` 非空时同时把 ``User-Agent`` 设为该标识，作为网关未识别
    Bearer 令牌时的回退归类依据（两处保持同一标识）。

    参数：caller_id 为调用方标识；api_key 为配置的网关占位密钥。
    返回：请求头字典；令牌为空时不带 Authorization 头。
    """
    token = gateway_auth_token(api_key, caller_id)
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    caller = (caller_id or "").strip()
    if caller:
        headers["User-Agent"] = caller
    return headers


def is_local_base_url(base_url: str) -> bool:
    """判断网关地址是否指向本机；本机地址必须绕过系统代理（规格 4.5）。

    同时接受两种写法：

    - 完整 URL：``http://127.0.0.1:3425/v1``、``http://localhost:3425/v1``、
      ``http://[::1]:3425/v1``；
    - 裸主机：``127.0.0.1``、``localhost``、``::1``、``[::1]``、
      ``127.0.0.1:3425``。

    主机名大小写不敏感（``LOCALHOST`` 视为本机）；``[::1]`` 与 ``::1`` 等价。
    形似本机但并非本机的主机名一律不算（``localhost.evil.com``、
    ``127.0.0.1.evil.com``、``notlocalhost``、``[::1].evil.com``）。
    空串、空白串与非法地址不抛异常，只返回 False。

    参数：base_url 为网关地址字符串。
    返回：主机为 127.0.0.1 / localhost / ::1 时返回 True。

    >>> is_local_base_url("127.0.0.1")
    True
    >>> is_local_base_url("LOCALHOST")
    True
    >>> is_local_base_url("::1")
    True
    >>> is_local_base_url("http://[::1]:3425/v1")
    True
    >>> is_local_base_url("http://localhost.evil.com/v1")
    False
    """
    host = _extract_host(base_url)
    return host in _LOCAL_HOSTNAMES


def _extract_host(value: str) -> str | None:
    """从裸主机或完整 URL 中提取主机名（小写、去方括号）。

    参数：value 为地址字符串。
    返回：主机名；无法解析时返回 None。
    """
    text = (value or "").strip()
    if not text:
        return None
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        return _host_from_netloc(parts.netloc)
    if any(char.isspace() for char in text) or "/" in text:
        # 裸主机不允许出现空白或路径分隔符。
        return None
    return _host_from_netloc(text)


def _host_from_netloc(netloc: str) -> str | None:
    """从 netloc（或裸主机）里取出主机名，容错处理方括号 IPv6 与端口。

    参数：netloc 为 netloc 片段或裸主机字符串。
    返回：小写主机名（不含方括号）；非法时返回 None。
    """
    if not netloc:
        return None
    if "@" in netloc:  # 去掉 userinfo
        netloc = netloc.rsplit("@", 1)[1]
    if not netloc:
        return None
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            return None
        host = netloc[1:end]
        rest = netloc[end + 1 :]
        if rest and not rest.startswith(":"):
            # 形如 "[::1].evil.com"：方括号外还有内容，不是本机写法。
            return None
        if rest.startswith(":") and not rest[1:].isdigit():
            return None
        return host.lower()
    if "]" in netloc:
        return None
    if netloc.count(":") > 1:
        # 多个冒号：不带方括号的 IPv6 字面量，整体作为主机名，不拆端口。
        # 例如 "::1" 是回环地址，"::1:3425" 是带端口的歧义写法，均不作本机处理。
        return netloc.lower()
    if ":" in netloc:
        host, _, port = netloc.rpartition(":")
        if port and not port.isdigit():
            return None
        if not host:
            return None
        return host.lower()
    return netloc.lower()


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
    # G1：GET /models 同样带鉴权头与调用方标识。
    headers = gateway_headers(gateway.caller_id, gateway.api_key)

    # 请求结束后立即关闭连接（P2-1 / P3-6：不泄漏连接）。
    try:
        with _httpx.Client(**client_kwargs) as client:
            response = client.get(url, headers=headers)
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
    logger.info(
        "网关模型列表拉取成功 url=%s count=%d caller=%s",
        url,
        len(models),
        gateway.caller_id,
    )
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
    """按 会话模型 → 持久化默认模型 → AGENT_MODEL 顺序解析最终模型名。

    持久化默认模型（G3）本身已按规格 5.3 合并了两个来源：``DEFAULT_MODEL``
    （.env / 环境变量）优先，否则用 ``data/config.json`` 的 ``default_model``
    （Magpie 插件在 Agents 页选模型后写入）；两者都没有才回退 ``AGENT_MODEL``。
    ``/model`` 的会话覆盖只改本进程内存，不回写任何配置文件。

    参数：无。
    返回：解析出的模型名字符串。
    异常：三者均为空时抛 ProviderConfigError（可读中文提示）。
    """
    active = get_active_model()
    if active:
        return active

    settings = config.get_settings()
    if settings.default_model:
        logger.debug(
            "使用持久化默认模型 source=%s model=%s",
            getattr(settings, "default_model_source", "") or "unknown",
            settings.default_model,
        )
        return settings.default_model
    if settings.model:
        return settings.model

    raise ProviderConfigError(
        "未配置模型：请设置 DEFAULT_MODEL、在 Magpie Agents 页选模型，"
        "或使用 /model 指定会话模型。"
    )


def read_persisted_model() -> str:
    """返回 Magpie 插件写入的默认模型（``data/config.json`` 的 ``default_model``）。

    不看环境变量，供排查“Agents 页选了模型但 CLI 没用上”这类问题：
    若这里非空而 :func:`resolve_model` 返回的是别的值，说明 ``DEFAULT_MODEL``
    覆盖了插件写入的值（规格 5.3 的优先级本就如此）。

    参数：无。
    返回：模型 id；文件缺失或字段无效时为空字符串。
    """
    return config.read_persisted_model()


# ---------------------------------------------------------------------------
# G2：用量数据层（规格 CLI v3 5.2）
#
# 只负责取数与字段归一化：不缓存、不做 UI、不猜数据。
# 网关实测（2026-11，本机 3425）要点：
# - ``GET /v1/magpie/usage`` 的 ``agent=`` 查询参数当前被忽略，响应恒为全网关汇总，
#   但会附 ``agents[]`` 分项数组；本 Agent 的数值只能从该分项里取。
# - ``GET /v1/magpie/usage/requests`` 的 ``agent=`` 过滤生效（默认最多返回 500 行）。
# - 逐条记录字段为缩写：``t``（时间）、``in`` / ``out``（token）、``status``、``ms``。
# ---------------------------------------------------------------------------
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

