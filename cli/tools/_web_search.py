"""联网搜索提供商实现（web_tools 拆分）。"""
from __future__ import annotations

from typing import Any

import httpx  # pyright: ignore[reportMissingImports]

from agent.secrets import resolve_secret

from . import fail, ok, validate_params
from ._web_common import (
    BRAVE_ENDPOINT,
    MAX_RESULTS,
    SEARCH_TIMEOUT,
    SUPPORTED_PROVIDERS,
    TAVILY_ENDPOINT,
    _BRAVE_FRESHNESS,
    _SNIPPET_LIMIT,
    _TIME_RANGE_ALIASES,
    _ToolError,
    _client_options,
    _collapse,
    _env,
    _strip_markup,
)

# ---------------------------------------------------------------------------
# 搜索提供商
# ---------------------------------------------------------------------------
def _search_config() -> tuple[str, str]:
    """解析搜索提供商与密钥：提供商缺省 tavily，密钥可回退到提供商专属变量。"""
    provider = (_env("SEARCH_PROVIDER") or "tavily").lower()
    key = resolve_secret(_env("SEARCH_API_KEY"))
    if not key and provider in SUPPORTED_PROVIDERS:
        key = resolve_secret(_env(f"{provider.upper()}_API_KEY"))
    return provider, key


def _normalize_time_range(raw: str) -> str | None:
    """把 time_range 归一化为 day/week/month/year；无法识别返回 None。"""
    return _TIME_RANGE_ALIASES.get(_collapse(raw).lower())


def _normalized_result(
    title: Any, url: Any, snippet: Any, published: Any = None
) -> dict[str, str] | None:
    """归一化单条搜索结果；缺少可用链接时返回 None。"""
    if not isinstance(url, str) or not url.strip():
        return None
    clean_url = url.strip()
    clean_title = _strip_markup(title) if isinstance(title, str) else ""
    clean_snippet = _strip_markup(snippet)
    if len(clean_snippet) > _SNIPPET_LIMIT:
        clean_snippet = clean_snippet[:_SNIPPET_LIMIT] + "…"
    item = {
        "title": clean_title or clean_url,
        "url": clean_url,
        "snippet": clean_snippet,
    }
    if isinstance(published, str) and published.strip():
        item["published"] = _collapse(published)
    return item


def _tavily_search(query: str, key: str, time_range: str | None) -> list[dict[str, str]]:
    """POST Tavily /search 并归一化结果。失败抛 _ToolError。"""
    payload: dict[str, Any] = {
        "api_key": key,
        "query": query,
        "max_results": MAX_RESULTS,
        "search_depth": "basic",
        "include_answer": False,
    }
    if time_range:
        payload["time_range"] = time_range
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

    try:
        with httpx.Client(**_client_options(TAVILY_ENDPOINT, SEARCH_TIMEOUT)) as client:
            response = client.post(TAVILY_ENDPOINT, json=payload, headers=headers)
    except httpx.TimeoutException:
        raise _ToolError(f"Tavily 搜索超时（>{SEARCH_TIMEOUT:g} 秒），请稍后重试") from None
    except httpx.HTTPError as exc:
        raise _ToolError(f"Tavily 搜索网络请求失败：{exc.__class__.__name__}: {exc}") from None

    if response.status_code != 200:
        raise _ToolError(
            f"Tavily 搜索返回异常状态码 HTTP {response.status_code}"
            f"（请检查 SEARCH_API_KEY 是否有效或配额是否用尽）"
        )
    try:
        data = response.json()
    except ValueError:
        raise _ToolError("Tavily 返回内容不是合法 JSON") from None
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise _ToolError("Tavily 返回结构异常：缺少 results 列表")

    results: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item = _normalized_result(
            entry.get("title"),
            entry.get("url"),
            entry.get("content"),
            entry.get("published_date"),
        )
        if item is not None:
            results.append(item)
        if len(results) >= MAX_RESULTS:
            break
    return results


