"""Magpie 网关配置、模型列表、会话模型解析与用量数据层。

覆盖规格 CLI v2 4.3（配置与模型客户端）与 CLI v3 5.2（``/usage`` 数据契约）。
本模块只服务配置与网关客户端：不依赖 graph / memory / tools，
不做模型推理，也不读写记忆文件；用量函数只取数并归一化，不缓存、不做 UI。
"""
from __future__ import annotations

import importlib
import logging
import math
import time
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


# ---------------------------------------------------------------------------
# W5-a：模型元数据（上下文窗口 + 价格）
#
# 网关实测（2026-11，本机 3425 ``GET /v1/models``）：共 400 个模型，字段为
# ``id``（形如 ``<provider>/<name>``）、``display_name``、``context_length`` /
# ``context_window``、``max_input_tokens``、``max_output_tokens``、
# ``pricing.prompt`` / ``pricing.completion``、``owned_by``。
# 其中 ``max_output_tokens`` 与 ``pricing`` 并非每个模型都有（约 342/400 与
# 256/400），因此归一化只搬运网关给的真实值：缺失一律 None，绝不编造 0。
#
# 本节不改 ``list_models()`` 的行为与返回类型（仍是 ``list[str]``），
# 只在旁路新增 ``list_model_details()`` / ``get_model_info()``。
# ---------------------------------------------------------------------------

#: 归一化后的模型元数据固定字段（顺序即展示顺序）。
MODEL_DETAIL_FIELDS = (
    "id",
    "display_name",
    "context_window",
    "max_input",
    "max_output",
    "prompt_price",
    "completion_price",
    "provider",
)

#: ``get_model_info()`` 的元数据缓存有效期（秒）。
MODEL_META_CACHE_TTL = 60.0

# 进程内缓存：仅 ``get_model_info()`` 使用，保存网关地址、模型列表与过期时刻。
_model_meta_cache: dict[str, Any] = {
    "base_url": None,
    "models": None,
    "expires_at": 0.0,
}


def _meta_text(value: Any) -> str | None:
    """取文本字段；非字符串或空白返回 None（不编造默认值）。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _meta_int(value: Any) -> int | None:
    """取整数字段；布尔、非数值、NaN / inf 一律返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                return None
            return int(number) if math.isfinite(number) else None
    return None


