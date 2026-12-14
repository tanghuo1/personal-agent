"""模型网关巡检工具（技能包 1/3）：并发探测多个模型是否可用。

只读工具，不写任何文件、不改会话模型，也不调用 Agent 内核：

- 连接参数复用 ``agent.config`` / ``agent.provider``，优先级与
  ``agent.llm._connection_settings`` 一致：Magpie 网关就绪时用网关，
  否则回退 ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY``；
- 对每个模型向 ``{base_url}/chat/completions`` 发一次
  ``max_tokens=8`` 的最小请求，用 HTTP 状态码与异常类型判断可用性；
- 失败原因只保留状态码与异常类名，绝不回显密钥或上游报文。

结果约定：``data = {"ok": [{"model", "ms"}], "failed": [{"model", "reason"}],
"best": 最快可用模型或 None}``。全部失败仍返回工具级成功（``ok=True``），
让模型能读到完整探测结果；网络异常一律吞掉，不向内核抛出。
"""
from __future__ import annotations

import importlib
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from agent import config as agent_config
from agent import provider

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

# 动态导入：与 provider / diagnostics 保持同一口径，避免静态分析误报。
_httpx = importlib.import_module("httpx")

# 默认候选模型：本机 Magpie 网关常用的三个入口。
# 可用 ``GATEWAY_HEALTH_MODELS``（逗号分隔）覆盖。
MODELS_ENV = "GATEWAY_HEALTH_MODELS"
DEFAULT_MODELS: tuple[str, ...] = (
    "workbuddy/deepseek-v4.1-flash",
    "jet-hub-buddy/deepseek-v4-flash",
    "group/never-stuck",
)

# 单次探测的默认超时（秒）与允许区间。
DEFAULT_TIMEOUT = 8.0
MIN_TIMEOUT = 0.1
MAX_TIMEOUT = 120.0

# 并发探测上限：模型数量通常很少，6 个线程足以覆盖。
MAX_CONCURRENCY = 6
# ping 请求的生成上限：只要网关回 2xx 即视为可用，内容不重要。
PING_MAX_TOKENS = 8
PING_PROMPT = "ping"

# 失败原因前缀（测试与汇报都按这些可读文案判断）。
REASON_TIMEOUT = "timeout（超时）"


# ---------------------------------------------------------------------------
# 参数与目标解析
# ---------------------------------------------------------------------------
def _dedupe(items: list[str]) -> list[str]:
    """按首次出现顺序去重（模型名区分大小写，与网关口径一致）。"""
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique


def _candidate_models(raw: Any) -> list[str] | None:
    """解析候选模型列表。

    参数：raw 为工具参数里的 ``models``（可为 None / list）。
    返回：去重后的模型名列表；``models`` 显式传入但类型非法时返回 None。
          未传或为空时依次回退 ``GATEWAY_HEALTH_MODELS`` 与内置默认值。
    """
    if raw is not None and not isinstance(raw, list):
        return None
    if isinstance(raw, list):
        cleaned = [
            item.strip()
            for item in raw
            if isinstance(item, str) and item.strip()
        ]
        if cleaned:
            return _dedupe(cleaned)
    from_env = os.getenv(MODELS_ENV, "")
    env_models = [item.strip() for item in from_env.split(",") if item.strip()]
    if env_models:
        return _dedupe(env_models)
    return list(DEFAULT_MODELS)


def _coerce_timeout(raw: Any) -> float | None:
    """把参数里的 timeout 转成合法秒数；非法返回 None。"""
    if raw is None:
        return DEFAULT_TIMEOUT
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return min(value, MAX_TIMEOUT)


