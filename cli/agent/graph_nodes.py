"""Agent LangGraph 节点实现（由 :mod:`agent.graph` 集中 re-export）。"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from . import context_audit, file_history, memory, config
from .state import AgentState
from .graph_prompt import (
    _EMPTY_REPLY_ERROR,
    _EMPTY_REPLY_HINT,
    MODE_NORMAL,
    _build_messages,
    _completed_steps,
    _extract_content,
    _is_empty_reply,
    _normalize_mode,
    _tool_results_to_messages,
    _with_empty_reply_retry_prompt,
)
from .graph_tools import (
    _call_model,
    _notify_tool_state,
    _parse_tool_calls,
    _resolve_model,
    _state_callbacks,
    _tool_schemas,
)

logger = logging.getLogger("agent.graph")

MAX_TAINT_SOURCES = 10


def _untrusted_source_for(
    name: str, params: Any, result: Any
) -> str:
    """C2：为不可信工具结果推导来源标识（工具名之外的 source）。

    A8：registry 在包裹前把算好的来源放在不被包裹的 ``untrusted_source``
    字段里，这里直接使用；只有结果没有该字段时才回退到重算。
    """
    if isinstance(result, dict):
        direct = result.get("untrusted_source")
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
    try:
        from tools import external_files

        external_source = external_files.source_for_read_result(name, params, result)
        if external_source:
            return str(external_source)
    except Exception:  # noqa: BLE001 - 推导失败继续用通用 source
        pass
    try:
        from tools.untrusted import source_for_tool

        return str(
            source_for_tool(
                name,
                params if isinstance(params, dict) else {},
                result if isinstance(result, dict) else {},
            )
        )
    except Exception:  # noqa: BLE001 - 注册表/工具不可用时兜底
        return f"tool:{name}"


def _append_taint_source(
    sources: list[dict[str, str]], name: str, params: Any, result: Any
) -> list[dict[str, str]]:
    """追加一条来源（去重，保留最近 MAX_TAINT_SOURCES 条）。"""
    entry = {"tool": str(name), "source": _untrusted_source_for(name, params, result)}
    updated = [dict(item) for item in sources]
    if entry not in updated:
        updated.append(entry)
    return updated[-MAX_TAINT_SOURCES:]


def _graph_module():
    """返回 agent.graph 主模块，确保测试 monkeypatch 公开属性时生效。"""
    from . import graph as _graph

    return _graph


# ---------------------------------------------------------------------------
# LangGraph 节点
# ---------------------------------------------------------------------------
def load_state(state: AgentState) -> dict[str, Any]:
    """加载偏好、待办、最近历史，组装初始状态。

    ``history`` 允许由调用方覆盖（CLI 的 ``/clear`` 用会话内消息替换文件历史）；
    未覆盖时按配置从 ``data/history.json`` 读取最近若干条。
    ``mode`` / ``allowed_tools`` / ``persist_history`` 由 :func:`run_agent` 注入，
    这里原样带出以免在图中丢失（LangGraph 只保留声明过的通道）。
    """
    settings = config.get_settings()
    preferences = memory.load_preferences()
    todos = memory.load_todos()
    facts = memory.list_facts()
    context = state.get("context")
    history_file = getattr(context, "history_file", None)
    override = state.get("history")
    if isinstance(override, list):
        history: list[dict[str, Any]] = override
    else:
        history = memory.load_history(settings.history_limit, path=history_file)
    # P4-1：按 token 预算压缩；调用方覆盖的历史（/clear）同样走这里。
    # 兼容测试/嵌入方传入的旧 Settings 快照：缺字段时按关闭压缩处理。
    token_budget = int(getattr(settings, "history_token_budget", 0) or 0)
    keep_recent = int(getattr(settings, "history_keep_recent", 0) or 0)
    compaction = memory.compact_history(
        history,
        token_budget=token_budget,
        keep_recent=keep_recent,
    )
    history = compaction.entries
    logger.info(
        "上下文压缩：dropped=%d，tokens %d→%d，保留历史 %d 条",
        compaction.dropped,
        compaction.tokens_before,
        compaction.tokens_after,
        len(history),
    )
    if compaction.dropped:
        # daemon 进程没有配置文件日志（只有 uvicorn 的 logger），INFO 会丢失；
        # 真实发生压缩时补一条 WARNING，确保 stderr/shell.log 能看到压缩记录。
        logger.warning(
            "上下文压缩：dropped=%d，tokens %d→%d，保留历史 %d 条",
            compaction.dropped,
            compaction.tokens_before,
            compaction.tokens_after,
            len(history),
        )
    logger.info(
        "状态已加载：待办 %d 条，历史 %d 条，事实 %d 条，称呼=%s",
        len(todos),
        len(history),
        len(facts),
        preferences.get("name"),
    )
    return {
        "messages": [],
        "preferences": preferences,
        "todos": todos,
        "facts": facts,
        "history": history,
        "history_summary": compaction.summary,
        "active_model": _graph_module()._active_model(state),
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
        "reply": "",
        "tainted": bool(state.get("tainted", False)),
    }


# 预算耗尽收尾提示：要求模型用三句话交代进度，禁止再调工具。
_BUDGET_SUMMARY_PROMPT = (
    "本轮工具预算已用尽（limit={limit}，已执行 {used} 次）。禁止再调用任何工具。\n"
    "请用三句话回答，不要编造未发生的步骤：\n"
    "1) 已经完成了哪些步骤（只依据上面真实的工具结果）\n"
    "2) 目前卡在哪一步、为什么\n"
    "3) 用户说什么话可以让我接着做"
)


def _budget_exhausted_summary(
    call_messages: list[dict[str, Any]],
    state: AgentState,
    *,
    limit: int,
    used: int,
    callbacks: Any | None,
    stream: bool,
) -> tuple[str, dict[str, Any]]:
    """预算耗尽时生成可读收尾，并给出结构化的 ``pending`` 进度。

    参数：
        call_messages 为含真实工具结果的完整消息列表。
        state 为本轮状态（取工具结果以构造 pending）。
        limit / used 为本轮预算与已执行次数。
        callbacks / stream 透传给模型调用（保持流式一致）。
    返回：(收尾文本, pending 字典)。模型调用失败时回落到固定文案，
          pending 仍按真实工具轨迹构造，不编造。
    """
    from agent import config as _agent_config

    model = _resolve_model(state)
    summary_messages = list(call_messages) + [
        {
            "role": "user",
            "content": _BUDGET_SUMMARY_PROMPT.format(limit=limit, used=used),
        }
    ]
    try:
        message = _call_model(
            summary_messages,
            None,  # 不带工具：断掉继续动手的可能
            model,
            callbacks=callbacks,
            stream=stream,
        )
        summary = _extract_content(message, fallback="")
    except Exception as exc:  # noqa: BLE001 - 收尾失败不能吞掉本轮
        logger.warning("预算耗尽收尾调用失败：%s", exc)
        summary = ""

    pending = _build_pending_progress(state, limit=limit, used=used)
    if not summary.strip():
        summary = _budget_fallback_text(pending)
    _ = _agent_config  # 保留导入位置，便于后续按需扩展
    return summary.strip(), pending


def _budget_fallback_text(pending: dict[str, Any]) -> str:
    """模型收尾失败时的兜底话术：仍按真实轨迹说清三段。"""
    completed = pending.get("completed") or []
    blocked = pending.get("blockedAt") or "未知步骤"
    done_text = "、".join(completed[:5]) if completed else "（暂无已完成的工具步骤）"
    return (
        f"我这轮动手的次数用完了。已经完成：{done_text}；"
        f"卡在：{blocked}。说「继续」我就接着做。"
    )


def _build_pending_progress(
    state: AgentState, *, limit: int, used: int
) -> dict[str, Any]:
    """按真实工具结果构造 ``pending`` 进度（completed / blockedAt / resumable）。

    只依据实际执行过的工具结果，不推测模型意图；没有工具结果时三个字段
    仍然存在，便于客户端稳定渲染。
    """
    results = state.get("tool_results") or []
    pending_calls = state.get("pending_tool_calls") or []
    next_action = ""
    if isinstance(pending_calls, list) and pending_calls:
        first = pending_calls[0] if isinstance(pending_calls[0], dict) else {}
        next_action = str(first.get("name") or "").strip()

    completed: list[str] = []
    # 「尚未执行任何工具」只在确实没有任何工具结果时成立；已经执行过工具时
    # 改为指向下一步动作的说明，不能声称与事实不符的进度。
    if results:
        blocked_at = "预算用尽，等你确认下一步"
    else:
        blocked_at = "工具预算已用尽，尚未执行任何工具"
    for item in results:
        if not isinstance(item, dict):
            continue
        name = str(item.get("tool") or "")
        params = item.get("params") or {}
        result = item.get("result") or {}
        ok = bool(result.get("ok")) if isinstance(result, dict) else False
        target = ""
        if isinstance(params, dict):
            target = str(params.get("path") or params.get("command") or "")[:80]
        label = f"{name} {target}".strip()
        if ok:
            completed.append(label)
        else:
            blocked_at = f"{label}（执行失败）"
    if next_action:
        blocked_at = f"预算用尽，下一步想做 {next_action}，等你确认"
    return {
        "completed": completed,
        "blockedAt": blocked_at,
        "resumable": True,
        "limit": limit,
        "used": used,
    }


def model_node(state: _GraphState) -> dict[str, Any]:
    """组装消息并调用模型，决定直接回复还是执行模型请求的工具。

    - 无 ``tool_calls``：取 ``content`` 作为最终回复。
    - 有 ``tool_calls`` 且未超过 ``TOOL_CALL_LIMIT``：放入 ``pending_tool_calls``。
    - 已有工具结果：按协议追加 tool 消息后再次调用模型，最多进行到调用上限。

    流式：``state["callbacks"]`` 为回调注册表、``state["stream"]`` 为 True 时
    本次模型请求走流式；工具回调后的下一轮模型回复同样走流式（同一份 state），
    推理回调（``on_reasoning``）在下一轮同样生效。
    """
    messages = _build_messages(state)
    tool_results = state.get("tool_results") or []
    settings = config.get_settings()
    limit = max(0, settings.tool_call_limit)
    mode = _normalize_mode(state.get("mode"))
    schemas = _tool_schemas(mode=mode, allowed=state.get("allowed_tools"))

    if tool_results:
        call_messages = messages + _tool_results_to_messages(tool_results)
    else:
        call_messages = messages

    callbacks = _state_callbacks(state)
    if callbacks is not None:
        # 分类为字符数估算（context_audit.estimated=True），不冒充精确 tokenizer。
        callbacks.fire_context(context_audit.build_context_snapshot(call_messages, schemas))
    stream = bool(state.get("stream"))
    message = _call_model(
        call_messages,
        schemas,
        _resolve_model(state),
        callbacks=callbacks,
        stream=stream,
    )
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
        # P0-2：不要把中断的那句话当回复。再发一次「不带工具」的调用收尾，
        # 让模型基于真实工具结果说明已完成什么、卡在哪、用户说什么能继续。
        summary, pending = _budget_exhausted_summary(
            call_messages,
            state,
            limit=limit,
            used=len(tool_results),
            callbacks=callbacks,
            stream=stream,
        )
        reply = summary
        # B06：预算耗尽时明确发出信号，daemon 据此把本轮标记为 paused_budget。
        return {
            "reply": reply,
            "messages": call_messages + [{"role": "assistant", "content": reply}],
            "budget_exhausted": True,
            "pending_progress": pending,
        }
    elif limit > 0 and len(tool_results) >= limit:
        # 预算已用尽、但模型这一轮没有再请求工具：同样不能退化成 fallback
        # 文案并丢掉断点。统一走收尾摘要，带上真实 pending 进度，daemon
        # 才能把本轮标成 paused_budget 并告诉用户停在哪。
        summary, pending = _budget_exhausted_summary(
            call_messages,
            state,
            limit=limit,
            used=len(tool_results),
            callbacks=callbacks,
            stream=stream,
        )
        reply = summary
        return {
            "reply": reply,
            "messages": call_messages + [{"role": "assistant", "content": reply}],
            "budget_exhausted": True,
            "pending_progress": pending,
        }
    else:
        reply = _extract_content(message, fallback="")
        if _is_empty_reply(reply):
            # 预算没用完、模型却沉默：带 system 提示重试一次，且不给工具。
            logger.warning(
                "模型返回空内容，基于 %d 条工具结果重试一次", len(tool_results)
            )
            retry_message = _call_model(
                _with_empty_reply_retry_prompt(call_messages),
                None,  # 不允许重试时再调用工具
                _resolve_model(state),
                callbacks=callbacks,
                stream=stream,
            )
            reply = _extract_content(retry_message, fallback="")
            if _is_empty_reply(reply):
                # 重试仍空：终态 empty_reply（不是 done）。daemon 据此在
                # turn.end 里带 completed_steps 与可重试提示，绝不交付 fallback。
                logger.warning(
                    "模型重试后仍无内容，本轮标记 empty_reply（已完成 %d 步）",
                    len(_completed_steps(tool_results)),
                )
                reply = _EMPTY_REPLY_HINT
                return {
                    "reply": reply,
                    "messages": call_messages
                    + [{"role": "assistant", "content": reply}],
                    "error": _EMPTY_REPLY_ERROR,
                }

    return {
        "reply": reply,
        "messages": call_messages + [{"role": "assistant", "content": reply}],
    }


def tool_node(state: AgentState) -> dict[str, Any]:
    """执行待处理工具调用，把结果写入状态，供下一轮模型生成回复。

    - 分发前按注册表 schema 校验参数（P1-2）：不合法直接返回错误结果，
      不进入 handler。
    - 未知工具名、参数 JSON 解析失败、handler 异常均转为 ``ok: false`` 的工具结果。
    - 单轮执行次数受 ``TOOL_CALL_LIMIT`` 限制：进入循环前先按剩余额度
      截断待执行列表（P2-6），避免单批多工具调用超出上限。
    """
    pending = state.get("pending_tool_calls") or []
    results: list[dict[str, Any]] = list(state.get("tool_results") or [])
    settings = config.get_settings()
    limit = max(0, settings.tool_call_limit)
    error = state.get("error")
    callbacks = _state_callbacks(state)
    # 阶段 III：计划模式与工具子集限制随 state 传到分发入口。
    mode = _normalize_mode(state.get("mode"))
    allowed_tools = state.get("allowed_tools")
    tainted = bool(state.get("tainted"))
    taint_sources: list[dict[str, str]] = [
        dict(item)
        for item in (state.get("taint_sources") or [])
        if isinstance(item, dict) and item.get("source")
    ]

    # P2-6：单批多工具调用在进入循环前先按剩余额度截断。
    # limit <= 0 表示本轮不允许执行任何工具（与旧版循环内守卫一致）。
    budget_exhausted = bool(state.get("budget_exhausted"))
    if limit > 0:
        remaining = max(0, limit - len(results))
        if len(pending) > remaining:
            logger.warning(
                "单轮工具调用达到上限 %d，截断待执行列表：%d 个 -> %d 个",
                limit,
                len(pending),
                remaining,
            )
            pending = pending[:remaining]
            budget_exhausted = True
    else:
        if pending:
            budget_exhausted = True
        pending = []

    for call in pending:
        if not isinstance(call, dict):
            logger.warning("非法的工具调用项，已跳过：%r", call)
            continue
        if len(results) >= limit:
            logger.warning("单轮工具调用达到上限 %d，停止继续调用", limit)
            budget_exhausted = True
            break

        name = str(call.get("name") or "")
        params = call.get("params") or {}

        if call.get("parse_error"):
            logger.warning("工具参数无效 name=%s：%s", name, call["parse_error"])
            result = {"ok": False, "data": {}, "message": call["parse_error"]}
            _notify_tool_state(callbacks, name, "start")
            _notify_tool_state(callbacks, name, "error")
            _notify_tool_state(callbacks, name, "end")
        elif not name:
            result = {"ok": False, "data": {}, "message": "工具名缺失"}
            _notify_tool_state(callbacks, name, "error")
            _notify_tool_state(callbacks, name, "end")
        else:
            # 普通模式且无工具子集时保持旧调用形态（不额外传参），
            # 兼容既有探针/回归脚本对 _execute_tool(name, params, callbacks) 的 spy。
            extra: dict[str, Any] = {}
            if mode != MODE_NORMAL:
                extra["mode"] = mode
            if allowed_tools is not None:
                extra["allowed_tools"] = allowed_tools
            context = state.get("context")
            permission_mode = getattr(context, "permission_mode", None)
            if permission_mode is not None:
                extra["permission_mode"] = permission_mode
            observer = state.get("tool_observer")
            if observer is not None:
                extra["observer"] = observer
            approval_handler = state.get("approval_handler")
            if approval_handler is not None:
                extra["approval_handler"] = approval_handler
            force_approval_tools = state.get("force_approval_tools")
            if force_approval_tools:
                extra["force_approval_tools"] = list(force_approval_tools)
            call_id = call.get("id")
            if call_id:
                extra["call_id"] = call_id
            scope = (
                _graph_module().tainted_scope(tainted, taint_sources)
                if _graph_module().tainted_scope is not None
                else contextlib.nullcontext()
            )
            action_scope = (
                _graph_module().action_context(
                    session_id=getattr(context, "session_id", None),
                    turn_id=getattr(context, "turn_id", None),
                )
                if _graph_module().action_context is not None
                else contextlib.nullcontext()
            )
            history_scope = file_history.turn_scope(
                session_id=state.get("run_session_id")
                or getattr(context, "session_id", None),
                turn_id=state.get("run_turn_id")
                or getattr(context, "turn_id", None),
            )
            with scope, action_scope, history_scope:
                if callbacks is None:
                    result = _graph_module()._execute_tool(name, params, **extra)
                else:
                    result = _graph_module()._execute_tool(name, params, callbacks=callbacks, **extra)

        results.append(
            {
                "id": call.get("id"),
                "tool": name,
                "params": params,
                "raw_arguments": call.get("raw_arguments"),
                "result": result,
            }
        )
        if isinstance(result, dict) and result.get("untrusted_content") is True:
            tainted = True
            taint_sources = _append_taint_source(taint_sources, name, params, result)
        if not result.get("ok") and not error:
            error = result.get("message") or "工具执行失败"

    return {
        "pending_tool_calls": [],
        "tool_results": results,
        "error": error,
        "budget_exhausted": budget_exhausted,
        "tainted": tainted,
        "taint_sources": taint_sources,
    }


def reply_node(state: AgentState) -> dict[str, Any]:
    """确定最终回复并写入对话历史；顺带处理称呼设定。

    ``state["persist_history"]`` 为 False 时（子代理的独立对话）不写
    ``data/history.json``、也不更新称呼偏好：子代理不得污染主会话的持久化状态。
    """
    user_input = state.get("user_input") or ""
    reply = state.get("reply") or ""
    if not reply:
        reply = state.get("error") or "抱歉，这一轮没有得到有效回复，请再试一次。"

    persist = state.get("persist_history", True)
    if persist:
        # 称呼写入放在历史落盘之前，让用户能在本轮回复里看到明确确认。
        updated_name = _graph_module()._maybe_update_preferences(user_input)
        if isinstance(updated_name, str) and updated_name:
            reply = f"{reply}\n以后我就叫你{updated_name}了。"
        context = state.get("context")
        history_file = getattr(context, "history_file", None)
        try:
            memory.append_history({"role": "user", "content": user_input}, path=history_file)
            memory.append_history({"role": "assistant", "content": reply}, path=history_file)
        except Exception as exc:  # append_history 内部已兜底，这里再保险一层
            logger.error("写入对话历史失败：%s", exc, exc_info=True)
    else:
        logger.info("本轮为隔离对话（不写持久化历史），长度=%d", len(reply))

    logger.info("本轮回复完成，长度=%d", len(reply))
    return {"reply": reply}
