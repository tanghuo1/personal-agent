"""LangGraph Agent 内核（规格 3.2.2，阶段 2）。

图结构：
    load_state → model_node ──(条件)──> tool_node → model_node
                          └──────────> reply_node → END

阶段 2 要点：
- 工具选择完全交给模型的 function calling，已删除关键词路由。
- ``model_node`` 通过 ``tools.registry`` 的 ``get_tool_schemas()`` 提供工具 schema；
  ``tool_node`` 通过 ``get_handler(name)`` 取执行函数，未知工具返回错误结果。
- 工具结果按 OpenAI function calling 协议以 ``role: "tool"`` 消息回传，再调模型。
- 单轮工具调用次数受 ``TOOL_CALL_LIMIT`` 限制，达到上限后让模型基于已有结果回复。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable

from langgraph.graph import END, StateGraph

from . import config, llm, memory, provider
from .state import AgentState

logger = logging.getLogger(__name__)

# 工具事件观察者：CLI 层用它实时展示“调用前显示工具名、完成后显示摘要”。
# 默认 None；由 ``run_agent`` 在单次调用期间临时设置。
_TOOL_OBSERVER: Callable[[str, dict[str, Any]], None] | None = None


def set_tool_observer(observer: Callable[[str, dict[str, Any]], None] | None) -> Callable[[str, dict[str, Any]], None] | None:
    """设置工具事件观察者，返回原观察者（便于调用方复原）。

    观察者签名为 ``observer(event, payload)``，事件名：
    - ``tool_start``：``{"name": 工具名, "params": 参数}``，执行前触发；
    - ``tool_end``：``{"name": 工具名, "result": 工具结果}``，执行后触发。
    """
    global _TOOL_OBSERVER
    previous = _TOOL_OBSERVER
    _TOOL_OBSERVER = observer
    return previous

# 工具注册表由 tools/ 并行开发；尚未合入时降级为“工具不可用”，不影响纯对话。
try:
    from tools.registry import get_handler, get_tool_schemas
except Exception:  # noqa: BLE001 - 注册表缺失属于并行开发期的预期状态
    get_handler = None  # type: ignore[assignment]
    get_tool_schemas = None  # type: ignore[assignment]
    _REGISTRY_AVAILABLE = False
else:
    _REGISTRY_AVAILABLE = True

# 昵称设定识别（“叫我XX”“以后叫我XX”“称呼我为XX”），仅用于偏好更新。
_NICKNAME_PATTERN = re.compile(
    r"(?:以后叫我|称呼我为|叫我|你可以叫我)\s*([^\s，。,\.！!？?、]{1,20})"
)

# 单次日志中工具参数的最大展示长度，避免日志过长。
_PARAM_LOG_LIMIT = 200


# ---------------------------------------------------------------------------
# 消息与系统提示词组装（规格 3.2.4）
# ---------------------------------------------------------------------------
def _build_system_prompt(preferences: dict[str, Any], todos: list[dict[str, Any]]) -> str:
    """组装系统提示：助理定位 + 称呼来源 + 语气注入 + 待办摘要 + 额外偏好。

    提示词只使用本地偏好内容，绝不写入任何 API Key 或鉴权信息。
    """
    name = preferences.get("name") or "你"
    tone = preferences.get("tone") or "简洁直接，像私人助理一样回应"
    lines = [
        "你是一个完全属于用户本人的私人 AI 助理，兼顾工作协助与日常聊天陪伴。",
        f"用户的称呼是「{name}」（来自本地偏好 preferences.name），请自然地用这个称呼回应。",
        f"回复风格要求：{tone}。",
        "回答使用简体中文，信息准确、可执行；不确定时如实说明。",
        "需要汇总信息、记录笔记或管理待办时，可以调用已注册的工具；不需要时直接自然对话。",
    ]

    pending_todos = [
        item
        for item in todos
        if isinstance(item, dict) and item.get("status") == "pending"
    ]
    if pending_todos:
        summary = "；".join(
            f"{item.get('id')} {item.get('text')}" for item in pending_todos[:10]
        )
        lines.append(f"当前待办（共 {len(pending_todos)} 条）：{summary}")

    extra = preferences.get("extra")
    if isinstance(extra, dict):
        for key, value in extra.items():
            lines.append(f"补充偏好 {key}：{value}")
    return "\n".join(lines)


def _build_messages(state: AgentState) -> list[dict[str, Any]]:
    """组装消息列表：系统提示 → 最近历史 → 当前用户消息。"""
    preferences = state.get("preferences") or {}
    todos = state.get("todos") or []
    history = state.get("history") or []

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(preferences, todos)}
    ]
    for entry in history:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        content = entry.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": state.get("user_input") or ""})
    return messages


def _tool_results_to_messages(tool_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把工具结果转为 function calling 协议消息。

    生成一条 ``assistant`` 消息（携带本轮全部 ``tool_calls``）与对应的
    ``role: "tool"`` 消息（``tool_call_id`` 一一匹配），供模型据此生成回复。
    """
    assistant_calls = [
        {
            "id": item.get("id"),
            "type": "function",
            "function": {
                "name": item.get("tool", ""),
                "arguments": item.get("raw_arguments") or "{}",
            },
        }
        for item in tool_results
    ]
    messages: list[dict[str, Any]] = [
        {"role": "assistant", "content": None, "tool_calls": assistant_calls}
    ]
    for item in tool_results:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": item.get("id"),
                "content": json.dumps(item.get("result") or {}, ensure_ascii=False),
            }
        )
    return messages