def _resolve_target() -> tuple[str, dict[str, str]]:
    """解析实际要探测的网关地址与请求头。

    与 ``agent.llm._connection_settings`` 口径一致：Magpie 网关就绪时优先，
    否则回退 OpenAI 兼容连接。头里只放鉴权与调用方标识，不落日志。

    参数：无。
    返回：(base_url, headers)。
    """
    settings = agent_config.get_settings()
    try:
        gateway = provider.get_gateway_settings()
    except Exception as exc:  # noqa: BLE001 - 网关配置读取失败只降级
        logger.debug("读取 Magpie 网关配置失败，回退 OPENAI_*：%s", exc)
        gateway = None
    if gateway is not None and gateway.is_ready:
        return (
            (gateway.base_url or "").strip(),
            provider.gateway_headers(gateway.caller_id, gateway.api_key),
        )
    headers: dict[str, str] = {}
    api_key = (settings.api_key or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return (settings.base_url or "").strip(), headers


# ---------------------------------------------------------------------------
# 单模型探测
# ---------------------------------------------------------------------------
def _http_post(
    url: str,
    *,
    headers: dict[str, str],
    json: dict[str, Any],
    timeout: float,
    trust_env: bool,
) -> Any:
    """执行一次 POST；单独抽出便于测试替换（不打真实网关）。"""
    return _httpx.post(
        url, headers=headers, json=json, timeout=timeout, trust_env=trust_env
    )


def _status_reason(status_code: int) -> str:
    """把 HTTP 状态码翻译成简短可读的原因。"""
    if status_code in (401, 403):
        return f"{status_code} 鉴权失败"
    if status_code == 429:
        return f"{status_code} 限流"
    if status_code in (400, 422):
        return f"{status_code} 参数错误"
    if status_code == 404:
        return "404 模型或路径不存在"
    if 500 <= status_code < 600:
        return f"{status_code} 上游错误"
    return f"HTTP {status_code}"


def _ping(
    model: str,
    base_url: str,
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    """探测单个模型：成功返回 {model, ok: True, ms}，失败返回 {model, ok: False, reason}。

    参数：model 为模型 id；base_url 为网关地址；headers 为鉴权头；
          timeout 为单次请求超时（秒）。
    返回：探测结果字典；任何异常都在此转换为 failed 条目。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": PING_PROMPT}],
        "max_tokens": PING_MAX_TOKENS,
        "stream": False,
    }
    trust_env = not provider.is_local_base_url(base_url)
    started = time.monotonic()
    try:
        response = _http_post(
            url,
            headers=headers,
            json=payload,
            timeout=timeout,
            trust_env=trust_env,
        )
    except _httpx.TimeoutException:
        return {"model": model, "ok": False, "reason": REASON_TIMEOUT}
    except _httpx.HTTPError as exc:
        return {
            "model": model,
            "ok": False,
            "reason": f"网络错误（{type(exc).__name__}）",
        }
    except Exception as exc:  # noqa: BLE001 - 未知异常同样降级为 failed
        logger.debug("探测模型 %s 出现未知异常：%s", model, exc)
        return {
            "model": model,
            "ok": False,
            "reason": f"错误（{type(exc).__name__}）",
        }
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    status_code = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status_code < 300:
        return {"model": model, "ok": True, "ms": elapsed_ms}
    return {"model": model, "ok": False, "reason": _status_reason(status_code)}


# ---------------------------------------------------------------------------
# 工具入口
# ---------------------------------------------------------------------------
def gateway_health(params: dict) -> dict:
    """并发探测候选模型，返回可用列表、失败原因与建议模型。

    参数：params 支持 ``models``（可选字符串数组）与 ``timeout``（秒，默认 8）。
    返回：``{"ok": True, "data": {"ok": [...], "failed": [...], "best": ...},
          "message": ...}``；参数非法时返回 ``fail(...)``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)

    models = _candidate_models(params.get("models"))
    if models is None:
        return fail("models 必须是字符串数组")
    if not models:
        return fail("没有可探测的模型")

    timeout = _coerce_timeout(params.get("timeout"))
    if timeout is None:
        return fail("timeout 必须是大于 0 的秒数")

    base_url, headers = _resolve_target()
    if not base_url:
        return fail("未配置模型网关地址（MAGPIE_BASE_URL / OPENAI_BASE_URL）")

    workers = max(1, min(MAX_CONCURRENCY, len(models)))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gw-health") as pool:
        futures = [
            pool.submit(_ping, model, base_url, headers, timeout)
            for model in models
        ]
        for model, future in zip(models, futures):
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001 - 线程内异常也不外抛
                logger.debug("探测模型 %s 的线程异常：%s", model, exc)
                results.append(
                    {
                        "model": model,
                        "ok": False,
                        "reason": f"错误（{type(exc).__name__}）",
                    }
                )

    available = sorted(
        (
            {"model": item["model"], "ms": int(item["ms"])}
            for item in results
            if item.get("ok")
        ),
        key=lambda item: item["ms"],
    )
    failed = [
        {"model": item["model"], "reason": str(item.get("reason") or "未知原因")}
        for item in results
        if not item.get("ok")
    ]
    best = available[0]["model"] if available else None

    if available and not failed:
        message = f"已探测 {len(models)} 个模型，全部可用；建议使用 {best}"
    elif available:
        message = (
            f"已探测 {len(models)} 个模型：{len(available)} 个可用、"
            f"{len(failed)} 个失败；建议使用 {best}"
        )
    else:
        message = (
            f"已探测 {len(models)} 个模型，全部不可用；"
            "请检查网关进程是否运行（127.0.0.1:3425）"
        )

    return ok({"ok": available, "failed": failed, "best": best}, message)