def _meta_float(value: Any) -> float | None:
    """取浮点字段；布尔、非数值、NaN / inf 一律返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _meta_first_int(source: dict[str, Any], *keys: str) -> int | None:
    """按候选字段名依次取整数值，取第一个能解析出数字的字段。

    参数：source 为字段来源 dict；keys 为字段名候选。
    返回：解析出的整数；全部缺失或无法解析返回 None。
    """
    for key in keys:
        value = _meta_int(source.get(key))
        if value is not None:
            return value
    return None


def _meta_price(
    pricing: dict[str, Any],
    source: dict[str, Any],
    pricing_keys: tuple[str, ...],
    source_keys: tuple[str, ...],
) -> float | None:
    """取价格字段：先看 ``pricing`` 子对象，再看模型对象顶层。

    Magpie 实测把价格放在 ``pricing.prompt`` / ``pricing.completion``，
    且是字符串形式的十进制数（需转 float）；顶层字段是通用网关的写法。

    参数：pricing 为模型上的 pricing 子对象（没有则传空 dict）；source 为模型对象；
          pricing_keys / source_keys 为各自的候选字段名。
    返回：价格浮点数；缺失或无法解析返回 None（不编造 0）。
    """
    for key in pricing_keys:
        value = _meta_float(pricing.get(key))
        if value is not None:
            return value
    for key in source_keys:
        value = _meta_float(source.get(key))
        if value is not None:
            return value
    return None


def _normalize_model_detail(item: Any) -> dict[str, Any] | None:
    """把网关返回的单条模型归一化为元数据 dict。

    归一化规则（缺字段一律 None，不编造 0）：

    - ``id``：``id`` / ``name`` / ``model``；都没有则该条目无法定位，返回 None；
    - ``display_name``：``display_name`` / ``name`` / ``magpie_label`` / ``label``；
    - ``context_window``：``context_window`` / ``context_length``（Magpie 实测字段）；
    - ``max_input``：``max_input_tokens`` / ``max_input``；
    - ``max_output``：``max_output_tokens`` / ``max_output``；
    - ``prompt_price``：``pricing.prompt`` / ``pricing.input`` / 顶层 ``prompt_price``；
    - ``completion_price``：``pricing.completion`` / ``pricing.output`` /
      顶层 ``completion_price``；
    - ``provider``：``provider`` / ``owned_by``（Magpie 实测字段）/ 模型 id 的 ``provider/`` 前缀。

    参数：item 为网关返回的单条模型（通常是 dict）。
    返回：归一化后的元数据 dict（字段固定为 :data:`MODEL_DETAIL_FIELDS`）；
          条目不是 dict 或没有可用 id 时返回 None。
    """
    if not isinstance(item, dict):
        return None

    model_id = ""
    for key in ("id", "name", "model"):
        model_id = _meta_text(item.get(key)) or ""
        if model_id:
            break
    if not model_id:
        return None

    raw_pricing = item.get("pricing")
    pricing = raw_pricing if isinstance(raw_pricing, dict) else {}

    provider = (
        _meta_text(item.get("provider"))
        or _meta_text(item.get("owned_by"))
        or _meta_text(model_id.split("/", 1)[0] if "/" in model_id else None)
    )

    return {
        "id": model_id,
        "display_name": (
            _meta_text(item.get("display_name"))
            or _meta_text(item.get("name"))
            or _meta_text(item.get("magpie_label"))
            or _meta_text(item.get("label"))
        ),
        "context_window": _meta_first_int(item, "context_window", "context_length"),
        "max_input": _meta_first_int(item, "max_input_tokens", "max_input"),
        "max_output": _meta_first_int(item, "max_output_tokens", "max_output"),
        "prompt_price": _meta_price(
            pricing,
            item,
            ("prompt", "input"),
            ("prompt_price", "prompt"),
        ),
        "completion_price": _meta_price(
            pricing,
            item,
            ("completion", "output"),
            ("completion_price", "completion"),
        ),
        "provider": provider,
    }


def _request_models_json() -> Any:
    """GET ``{base_url}/models`` 并返回解析后的 JSON（不做字段归一化）。

    与 :func:`list_models` 走同一套鉴权头、本机代理绕过与超时设置。

    参数：无。
    返回：响应 JSON（结构由网关决定，调用方自行校验）。
    异常：ProviderConfigError（缺网关地址）、GatewayUnavailableError、GatewayResponseError。
    """
    gateway = get_gateway_settings()
    base = (gateway.base_url or "").strip().rstrip("/")
    if not base:
        raise ProviderConfigError("未配置 Magpie 网关地址：请设置 MAGPIE_BASE_URL")
    url = base + "/models"
    timeout = config.get_settings().request_timeout

    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if is_local_base_url(base):
        client_kwargs["trust_env"] = False
    headers = gateway_headers(gateway.caller_id, gateway.api_key)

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
        return response.json()
    except ValueError as exc:
        raise GatewayResponseError(f"模型网关返回内容不是合法 JSON：{url}") from exc


def list_model_details() -> list[dict[str, Any]]:
    """拉取模型元数据：``GET {base_url}/models``，逐条归一化。

    每个模型归一化为固定字段 dict（:data:`MODEL_DETAIL_FIELDS`）：
    ``id`` / ``display_name`` / ``context_window`` / ``max_input`` /
    ``max_output`` / ``prompt_price`` / ``completion_price`` / ``provider``。
    网关没给的字段为 None（不编造 0）；无法定位 id 的条目直接跳过。

    本函数不改变 :func:`list_models` 的行为与返回类型，也不复用其缓存语义：
    每次调用都重新向网关取数（``get_model_info()`` 另有 60s 缓存）。

    参数：无。
    返回：归一化后的模型元数据列表（顺序与网关一致，id 去重）。
    异常：ProviderConfigError / GatewayUnavailableError / GatewayResponseError。
    """
    payload = _request_models_json()
    if isinstance(payload, dict):
        data = payload.get("data")
    elif isinstance(payload, list):
        data = payload
    else:
        data = None
    if not isinstance(data, list):
        raise GatewayResponseError("模型列表响应结构异常：缺少 data 数组")

    details: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in data:
        detail = _normalize_model_detail(item)
        if detail is None:
            continue
        if detail["id"] in seen:
            continue
        seen.add(detail["id"])
        details.append(detail)

    logger.info("网关模型元数据拉取成功 count=%d", len(details))
    return details


def clear_model_meta_cache() -> None:
    """清空模型元数据缓存（换网关、测试或需要立即刷新时调用）。"""
    _model_meta_cache["base_url"] = None
    _model_meta_cache["models"] = None
    _model_meta_cache["expires_at"] = 0.0


def _cached_model_details() -> list[dict[str, Any]] | None:
    """取模型元数据列表（60s 缓存）；拉取失败返回 None。

    参数：无。
    返回：归一化后的元数据列表；网关不可用 / 响应异常时返回 None（不抛异常）。
    """
    gateway = get_gateway_settings()
    base = (gateway.base_url or "").strip().rstrip("/")
    now = time.monotonic()
    cached = _model_meta_cache.get("models")
    if (
        cached is not None
        and _model_meta_cache.get("base_url") == base
        and now < float(_model_meta_cache.get("expires_at") or 0.0)
    ):
        return list(cached)

    try:
        details = list_model_details()
    except ProviderError as exc:
        logger.warning("模型元数据拉取失败，本次不使用元数据：%s", exc)
        return None

    _model_meta_cache["base_url"] = base
    _model_meta_cache["models"] = list(details)
    _model_meta_cache["expires_at"] = now + MODEL_META_CACHE_TTL
    return details


def _match_model_details(
    details: list[dict[str, Any]], model_id: str
) -> dict[str, Any] | None:
    """在归一化列表里按 id 查找模型条目。

    匹配顺序（大小写不敏感）：

    1. 模型 id 全量相等；
    2. 去掉 ``provider/`` 前缀后相等（仅当唯一命中时才返回，多个同名视为歧义）；
    3. 只取 id 最后一段相等（兼容 id 中含多层路径的模型，同样要求唯一命中）。

    参数：details 为归一化后的元数据列表；model_id 为待查模型名。
    返回：命中的元数据 dict（副本）；没命中或存在歧义时返回 None。
    """
    query = (model_id or "").strip().lower()
    if not query:
        return None

    # 第 1 层：id 全量相等。
    for detail in details:
        if detail["id"].lower() == query:
            return dict(detail)

    # 第 2 层：去掉 provider/ 前缀后相等。
    query_suffix = query.split("/", 1)[-1]
    candidates = [
        detail
        for detail in details
        if detail["id"].split("/", 1)[-1].lower() == query_suffix
    ]
    if len(candidates) == 1:
        return dict(candidates[0])
    if len(candidates) > 1:
        # 同名模型有多个 provider 前缀版本，无法唯一确定，返回 None 而不是猜一个。
        return None

    # 第 3 层：只取 id 最后一段相等（id 含多层路径时的兜底）。
    query_tail = query.rsplit("/", 1)[-1]
    candidates = [
        detail
        for detail in details
        if detail["id"].rsplit("/", 1)[-1].lower() == query_tail
    ]
    if len(candidates) == 1:
        return dict(candidates[0])
    return None


def get_model_info(model_id: str) -> dict[str, Any] | None:
    """按 id 查模型元数据（上下文窗口 + 价格），带 60s 缓存。

    匹配规则：先按 id 全量相等（大小写不敏感），再按去掉 ``provider/`` 前缀
    后的名字唯一匹配；多个 provider 下同名时视为歧义，返回 None。

    参数：model_id 为模型 id 或去掉 provider 前缀的模型名。
    返回：归一化后的元数据 dict（字段同 :data:`MODEL_DETAIL_FIELDS`）；
          模型不存在、存在歧义或网关取数失败时返回 None（本函数不抛异常）。
    """
    if not isinstance(model_id, str) or not model_id.strip():
        return None

    details = _cached_model_details()
    if not details:
        return None
    return _match_model_details(details, model_id.strip())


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


def clear_active_model() -> None:
    """清除进程内会话模型覆盖，回退到持久化默认模型。"""
    global _active_model
    _active_model = None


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



from .provider_usage import (  # noqa: E402,F401
    DEFAULT_USAGE_PERIOD,
    USAGE_REQUESTS_MAX_LIMIT,
    USAGE_REQUESTS_PATH,
    USAGE_SUMMARY_PATH,
    _normalize_usage_record,
    _usage_cost,
    _usage_field,
    _usage_int,
    _usage_int_param,
    _usage_number,
    _usage_period,
    _usage_request,
    _usage_scope,
    _usage_text,
    get_usage_requests,
    get_usage_summary,
)