def _extract_content(message: Any, fallback: str = "模型未返回内容。") -> str:
    """从 message 对象中提取文本内容，兼容多模态分段格式。"""
    content = getattr(message, "content", None)
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("text")
        ]
        joined = "".join(parts).strip()
        if joined:
            return joined
    return fallback


# ---------------------------------------------------------------------------
# 工具注册表访问与 tool_calls 解析
# ---------------------------------------------------------------------------
def _tool_schemas() -> list[dict[str, Any]] | None:
    """返回 OpenAI tools schema；注册表不可用时返回 ``None``。"""
    if get_tool_schemas is None:
        logger.warning("工具注册表不可用，本轮不向模型提供工具")
        return None
    try:
        schemas = get_tool_schemas()
    except Exception as exc:  # 注册表异常不应中断对话
        logger.error("读取工具 schema 失败：%s", exc, exc_info=True)
        return None
    return schemas or None


def _resolve_handler(name: str) -> Callable[[dict], dict] | None:
    """按名取工具执行函数；未注册或注册表不可用时返回 ``None``。"""
    if get_handler is None:
        logger.warning("工具注册表不可用，无法解析工具：%s", name)
        return None
    try:
        return get_handler(name)
    except Exception as exc:
        logger.error("读取工具处理器失败 name=%s：%s", name, exc, exc_info=True)
        return None


def _call_model(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, model: str = "") -> Any:
    """调用模型并兜底：``llm.chat`` 若意外抛出异常，转为可读错误消息。

    ``model`` 由 :func:`_resolve_model` 解析（会话模型 → provider 默认模型）；
    解析失败时传空串，由 ``llm.chat`` 内部转成可读错误提示。

    正常情况下异常已由 :mod:`agent.llm` 内部转换为 ``ChatMessage``；
    这里再加一层保护，保证模型层故障不会中断命令行主循环。
    """
    try:
        return llm.chat(messages, model=model or None, tools=tools)
    except Exception as exc:
        logger.error("模型调用异常（已兜底）：%s", exc, exc_info=True)
        return llm.ChatMessage(content="模型服务暂时不可用，请稍后重试。")


