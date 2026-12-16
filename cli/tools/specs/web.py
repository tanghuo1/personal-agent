"""联网搜索与 URL 抓取工具定义（web_tools 尚未合并时降级为可读错误）。"""
from __future__ import annotations

import importlib
import inspect
from typing import Any, Callable

from .. import fail, ok
from .base import ToolSpec, _object_schema


def _load_web_tools() -> tuple[Any, Any, str]:
    """尝试加载联网工具模块。

    返回：(web_search 函数, fetch_url 函数, 错误说明)；
          模块缺失或函数缺失时，函数为 None，错误说明非空。
    """
    # 模块名放在变量里：本模块是同包内的可选依赖（同事 C 的分支合并前不存在），
    # 写死字符串常量会被静态检查当成第三方导入。
    module_name = "..web_tools"
    try:
        module = importlib.import_module(module_name, __package__)
    except Exception as exc:
        return None, None, f"tools/web_tools.py 尚未就绪：{exc}"
    search = getattr(module, "web_search", None)
    fetch = getattr(module, "fetch_url", None)
    missing = [
        name
        for name, value in (("web_search", search), ("fetch_url", fetch))
        if not callable(value)
    ]
    error = f"tools/web_tools.py 缺少可调用函数：{', '.join(missing)}" if missing else ""
    return (search if callable(search) else None, fetch if callable(fetch) else None, error)


_web_search, _fetch_url, _WEB_TOOLS_ERROR = _load_web_tools()


def _invoke_web_tool(func: Callable[..., Any], params: dict) -> Any:
    """调用联网工具，兼容「收 dict」与「收具名参数」两种签名。

    参数：func 为目标函数，params 为注册表收到的参数字典。
    返回：目标函数的返回值。
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return func(params)
    parameters = signature.parameters
    accepts_kwargs = any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    positional = [
        item
        for item in parameters.values()
        if item.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) == 1 and not accepts_kwargs:
        if positional[0].name in {"params", "arguments", "args", "payload"}:
            return func(params)
        filtered = {key: value for key, value in params.items() if key in parameters}
        return func(**filtered)
    if accepts_kwargs:
        return func(**params)
    filtered = {key: value for key, value in params.items() if key in parameters}
    return func(**filtered)


def _adapt_web_tool(func: Callable[..., Any] | None, tool_name: str) -> Callable[[dict], dict]:
    """把联网工具包装成注册表约定的 func(params) -> dict。

    参数：func 为原始工具函数（可为 None，表示尚未就绪），tool_name 为工具名。
    返回：注册表可直接使用的 handler；未就绪时返回可读错误而非抛异常。
    """

    def handler(params: dict) -> dict:
        if func is None:
            reason = _WEB_TOOLS_ERROR or "联网工具模块尚未就绪"
            return fail(f"{tool_name} 暂不可用：{reason}")
        if not isinstance(params, dict):
            return fail("params 必须是 dict 类型")
        try:
            result = _invoke_web_tool(func, params)
        except TypeError as exc:
            return fail(f"{tool_name} 参数不匹配：{exc}")
        except Exception as exc:
            return fail(f"{tool_name} 执行失败：{exc}")
        if isinstance(result, dict):
            return result
        return ok({"result": result}, f"{tool_name} 执行完成")

    return handler


_WEB_SEARCH_HANDLER = _adapt_web_tool(_web_search, "web_search")
_FETCH_URL_HANDLER = _adapt_web_tool(_fetch_url, "fetch_url")


def build_specs() -> dict[str, ToolSpec]:
    return {
    "web_search": ToolSpec(
        name="web_search",
        capabilities=frozenset({"read_external"}),
        description=(
            "联网搜索：按查询词返回若干条结果的标题、链接、摘要与时间，可选限定时间范围。"
            "当用户询问需要联网的信息、要求核实最新动态或事实时使用。"
        ),
        parameters=_object_schema(
            {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "搜索关键词或问题",
                },
                "time_range": {
                    "type": "string",
                    "description": "可选：时间范围限定，例如 \"day\"、\"week\"、\"month\"、\"year\"",
                },
            },
            ["query"],
        ),
        handler=_WEB_SEARCH_HANDLER,
        mutating=False,
        returns_untrusted=True,
    ),
    "fetch_url": ToolSpec(
        name="fetch_url",
        capabilities=frozenset({"read_external"}),
        description=(
            "抓取指定 URL 的正文内容（去除导航与广告，PDF 提取文本），返回标题与可读文本。"
            "当用户给出具体网址并要求阅读、总结该页面内容时使用。"
        ),
        parameters=_object_schema(
            {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要抓取的 http/https 网址",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：返回正文的最大字符数，默认由工具内部决定",
                },
            },
            ["url"],
        ),
        handler=_FETCH_URL_HANDLER,
        mutating=False,
        returns_untrusted=True,
    ),
    }
