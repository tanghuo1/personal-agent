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

W2-B：thinking / reasoning 透传。
- 回调注册表（``on_chunk`` / ``on_first_content`` / ``on_tool_state`` /
  ``on_reasoning``）原样注入 state，经 :func:`agent.llm.normalize_callbacks`
  统一后交给 llm；graph 不解析、不缓存、不改写推理文本。
- 注册表向后兼容：旧的对象（没有 ``on_reasoning``）照常工作，不报错。
- 工具轮之后的下一轮模型请求用同一份注册表，推理回调同样继续生效。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import threading
import time
import uuid
from typing import Any, Callable

from langgraph.graph import END, StateGraph  # pyright: ignore[reportMissingImports]

from . import config, context_audit, file_history, llm, memory, project_rules, provider
from .state import AgentState

logger = logging.getLogger(__name__)


class _GraphState(AgentState, total=False):
    """图内状态：在 AgentState 基础上补一个压缩摘要通道。

    LangGraph 只保留声明过的通道；``history_summary`` 不能只在 load_state 的
    返回值里出现，否则进入 model_node 前会被丢掉。
    """

    history_summary: str | None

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

from .graph_prompt import *  # noqa: F401,F403
from .graph_prompt import (  # noqa: F401
    _EMPTY_REPLY_ERROR,
    _EMPTY_REPLY_FALLBACKS,
    _EMPTY_REPLY_HINT,
    _EMPTY_REPLY_RETRY_PROMPT,
    _PERMISSION_MODE_PROMPTS,
    _PLAN_MODE_PROMPT,
    _PROVIDER_PLACEHOLDER_PATTERNS,
    _RESEARCH_CITATION_PROMPT,
    _build_messages,
    _build_system_prompt,
    _completed_steps,
    _expression_rules,
    _extract_content,
    _is_empty_reply,
    _is_plan_mode,
    _last_user_query,
    _normalize_mode,
    _permission_prompt,
    _persona_paragraph,
    _tool_results_to_messages,
    _with_empty_reply_retry_prompt,
)
from .graph_tools import *  # noqa: F401,F403
from .graph_tools import (  # noqa: F401
    _REGISTRY_AVAILABLE,
    _PARAM_LOG_LIMIT,
    _approve_tool_call,
    _call_model,
    _check_permission,
    _execute_tool,
    _force_approval_names,
    _forced_reapproval_denial,
    _get_field,
    _harden_handler_failure,
    _notify_tool,
    _notify_tool_state,
    _parse_tool_calls,
    _permission_unavailable,
    _resolve_handler,
    _resolve_model,
    _state_callbacks,
    _summarize_params,
    _tool_is_mutating,
    _tool_schemas,
    _validate_tool_params,
)
from .graph_nodes import *  # noqa: F401,F403
from .graph_nodes import (  # noqa: F401
    _BUDGET_SUMMARY_PROMPT,
    _budget_exhausted_summary,
    _budget_fallback_text,
    _build_pending_progress,
)

# 昵称设定识别（规格 CLI v2 P2-7）。
# 只在明确的称呼语境下更新；“弱匹配”（单独出现“叫我”）不覆盖已有偏好。
#
# 昵称主体：不含空白与常见标点的连续字符，最长 20 个字符。
_NICKNAME_BODY = r"[^\s，。,\.！!？?、；;：:]{1,20}"
# 句首或标点之后：用于给“我叫”“叫我 X 就行”这类短语境加边界，
# 避免在“你叫我别生气”这类句子里误触发。
_CLAUSE_START = r"(?:^|[，。！？；、\n])"

# 句首的“我叫 X”：最容易被命令句误触发（“我叫你把这个文件读一下”）。
_SELF_NAME_PATTERN = re.compile(
    rf"{_CLAUSE_START}\s*我(?:的名字)?叫\s*({_NICKNAME_BODY})"
)