def _resolve_model(state: AgentState) -> str:
    """解析本轮使用的模型名（规格 4.3 / 第 7 节）。

    优先使用状态里的 ``active_model``（当前会话模型）；
    为空时回退 ``provider.resolve_model()``（会话模型 → DEFAULT_MODEL → AGENT_MODEL）。
    解析失败时返回空串，由 ``llm.chat`` 给出可读错误提示。
    """
    active = str(state.get("active_model") or "").strip()
    if active:
        return active
    try:
        return provider.resolve_model()
    except provider.ProviderError as exc:
        logger.warning("解析模型名失败：%s", exc)
        return ""


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    """从 dict 或对象中按多个候选字段名取值。"""
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _parse_tool_calls(message: Any) -> list[dict[str, Any]]:
    """把模型返回的 ``tool_calls`` 解析为统一结构。

    返回列表项：``{"id", "name", "params", "raw_arguments", "parse_error"}``。
    参数 JSON 解析失败时不抛异常，而是记录 ``parse_error``，由工具节点转成错误结果。
    """
    raw_calls = _get_field(message, "tool_calls", default=None)
    if not raw_calls:
        return []

    parsed: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_calls, start=1):
        function = _get_field(raw, "function", default=None)
        name = _get_field(function, "name", default=None)
        arguments = _get_field(function, "arguments", default=None)
        if name is None and function is None:
            name = _get_field(raw, "name", default=None)
            arguments = _get_field(raw, "arguments", default=None)

        call_id = _get_field(raw, "id", default=None) or f"call_{index}"
        params: dict[str, Any] = {}
        parse_error: str | None = None

        if isinstance(arguments, dict):
            params = arguments
            raw_arguments = json.dumps(arguments, ensure_ascii=False)
        elif arguments is None or arguments == "":
            params = {}
            raw_arguments = "{}"
        elif isinstance(arguments, str):
            raw_arguments = arguments
            try:
                loaded = json.loads(arguments)
            except json.JSONDecodeError as exc:
                parse_error = f"工具参数 JSON 解析失败：{exc}"
            else:
                if isinstance(loaded, dict):
                    params = loaded
                else:
                    parse_error = "工具参数必须是 JSON 对象"
        else:
            raw_arguments = json.dumps(arguments, ensure_ascii=False)
            parse_error = "工具参数格式无法识别"

        parsed.append(
            {
                "id": str(call_id),
                "name": str(name or ""),
                "params": params,
                "raw_arguments": raw_arguments,
                "parse_error": parse_error,
            }
        )
    return parsed


# ---------------------------------------------------------------------------
# 工具执行（统一入口）
# ---------------------------------------------------------------------------
def _summarize_params(params: dict[str, Any]) -> str:
    text = repr(params)
    if len(text) > _PARAM_LOG_LIMIT:
        return text[:_PARAM_LOG_LIMIT] + "...(截断)"
    return text


