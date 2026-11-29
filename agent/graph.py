"""LangGraph Agent 内核（规格 3.1.5，阶段 1）。

图结构：
    load_state → model_node ──(条件)──> tool_node → model_node
                          └──────────> reply_node → END

设计说明：
- 阶段 1 允许保留关键词路由作为过渡；工具调用统一经过 :func:`_execute_tool`，
  阶段 2 只需把该函数替换为工具注册表查找即可，无需改动节点逻辑。
- 模型调用统一走 :func:`agent.llm.chat`，已支持 ``tools`` / ``tool_choice``。
- 工具执行使用延迟导入：``tools/`` 由其他协作者并行开发，缺失时降级为工具错误。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from langgraph.graph import END, StateGraph

from . import config, llm, memory
from .state import AgentState

logger = logging.getLogger(__name__)

# 阶段 1 的关键词过渡路由；阶段 2 由 function calling 取代。
_SUMMARIZE_KEYWORDS = ("汇总", "总结", "归纳", "整理要点")
_NOTE_KEYWORDS = ("记一下", "记录", "保存", "待办", "提醒我")

# 昵称设定识别（“叫我XX”“以后叫我XX”“称呼我为XX”）。
_NICKNAME_PATTERN = re.compile(
    r"(?:以后叫我|称呼我为|叫我|你可以叫我)\s*([^\s，。,\.！!？?、]{1,20})"
)

# 单次日志中工具参数的最大展示长度，避免日志过长。
_PARAM_LOG_LIMIT = 200


# ---------------------------------------------------------------------------
# 消息与提示词组装
# ---------------------------------------------------------------------------
def _build_system_prompt(preferences: dict[str, Any], todos: list[dict[str, Any]]) -> str:
    """组装系统提示：助理定位 + 称呼 + 语气 + 待办摘要 + 额外偏好。"""
    name = preferences.get("name") or "你"
    tone = preferences.get("tone") or "简洁直接，像私人助理一样回应"
    lines = [
        "你是一个完全属于用户本人的私人 AI 助理，兼顾工作协助与日常聊天陪伴。",
        f"用户的称呼是「{name}」，可以自然地用这个称呼回应。",
        f"回复风格要求：{tone}。",
        "回答使用简体中文，信息准确、可执行；不确定时如实说明。",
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


def _tool_results_to_message(tool_results: list[dict[str, Any]]) -> dict[str, Any]:
    """把工具结果整理成一条消息，供模型据此生成自然语言回复（阶段 1）。"""
    lines = ["以下是本轮工具执行结果，请据此用自然语言回复用户："]
    for item in tool_results:
        result = item.get("result") or {}
        if result.get("ok"):
            lines.append(
                f"- 工具 {item.get('tool')} 成功：{result.get('message', '')} "
                f"数据：{result.get('data')}"
            )
        else:
            lines.append(
                f"- 工具 {item.get('tool')} 失败：{result.get('message', '')}"
            )
    return {"role": "user", "content": "\n".join(lines)}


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
# 关键词过渡路由（阶段 2 删除）
# ---------------------------------------------------------------------------
def _split_items(text: str) -> list[str]:
    """把用户输入按换行/分句符拆成条目，供汇总工具使用。"""
    normalized = text
    for keyword in _SUMMARIZE_KEYWORDS:
        normalized = normalized.replace(keyword, "\n")
    parts = re.split(r"[\n；;。]+", normalized)
    items: list[str] = []
    for part in parts:
        cleaned = part.strip(" \t-—*•、,，:：")
        if cleaned:
            items.append(cleaned)
    return items


def _detect_intent(user_input: str) -> dict[str, Any] | None:
    """关键词识别工具意图；返回 ``{"name", "params"}`` 或 ``None``。"""
    text = (user_input or "").strip()
    if not text:
        return None
    if any(keyword in text for keyword in _SUMMARIZE_KEYWORDS):
        items = _split_items(text)
        return {"name": "summarize_items", "params": {"items": items}}
    if any(keyword in text for keyword in _NOTE_KEYWORDS):
        return {"name": "save_note", "params": {"text": text}}
    return None


# ---------------------------------------------------------------------------
# 工具执行（阶段 2 替换为注册表查找）
# ---------------------------------------------------------------------------
def _summarize_params(params: dict[str, Any]) -> str:
    text = repr(params)
    if len(text) > _PARAM_LOG_LIMIT:
        return text[:_PARAM_LOG_LIMIT] + "...(截断)"
    return text


def _execute_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """统一工具执行入口。

    返回固定结构 ``{"ok": bool, "data": dict, "message": str}``；
    未知工具、模块缺失、工具内部异常都转换为 ``ok=False`` 的结果，不向上抛出。
    """
    if not isinstance(params, dict):
        return {"ok": False, "data": {}, "message": "工具参数格式错误，应为对象"}

    logger.info("执行工具 name=%s params=%s", name, _summarize_params(params))
    try:
        if name == "summarize_items":
            from tools.summarize import summarize_items

            return summarize_items(params)
        if name == "save_note":
            from tools.notes import save_note

            return save_note(params)
        logger.warning("未知工具名：%s", name)
        return {"ok": False, "data": {}, "message": f"未知工具：{name}"}
    except ImportError as exc:
        logger.warning("工具模块尚未就绪（%s）：%s", name, exc)
        return {"ok": False, "data": {}, "message": "该工具暂不可用（模块未安装）"}
    except Exception as exc:  # 工具异常不得中断主循环
        logger.error("工具执行异常 name=%s：%s", name, exc, exc_info=True)
        return {"ok": False, "data": {}, "message": f"工具执行失败：{exc}"}


# ---------------------------------------------------------------------------
# LangGraph 节点
# ---------------------------------------------------------------------------
def load_state(state: AgentState) -> dict[str, Any]:
    """加载偏好、待办、最近历史，组装初始状态。"""
    settings = config.get_settings()
    preferences = memory.load_preferences()
    todos = memory.load_todos()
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
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
        "reply": "",
    }


def model_node(state: AgentState) -> dict[str, Any]:
    """组装消息并调用模型；决定直接回复还是先走工具。

    - 若已有工具结果：基于结果再次调用模型生成自然语言回复。
    - 否则先做关键词过渡路由；命中则把工具调用放入 ``pending_tool_calls``。
    - 未命中则直接调用模型得到回复。
    """
    messages = _build_messages(state)
    tool_results = state.get("tool_results") or []

    if tool_results:
        tool_message = _tool_results_to_message(tool_results)
        call_messages = messages + [tool_message]
        message = llm.chat(call_messages)
        reply = _extract_content(message, fallback="工具已执行，但未能生成回复。")
        logger.info("已基于工具结果生成回复")
        return {
            "reply": reply,
            "messages": messages + [tool_message, {"role": "assistant", "content": reply}],
        }

    intent = _detect_intent(state.get("user_input") or "")
    if intent:
        logger.info("关键词过渡路由命中工具：%s", intent.get("name"))
        return {"pending_tool_calls": [intent], "messages": messages}

    message = llm.chat(messages)
    reply = _extract_content(message)
    return {
        "reply": reply,
        "messages": messages + [{"role": "assistant", "content": reply}],
    }


def tool_node(state: AgentState) -> dict[str, Any]:
    """按工具名执行待处理工具调用，并把结果写入状态。

    单轮工具调用次数受 ``TOOL_CALL_LIMIT`` 限制，超出则停止继续调用。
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
        name = call.get("name") or ""
        params = call.get("params") or {}
        result = _execute_tool(str(name), params)
        results.append({"tool": name, "params": params, "result": result})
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


def run_agent(user_input: str) -> str:
    """内核对外唯一入口：处理一轮用户输入，返回最终回复文本。"""
    graph = get_graph()
    initial: AgentState = {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }
    result = graph.invoke(initial)
    return result.get("reply") or ""