# 明确称呼语境：命中即允许覆盖已有称呼。
_EXPLICIT_NICKNAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    # “以后叫我 X”“以后称呼我为 X”
    re.compile(rf"以后(?:你)?(?:叫我|称呼我(?:为)?)\s*({_NICKNAME_BODY})"),
    # “称呼我为 X”
    re.compile(rf"称呼我为\s*({_NICKNAME_BODY})"),
    # “你可以叫我 X”
    re.compile(rf"你可以叫我\s*({_NICKNAME_BODY})"),
    # “我的名字是 X”“我的名字叫 X”
    re.compile(rf"我的名字(?:是|叫)\s*({_NICKNAME_BODY})"),
    # 句首的“我叫 X”
    _SELF_NAME_PATTERN,
    # 句首的“叫我 X 就行”
    re.compile(rf"{_CLAUSE_START}\s*叫我\s*({_NICKNAME_BODY}?)\s*就行"),
)

# 弱匹配：单独出现的“叫我 X”；不覆盖已有称呼偏好。
_WEAK_NICKNAME_PATTERN = re.compile(rf"{_CLAUSE_START}\s*叫我\s*({_NICKNAME_BODY})")

# 明显不是称呼的短语，避免“叫我看看文件”这类误触发。
_NOT_A_NICKNAME = {
    "看看", "看一下", "看", "想", "想想", "知道", "明白", "来", "去", "做",
    "说", "听", "问", "提醒", "注意", "帮忙", "帮我", "辛苦", "谢谢",
    "别生气", "别急", "放心", "好好", "别", "快", "慢",
}

# 昵称开头不允许是代词、请求或处置类字：这些几乎都是句子的后续成分，
# 而不是称呼（“我叫你把这个文件读一下”“我叫你帮我看看”）。
_NOT_A_NICKNAME_PREFIXES = (
    "你", "我", "他", "她", "它", "请", "帮", "把", "给", "让", "别", "快", "慢",
)

# “我叫”后紧跟这些动词时是命令句（“我叫读一下这个文件”），不是称呼设定。
_COMMAND_VERB_PREFIXES = (
    "打", "读", "看", "做", "弄", "查", "找", "写", "改", "删", "跑", "试", "帮",
    "给", "拿", "放", "发", "开", "关", "装", "下", "上", "来", "去",
)

# 昵称末尾的语气助词，剥掉后再判断是否像称呼。
_NICKNAME_TRAILERS = "吧呀啊哦噢啦了呢嘛嘞"

# 单次日志中工具参数的最大展示长度，避免日志过长。
_PARAM_LOG_LIMIT = 200




def _clean_nickname(raw: str) -> str:
    """清理昵称候选：去掉首尾空白与句末语气助词。"""
    nickname = (raw or "").strip().strip("'\"“”‘’")
    while nickname and nickname[-1] in _NICKNAME_TRAILERS:
        nickname = nickname[:-1]
    return nickname.strip()


def _looks_like_nickname(nickname: str) -> bool:
    """判断候选是否像称呼：排除已知非称呼短语与代词/命令开头的片段。"""
    if not nickname or nickname in _NOT_A_NICKNAME:
        return False
    return not nickname.startswith(_NOT_A_NICKNAME_PREFIXES)


def _extract_nickname(user_input: str) -> tuple[str, bool]:
    """从用户输入中提取称呼设定。

    返回 ``(昵称, 是否为明确称呼语境)``；未识别到时返回 ``("", False)``。

    规格 CLI v2 P2-7：
    - 明确语境（“以后叫我 X”“称呼我为 X”“我的名字是 X”“我叫 X”“叫我 X 就行”）
      才允许覆盖已有称呼；
    - 弱匹配（单独出现“叫我 X”）只在没有既有称呼偏好时才生效。

    误触发防护：昵称不能以代词/请求/处置字开头（“我叫你把这个文件读一下”
    里的“你”），且“我叫”后紧跟动词短语（“我叫读一下…”）按命令句处理。
    """
    text = user_input or ""

    for pattern in _EXPLICIT_NICKNAME_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        nickname = _clean_nickname(match.group(1))
        if not _looks_like_nickname(nickname):
            continue
        if pattern is _SELF_NAME_PATTERN and nickname.startswith(
            _COMMAND_VERB_PREFIXES
        ):
            continue
        return nickname, True

    weak = _WEAK_NICKNAME_PATTERN.search(text)
    if weak:
        nickname = _clean_nickname(weak.group(1))
        if _looks_like_nickname(nickname):
            return nickname, False

    return "", False