def _execute_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """统一工具执行入口：按注册表取 handler，异常转为工具错误结构。

    返回固定结构 ``{"ok": bool, "data": dict, "message": str}``。
    未知工具、未注册 handler、handler 异常、返回结构异常都不向上抛出。
    """
    if not isinstance(params, dict):
        return {"ok": False, "data": {}, "message": "工具参数格式错误，应为对象"}

    started = time.perf_counter()
    logger.info("工具执行开始 name=%s params=%s", name, _summarize_params(params))
    handler = _resolve_handler(name)
    if handler is None:
        logger.warning(
            "未知或未注册的工具：%s duration=%.3fs",
            name,
            time.perf_counter() - started,
        )
        result: dict[str, Any] = {"ok": False, "data": {}, "message": f"未知工具：{name}"}
        _notify_tool("tool_end", name, {"result": result})
        return result

    _notify_tool("tool_start", name, {"params": params})
    try:
        result = handler(params)
    except Exception as exc:  # 工具内部异常不得中断主循环
        logger.error(
            "工具执行异常 name=%s duration=%.3fs：%s",
            name,
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        result = {"ok": False, "data": {}, "message": f"工具执行失败：{exc}"}
        _notify_tool("tool_end", name, {"result": result})
        return result

    elapsed = time.perf_counter() - started
    if not isinstance(result, dict) or "ok" not in result:
        logger.error("工具返回结构异常 name=%s duration=%.3fs：%r", name, elapsed, result)
        result = {"ok": False, "data": {}, "message": "工具返回结构异常"}

    logger.info("工具执行完成 name=%s ok=%s duration=%.3fs", name, result.get("ok"), elapsed)
    _notify_tool("tool_end", name, {"result": result})
    return result


def _notify_tool(event: str, name: str, payload: dict[str, Any]) -> None:
    """向观察者广播工具事件；观察者异常不影响主流程。"""
    observer = _TOOL_OBSERVER
    if observer is None:
        return
    try:
        observer(event, {"name": name, **payload})
    except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断内核
        logger.warning("工具事件回调异常：%s", exc)

# ---------------------------------------------------------------------------
# LangGraph 节点
# ---------------------------------------------------------------------------
def load_state(state: AgentState) -> dict[str, Any]:
    """加载偏好、待办、最近历史，组装初始状态。

    ``history`` 允许由调用方覆盖（CLI 的 ``/clear`` 用会话内消息替换文件历史）；
    未覆盖时按配置从 ``data/history.json`` 读取最近若干条。
    """
    settings = config.get_settings()
    preferences = memory.load_preferences()
    todos = memory.load_todos()
    override = state.get("history")
    if isinstance(override, list):
        history: list[dict[str, Any]] = override
    else:
        history = memory.load_history(settings.history_limit)
    logger.info(
        "状态已加载：待办 %d 条，历史 %d 条，称呼=%s",
        len(todos),
        len(history),
        preferences.get("name"),
    )
    return {
        "messages": [],
        "preferences": preferences,
        "todos": todos,
        "history": history,
        "active_model": _active_model(),
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
        "reply": "",
    }


def model_node(state: AgentState) -> dict[str, Any]:
    """组装消息并调用模型，决定直接回复还是执行模型请求的工具。

    - 无 ``tool_calls``：取 ``content`` 作为最终回复。
    - 有 ``tool_calls`` 且未超过 ``TOOL_CALL_LIMIT``：放入 ``pending_tool_calls``。
    - 已有工具结果：按协议追加 tool 消息后再次调用模型，最多进行到调用上限。
    """
    messages = _build_messages(state)
    tool_results = state.get("tool_results") or []
    settings = config.get_settings()
    limit = max(0, settings.tool_call_limit)
    schemas = _tool_schemas()

    if tool_results:
        call_messages = messages + _tool_results_to_messages(tool_results)
    else:
        call_messages = messages

    message = _call_model(call_messages, schemas, _resolve_model(state))
    new_calls = _parse_tool_calls(message)

    if new_calls:
        if limit > 0 and len(tool_results) < limit:
            logger.info(
                "模型请求调用工具：%d 个（已执行 %d/%d）",
                len(new_calls),
                len(tool_results),
                limit,
            )
            return {"pending_tool_calls": new_calls, "messages": call_messages}
        logger.warning("单轮工具调用达到上限 %d，忽略后续工具调用", limit)
        reply = _extract_content(
            message, fallback="已达到单轮工具调用上限，未能继续执行工具。"
        )
    else:
        reply = _extract_content(
            message,
            fallback="工具已执行，但未能生成回复。" if tool_results else "模型未返回内容。",
        )

    return {
        "reply": reply,
        "messages": call_messages + [{"role": "assistant", "content": reply}],
    }


def tool_node(state: AgentState) -> dict[str, Any]:
    """执行待处理工具调用，把结果写入状态，供下一轮模型生成回复。

    未知工具名、参数 JSON 解析失败、handler 异常均转为 ``ok: false`` 的工具结果；
    单轮执行次数受 ``TOOL_CALL_LIMIT`` 限制。
    """
    pending = state.get("pending_tool_calls") or []
    results: list[dict[str, Any]] = list(state.get("tool_results") or [])
    settings = config.get_settings()
    limit = max(0, settings.tool_call_limit)
    error = state.get("error")

    for call in pending:
        if not isinstance(call, dict):
            logger.warning("非法的工具调用项，已跳过：%r", call)
            continue
        if len(results) >= limit:
            logger.warning("单轮工具调用达到上限 %d，停止继续调用", limit)
            break

        name = str(call.get("name") or "")
        params = call.get("params") or {}

        if call.get("parse_error"):
            logger.warning("工具参数无效 name=%s：%s", name, call["parse_error"])
            result = {"ok": False, "data": {}, "message": call["parse_error"]}
        elif not name:
            result = {"ok": False, "data": {}, "message": "工具名缺失"}
        else:
            result = _execute_tool(name, params)

        results.append(
            {
                "id": call.get("id"),
                "tool": name,
                "params": params,
                "raw_arguments": call.get("raw_arguments"),
                "result": result,
            }
        )
        if not result.get("ok") and not error:
            error = result.get("message") or "工具执行失败"

    return {
        "pending_tool_calls": [],
        "tool_results": results,
        "error": error,
    }


def reply_node(state: AgentState) -> dict[str, Any]:
    """确定最终回复并写入对话历史；顺带处理称呼设定。"""
    user_input = state.get("user_input") or ""
    reply = state.get("reply") or ""
    if not reply:
        reply = state.get("error") or "抱歉，这一轮没有得到有效回复，请再试一次。"

    try:
        memory.append_history({"role": "user", "content": user_input})
        memory.append_history({"role": "assistant", "content": reply})
    except Exception as exc:  # append_history 内部已兜底，这里再保险一层
        logger.error("写入对话历史失败：%s", exc, exc_info=True)

    _maybe_update_preferences(user_input)

    logger.info("本轮回复完成，长度=%d", len(reply))
    return {"reply": reply}


def _maybe_update_preferences(user_input: str) -> None:
    """识别“叫我XX”类设定并持久化称呼偏好。"""
    match = _NICKNAME_PATTERN.search(user_input or "")
    if not match:
        return
    nickname = match.group(1).strip()
    if not nickname:
        return
    preferences = memory.load_preferences()
    if preferences.get("name") == nickname:
        return
    preferences["name"] = nickname
    memory.save_preferences(preferences)
    logger.info("已更新用户称呼为：%s", nickname)


# ---------------------------------------------------------------------------
# 图构建与对外入口
# ---------------------------------------------------------------------------
def _route_after_model(state: AgentState) -> str:
    """模型节点之后：有待执行工具则进工具节点，否则进入回复节点。"""
    if state.get("pending_tool_calls"):
        return "tool_node"
    return "reply_node"


def build_graph() -> Any:
    """构建并编译 LangGraph 状态图。"""
    builder = StateGraph(AgentState)
    builder.add_node("load_state", load_state)
    builder.add_node("model_node", model_node)
    builder.add_node("tool_node", tool_node)
    builder.add_node("reply_node", reply_node)

    builder.set_entry_point("load_state")
    builder.add_edge("load_state", "model_node")
    builder.add_conditional_edges(
        "model_node",
        _route_after_model,
        {"tool_node": "tool_node", "reply_node": "reply_node"},
    )
    builder.add_edge("tool_node", "model_node")
    builder.add_edge("reply_node", END)
    return builder.compile()


_GRAPH: Any | None = None


def get_graph() -> Any:
    """懒加载并缓存编译后的图（进程内复用）。"""
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


def _active_model() -> str:
    """当前会话模型（仅进程内）；未设置返回空串。

    ``/model`` 通过 ``provider.set_active_model`` 写入，本函数只读取。
    """
    try:
        return provider.get_active_model() or ""
    except Exception as exc:  # noqa: BLE001 - 读取失败按未设置处理
        logger.warning("读取会话模型失败：%s", exc)
        return ""


def run_agent(user_input: str, history: list[dict[str, Any]] | None = None) -> str:
    """内核对外唯一入口：处理一轮用户输入，返回最终回复文本。

    参数：
        user_input 为本轮用户输入。
        history 为可选的会话上下文覆盖（CLI 的 ``/clear`` 用会话内消息替换文件历史）；
            为 None 时按配置从 ``data/history.json`` 读取最近若干条。
    """
    graph = get_graph()
    initial: AgentState = {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }
    if history is not None:
        initial["history"] = history
    result = graph.invoke(initial)
    return result.get("reply") or ""