def _brave_search(query: str, key: str, time_range: str | None) -> list[dict[str, str]]:
    """GET Brave web/search 并归一化结果。失败抛 _ToolError。"""
    params: dict[str, Any] = {"q": query, "count": MAX_RESULTS, "text_decorations": False}
    if time_range:
        params["freshness"] = _BRAVE_FRESHNESS[time_range]
    headers = {"X-Subscription-Token": key, "Accept": "application/json"}

    try:
        with httpx.Client(**_client_options(BRAVE_ENDPOINT, SEARCH_TIMEOUT)) as client:
            response = client.get(BRAVE_ENDPOINT, params=params, headers=headers)
    except httpx.TimeoutException:
        raise _ToolError(f"Brave 搜索超时（>{SEARCH_TIMEOUT:g} 秒），请稍后重试") from None
    except httpx.HTTPError as exc:
        raise _ToolError(f"Brave 搜索网络请求失败：{exc.__class__.__name__}: {exc}") from None

    if response.status_code != 200:
        raise _ToolError(
            f"Brave 搜索返回异常状态码 HTTP {response.status_code}"
            f"（请检查 SEARCH_API_KEY 是否有效或配额是否用尽）"
        )
    try:
        data = response.json()
    except ValueError:
        raise _ToolError("Brave 返回内容不是合法 JSON") from None
    web = data.get("web") if isinstance(data, dict) else None
    items = web.get("results") if isinstance(web, dict) else None
    if not isinstance(items, list):
        raise _ToolError("Brave 返回结构异常：缺少 web.results 列表")

    results: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item = _normalized_result(
            entry.get("title"),
            entry.get("url"),
            entry.get("description"),
            entry.get("page_age") or entry.get("age"),
        )
        if item is not None:
            results.append(item)
        if len(results) >= MAX_RESULTS:
            break
    return results


def web_search(params: dict) -> dict:
    """按配置的提供商做网页搜索，返回归一化结果列表（最多 5 条）。

    参数：params = {"query": str, "time_range"?: "day"|"week"|"month"|"year"}，
          time_range 可省略（也接受 d/w/m/y 简写）。
    返回：成功时 {"ok": True, "data": {"provider", "query",
          "results": [{"title", "url", "snippet", "published"?}]}, "message"}；
          未配置 key、提供商未知、参数非法、网络失败或非 200 时返回
          {"ok": False, "data": {}, "message": <可读中文>}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    query = checked.get("query")
    if not isinstance(query, str) or not query.strip():
        return fail("query 必须是非空字符串")
    query = _collapse(query)

    raw_range = checked.get("time_range")
    time_range: str | None = None
    if raw_range is not None:
        if not isinstance(raw_range, str):
            return fail("time_range 必须是字符串，例如 day、week、month、year")
        time_range = _normalize_time_range(raw_range)
        if time_range is None:
            return fail(
                f"time_range 取值不合法：{raw_range!r}；可选 day、week、month、year"
            )

    provider, key = _search_config()
    if provider not in SUPPORTED_PROVIDERS:
        return fail(
            f"未知搜索提供商：{provider!r}；SEARCH_PROVIDER 仅支持 "
            + "、".join(SUPPORTED_PROVIDERS)
        )
    if not key:
        return fail(
            "未配置搜索 API Key：请设置环境变量 SEARCH_API_KEY"
            f"（当前提供商 {provider}），或 {provider.upper()}_API_KEY"
        )

    try:
        if provider == "tavily":
            results = _tavily_search(query, key, time_range)
        else:
            results = _brave_search(query, key, time_range)
    except _ToolError as exc:
        return fail(str(exc))
    except Exception as exc:  # 兜底：任何意外都不向内核抛栈
        return fail(f"{provider} 搜索失败：{exc.__class__.__name__}: {exc}")

    return ok(
        {"provider": provider, "query": query, "results": results},
        f"已通过 {provider} 搜索到 {len(results)} 条结果",
    )