def _maybe_update_preferences(user_input: str) -> str | None:
    """识别“叫我XX”类设定并持久化称呼偏好。

    只有明确称呼语境才覆盖已有偏好；弱匹配在没有既有称呼时才生效。
    返回实际写入的称呼；没有更新时返回 ``None``（供回复层告知用户）。
    """
    nickname, is_explicit = _extract_nickname(user_input)
    if not nickname:
        return None

    preferences = memory.load_preferences()
    current = str(preferences.get("name") or "").strip()
    if current == nickname:
        return None
    if not is_explicit and current:
        # 弱匹配不覆盖已有称呼偏好。
        logger.info("弱匹配称呼“%s”，已有称呼“%s”保持不变", nickname, current)
        return None

    preferences["name"] = nickname
    memory.save_preferences(preferences)
    logger.info("已更新用户称呼为：%s", nickname)
    return nickname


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
    builder = StateGraph(_GraphState)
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

# 阶段 II：MCP 工具在首轮对话前挂载一次。
# 标记位保证「首次调用前只挂一次」，且挂载失败静默降级（不影响纯对话）。
_MCP_REGISTERED = False


def _ensure_mcp_registered_once() -> None:
    """首次调用前把 MCP 工具注册进工具注册表（失败静默降级）。

    具体动作由 :func:`agent.mcp_bridge.ensure_mcp_registered` 完成，
    本身幂等；这里再加一层进程级标记，避免每轮对话都去尝试连接。
    """
    global _MCP_REGISTERED
    if _MCP_REGISTERED:
        return
    _MCP_REGISTERED = True
    try:
        from . import mcp_bridge

        mcp_bridge.ensure_mcp_registered()
    except Exception as exc:  # noqa: BLE001 - MCP 不可用不得影响主会话
        logger.warning("MCP 工具注册失败（已忽略）：%s", exc)


def get_graph() -> Any:
    """懒加载并缓存编译后的图（进程内复用）。"""
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


def _active_model(state: AgentState | None = None) -> str:
    """当前会话模型（仅进程内）；未设置返回空串。

    显式上下文优先（daemon 并发隔离）；``/model`` 走进程级
    ``provider.set_active_model``，本函数只读取。
    """
    if state is not None:
        context = state.get("context")
        model = getattr(context, "model", None)
        if isinstance(model, str) and model.strip():
            return model.strip()
    try:
        return provider.get_active_model() or ""
    except Exception as exc:  # noqa: BLE001 - 读取失败按未设置处理
        logger.warning("读取会话模型失败：%s", exc)
        return ""


def run_agent(
    user_input: str,
    history: list[dict[str, Any]] | None = None,
    callbacks: Any | None = None,
    stream: bool | None = None,
    *,
    mode: str | None = None,
    allowed_tools: list[str] | None = None,
    persist_history: bool = True,
    context: Any | None = None,
    tool_observer: Callable[[str, dict[str, Any]], None] | None = None,
    approval_handler: Callable[[str, dict[str, Any], dict[str, Any]], str] | None = None,
    budget_observer: Callable[[dict[str, Any]], None] | None = None,
    tainted: bool = False,
    taint_observer: Callable[[bool], None] | None = None,
    taint_sources: list[dict[str, str]] | None = None,
    taint_sources_observer: Callable[[list[dict[str, str]]], None] | None = None,
    force_approval_tools: list[str] | None = None,
) -> str:
    """内核对外唯一入口：处理一轮用户输入，返回最终回复文本。

    参数：
        user_input 为本轮用户输入。
        history 为可选的会话上下文覆盖（CLI 的 ``/clear`` 用会话内消息替换文件历史）；
            为 None 时按配置从 ``data/history.json`` 读取最近若干条。
        callbacks 为可选的流式回调注册表（``on_chunk`` / ``on_first_content`` /
            ``on_tool_state`` / ``on_reasoning``）；通过 graph state 注入，
            不直接传给 llm。注册表向后兼容：没有 ``on_reasoning`` 的旧对象
            照常工作。
        stream 为是否走流式；为 None 时“有回调注册表则流式”，
            否则保持原有非流式行为。
        mode 为会话模式（``normal`` / ``plan``）；计划模式下系统提示追加规划约束、
            mutating 工具 schema 不下发且调用被拒。
        allowed_tools 为工具白名单（仅这些工具对本轮模型可见且可调用）；
            子代理的只读工具子集走这个参数。
        persist_history 为 False 时不写 ``data/history.json``、不更新称呼偏好，
            且默认不读历史（子代理的独立对话）。
        context 为可选的 :class:`agent.context.TurnContext`：显式提供本轮模型、
            历史文件与权限模式；``None`` 时沿用进程级全局行为（CLI）。
        tool_observer 为本轮工具事件观察者；``None`` 时沿用
            :func:`set_tool_observer` 的全局观察者（CLI）。
        approval_handler 为阻塞式审批回调：``handler(name, params, denial)``
            返回 ``allow_once`` / ``deny``；``allow_always`` 仅为协议兼容而接受，
            会降级为一次授权（不产生持久 grant）。仅在权限闸门返回
            ``needs_confirmation`` 时调用。``None`` 表示没有真实审批来源，
            ask 模式的 mutating 调用一律维持拒绝（绝不自动放行）。
        budget_observer 为本轮工具预算观察者（B06）：图运行结束后调用一次，
            参数为 ``{"limit": int, "used": int, "exhausted": bool}``；
            ``exhausted`` 为 True 表示因 ``TOOL_CALL_LIMIT`` 丢弃了工具调用。
            daemon 据此把轮次结束状态标成 ``paused_budget``。
        tainted 为初始 tainted 状态（R1：子代理继承父会话使用；普通一轮为 False）。
            用户消息里含 ``<untrusted`` 块时（R14 起草回复把邮件整封放进用户
            消息）本轮初值为 True（A5）。
        taint_observer 为本轮污染状态观察者（A5）：图运行结束后调用一次，
            参数为本轮最终的 tainted（bool）；daemon 据此让同一任务的续跑轮
            继承污染状态。
        taint_sources 为初始污染来源（C2，续跑/断点续做时继承）；本轮读到的
            新来源去重追加，最多保留 10 条。
        taint_sources_observer 为本轮污染来源观察者（C2）：图运行结束后调用
            一次，参数为来源列表 ``[{"tool", "source"}]``。
        force_approval_tools 为 F7 续做时必须重新审批的工具名列表（崩溃恢复
            断点里未返回的高危工具）；非空时这些工具即使 auto 模式也必须经过
            ``approval_handler``。
    """
    # 阶段 II：首次调用前把 MCP 工具挂进注册表（幂等，失败静默降级）。
    # 子代理（allowed_tools 非 None）不触发 MCP 注册，避免多一层网络等待。
    if allowed_tools is None:
        _ensure_mcp_registered_once()
    graph = get_graph()
    if stream is None:
        stream = callbacks is not None
    scope_sid, _scope_tid = file_history.current_scope()
    run_session_id = (
        getattr(context, "session_id", None) or scope_sid or "default"
    )
    run_turn_id = (
        getattr(context, "turn_id", None)
        or f"turn-{uuid.uuid4().hex[:16]}"
    )
    initial_tainted = bool(tainted) or "<untrusted" in (user_input or "").lower()
    initial_sources = [
        {"tool": str(item.get("tool") or ""), "source": str(item.get("source") or "")}
        for item in (taint_sources or [])
        if isinstance(item, dict) and item.get("source")
    ][-10:]
    initial: AgentState = {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
        "callbacks": callbacks,
        "stream": bool(stream),
        "mode": _normalize_mode(mode),
        "allowed_tools": list(allowed_tools) if allowed_tools is not None else None,
        "persist_history": bool(persist_history),
        "context": context,
        "run_session_id": str(run_session_id),
        "run_turn_id": str(run_turn_id),
        "tool_observer": tool_observer,
        "approval_handler": approval_handler,
        "budget_exhausted": False,
        "tainted": initial_tainted,
        "taint_sources": initial_sources,
        "force_approval_tools": list(force_approval_tools or []),
    }
    if history is not None:
        initial["history"] = history
    elif not persist_history:
        # 子代理独立对话：不读主会话历史，也不让历史文件泄露进来。
        initial["history"] = []
    limit = max(0, config.get_settings().tool_call_limit)
    # 一次工具调用要走 model→tool 两个节点；默认 recursion_limit 25 会在
    # 第 12 次调用附近提前报错，反而看不到 paused_budget。按预算放宽，
    # 预算本身仍是硬边界。
    _LAST_EMPTY_REPLY.set(None)
    result = graph.invoke(
        initial, config={"recursion_limit": max(25, 2 * limit + 10)}
    )
    _LAST_PENDING_PROGRESS.set(result.get("pending_progress") or None)
    if result.get("error") == _EMPTY_REPLY_ERROR:
        # 空回复终态：把真实完成步骤与可重试提示交给调用方（daemon 写 turn.end）。
        _LAST_EMPTY_REPLY.set(
            {
                "completed_steps": _completed_steps(
                    result.get("tool_results") or []
                ),
                "hint": _EMPTY_REPLY_HINT,
            }
        )
    if budget_observer is not None:
        try:
            budget_observer(
                {
                    "limit": limit,
                    "used": len(result.get("tool_results") or []),
                    "exhausted": bool(result.get("budget_exhausted")),
                    # P0-2：预算耗尽时的结构化进度，daemon 写入 turn.end.pending。
                    "pending": result.get("pending_progress") or None,
                }
            )
        except Exception as exc:  # noqa: BLE001 - 观察者异常不得吞掉本轮回复
            logger.warning("工具预算观察者异常（已忽略）：%s", exc)
    if taint_observer is not None:
        try:
            taint_observer(bool(result.get("tainted", initial_tainted)))
        except Exception as exc:  # noqa: BLE001 - 观察者异常不得吞掉本轮回复
            logger.warning("污染状态观察者异常（已忽略）：%s", exc)
    if taint_sources_observer is not None:
        try:
            final_sources = result.get("taint_sources")
            if not isinstance(final_sources, list):
                final_sources = initial_sources
            taint_sources_observer(
                [
                    {"tool": str(item.get("tool") or ""), "source": str(item.get("source") or "")}
                    for item in final_sources
                    if isinstance(item, dict) and item.get("source")
                ]
            )
        except Exception as exc:  # noqa: BLE001 - 观察者异常不得吞掉本轮回复
            logger.warning("污染来源观察者异常（已忽略）：%s", exc)
    # 阶段 C′ M1：图走到终态后尝试一次长期事实提炼（失败静默，不阻塞回复）。
    _autoextract_facts_after_turn(result, persist_history=persist_history)
    return result.get("reply") or ""


def _turn_messages(result: dict[str, Any]) -> list[dict[str, Any]]:
    """从图结果中截出本轮新增消息（去掉系统提示与本次读取的历史）。

    ``model_node`` 写入的 ``messages`` 形如::

        [system, (压缩摘要 system), *history, user, (assistant tool_calls, tool)*,
         assistant]

    这里按角色过滤掉 system，再按历史条数丢弃前缀，只留下本轮消息，
    供事实提炼统计新增消息数。
    """
    messages = result.get("messages") or []
    history = result.get("history") or []
    turn = [
        message
        for message in messages
        if isinstance(message, dict) and message.get("role") != "system"
    ]
    if history:
        turn = turn[len(history):]
    return turn


def _autoextract_facts_after_turn(
    result: dict[str, Any], *, persist_history: bool
) -> None:
    """一轮对话结束后触发事实提炼（阶段 C′ M1）。

    子代理等隔离对话（``persist_history=False``）不提炼；提炼失败已在
    :func:`agent.memory.maybe_extract_facts` 内部静默，这里再兜一层，
    确保任何异常都不会影响本轮回复。
    """
    if not persist_history:
        return
    # 在主线程取快照：提炼线程里不能再读 result（调用方可能已释放）。
    turn_messages = _turn_messages(result)
    model = _resolve_model(result)

    def _worker() -> None:
        try:
            # 阶段 C′ M6：把工作区规则与用户规则一并交给提炼，避免重复写成
            # 事实。规则读取失败不影响提炼（按无规则处理）。
            try:
                rules_block = project_rules.all_rules_prompt_block()
            except Exception as exc:  # noqa: BLE001 - 规则读取失败按无规则处理
                logger.warning("读取工作区规则失败（按无规则提炼）：%s", exc)
                rules_block = ""
            memory.maybe_extract_facts(
                turn_messages, model=model, rules_block=rules_block or None
            )
        except Exception as exc:  # noqa: BLE001 - 提炼异常不得影响主对话
            logger.warning("事实自动提炼失败（已忽略）：%s", exc, exc_info=True)

    # 后台线程：提炼要多发一次 LLM 请求，绝不能阻塞本轮回复（阶段 C′ M1）。
    # daemon=True 保证进程退出时不挂住；失败静默在 _worker 内。
    threading.Thread(
        target=_worker, name="memory-autoextract", daemon=True
    ).start()


def get_last_pending_progress() -> dict[str, Any] | None:
    """返回最近一轮预算耗尽时记录的 pending 进度（无则 None）。

    供 CLI 等非 daemon 调用方读取；daemon 走 ``budget_observer`` 的实时通道，
    不依赖本函数。
    """
    return _LAST_PENDING_PROGRESS.get()


# 最近一轮的 pending 进度（进程内，供 CLI 展示「继续」提示）。
_LAST_PENDING_PROGRESS: "contextvars.ContextVar[dict[str, Any] | None]" = (
    contextvars.ContextVar("last_pending_progress", default=None)
)


def get_last_empty_reply() -> dict[str, Any] | None:
    """返回最近一轮空回复终态的结构化信息（无则 None）。

    形状为 ``{"completed_steps": [...], "hint": "模型未输出内容，可重试"}``；
    daemon 在 ``run_agent`` 返回后读取，用于 ``turn.end.data`` 与
    ``status=empty_reply``。
    """
    return _LAST_EMPTY_REPLY.get()


def pop_last_empty_reply() -> dict[str, Any] | None:
    """取出并清空最近一轮的空回复信息（每个 turn 只消费一次）。

    daemon 每个 turn 读一次；清空可避免 ``run_agent`` 被替换（测试/嵌入）
    时读取到上一轮残留的状态。
    """
    value = _LAST_EMPTY_REPLY.get()
    _LAST_EMPTY_REPLY.set(None)
    return value


# 最近一轮的空回复信息（按线程/上下文隔离，daemon 并发会话互不串）。
_LAST_EMPTY_REPLY: "contextvars.ContextVar[dict[str, Any] | None]" = (
    contextvars.ContextVar("last_empty_reply", default=None)
)