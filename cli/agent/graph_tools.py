"""Agent 工具注册表访问、执行与权限闸门（由 :mod:`agent.graph` 集中 re-export）。"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from . import config, llm, provider
from .graph_prompt import _is_plan_mode
from .state import AgentState

logger = logging.getLogger("agent.graph")

# 单次日志中工具参数的最大展示长度，避免日志过长。
_PARAM_LOG_LIMIT = 200


def _graph_module():
    """返回 agent.graph 主模块，确保测试 monkeypatch 公开属性时生效。"""
    from . import graph as _graph

    return _graph


# 工具注册表由 tools/ 并行开发；尚未合入时降级为“工具不可用”，不影响纯对话。
try:
    from tools.registry import (
        TOOL_REGISTRY,
        action_context,
        approved_tool_call,
        check_tool_permission,
        get_handler,
        get_tool_schemas,
        release_approval_token,
        tainted_scope,
        validate_params,
    )
except Exception:  # noqa: BLE001 - 注册表缺失属于并行开发期的预期状态
    get_handler = None  # type: ignore[assignment]
    tainted_scope = None  # type: ignore[assignment]
    get_tool_schemas = None  # type: ignore[assignment]
    validate_params = None  # type: ignore[assignment]
    check_tool_permission = None  # type: ignore[assignment]
    approved_tool_call = None  # type: ignore[assignment]
    action_context = None  # type: ignore[assignment]
    release_approval_token = None  # type: ignore[assignment]
    TOOL_REGISTRY = None  # type: ignore[assignment]
    _REGISTRY_AVAILABLE = False
else:
    _REGISTRY_AVAILABLE = True


# ---------------------------------------------------------------------------
# 工具注册表访问与 tool_calls 解析
# ---------------------------------------------------------------------------
def _tool_schemas(
    mode: str | None = None,
    allowed: list[str] | None = None,
) -> list[dict[str, Any]] | None:
    """返回 OpenAI tools schema；注册表不可用时返回 ``None``。

    ``mode`` 为计划模式时不下发 mutating 工具；``allowed`` 非 None 时
    只下发其中的工具（子代理的只读工具子集）。
    """
    getter = _graph_module().get_tool_schemas
    if getter is None:
        logger.warning("工具注册表不可用，本轮不向模型提供工具")
        return None
    try:
        schemas = getter(mode=mode, allowed=allowed)
    except TypeError:
        # 兼容旧版注册表（只接受无参调用）：降级为完整 schema。
        schemas = getter()
    except Exception as exc:  # 注册表异常不应中断对话
        logger.error("读取工具 schema 失败：%s", exc, exc_info=True)
        return None
    return schemas or None


def _resolve_handler(name: str) -> Callable[[dict], dict] | None:
    """按名取工具执行函数；未注册或注册表不可用时返回 ``None``。"""
    getter = _graph_module().get_handler
    if getter is None:
        logger.warning("工具注册表不可用，无法解析工具：%s", name)
        return None
    try:
        return getter(name)
    except Exception as exc:
        logger.error("读取工具处理器失败 name=%s：%s", name, exc, exc_info=True)
        return None


def _tool_is_mutating(name: str) -> bool:
    """工具是否被注册表标记为 mutating；无法判定时按会改动处理（保守）。"""
    registry = _graph_module().TOOL_REGISTRY
    if registry is None:
        return True
    try:
        spec = registry.get(name)
    except Exception as exc:  # noqa: BLE001 - 注册表查询失败按保守值处理
        logger.warning("读取工具权限标注失败 name=%s：%s", name, exc)
        return True
    if spec is None:
        # 未登记 handler 的调用可能由旧注册表/外部钩子执行，仍按可能改动处理，
        # 避免重试时重放未知副作用。
        return True
    return bool(getattr(spec, "mutating", True))


def _harden_handler_failure(name: str, result: dict[str, Any]) -> dict[str, Any]:
    """给 mutating 工具的普通失败补上重试保护证据。

    handler 正常返回 ``ok=False`` 不代表没有副作用：它可能已写入一部分再
    自行捕获错误。只要结果是失败、工具按 mutating 注册、且没有显式声明
    ``side_effect_state``，就保守补 ``unknown`` 并禁止整轮重试。显式状态
    （例如 ``none``）由 handler 负责，原样保留。
    """
    if result.get("ok"):
        return result
    if not _tool_is_mutating(name):
        return result
    data = result.get("data")
    data = dict(data) if isinstance(data, dict) else {}
    state = data.get("side_effect_state")
    if state in {"none", "unknown"}:
        return result
    data["side_effect_state"] = "unknown"
    data["retryable"] = False
    if not data.get("error_code"):
        data["error_code"] = "tool_error"
    return {**result, "data": data}


def _state_callbacks(state: AgentState) -> llm.StreamCallbacks | None:
    """从 state 取出回调注册表；未注入时返回 None（保持非流式兼容路径）。

    回调形态由 :func:`agent.llm.normalize_callbacks` 统一；
    没有注册表时不构造空对象，避免上层误以为“已开启流式”。

    W2-B：``on_reasoning`` 与其它回调一样原样透传（推理文本由 llm 拼接，
    graph 不解析也不缓存）。
    """
    raw = state.get("callbacks")
    if raw is None:
        return None
    return llm.normalize_callbacks(raw)


def _call_model(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str = "",
    callbacks: llm.StreamCallbacks | None = None,
    stream: bool = False,
) -> Any:
    """调用模型并兜底：``llm.chat`` 若意外抛出异常，转为可读错误消息。

    ``model`` 由 :func:`_resolve_model` 解析（会话模型 → provider 默认模型）；
    解析失败时传空串，由 ``llm.chat`` 内部转成可读错误提示。

    ``callbacks`` 是流式回调注册表（由 graph state 注入）；``stream`` 决定
    本次是否走流式。两者都只做透传：llm 只调用回调，不持有 UI 引用。

    正常情况下异常已由 :mod:`agent.llm` 内部转换为 ``ChatMessage``；
    这里再加一层保护，保证模型层故障不会中断命令行主循环。
    """
    try:
        return llm.chat(
            messages,
            model=model or None,
            tools=tools,
            stream=stream,
            callbacks=callbacks,
        )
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


def _validate_tool_params(name: str, params: dict[str, Any]) -> list[str]:
    """按注册表 schema 校验工具参数（规格 P1-2 的消费端）。

    参数：name 为工具名，params 为待校验参数。
    返回：错误说明列表；空列表表示校验通过。注册表不可用时不做校验。
    """
    validator = _graph_module().validate_params
    if validator is None:
        return []
    try:
        return list(validator(name, params))
    except Exception as exc:  # noqa: BLE001 - 校验异常不应中断主循环
        logger.error("校验工具参数失败 name=%s：%s", name, exc, exc_info=True)
        return []


def _force_approval_names(values: Any) -> set[str]:
    """F7：整理续做时必须重新审批的工具名集合。"""
    if values is None:
        return set()
    if isinstance(values, str):
        items: list[Any] = [values]
    elif isinstance(values, (list, tuple, set, frozenset)):
        items = list(values)
    else:
        return set()
    return {str(item).strip() for item in items if str(item or "").strip()}


def _forced_reapproval_denial(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """F7：崩溃恢复续做时，未返回的高危工具必须重新审批（auto 模式也一样）。"""
    data: dict[str, Any] = {
        "needs_confirmation": True,
        "tool": name,
        "action": name,
        "reason": "resume_reapproval",
        "risk": "high",
        "side_effect_state": "none",
    }
    if isinstance(params.get("path"), str):
        data["path"] = params["path"]
    if isinstance(params.get("command"), str):
        data["command"] = params["command"]
    try:
        from tools.registry import (
            TOOL_REGISTRY,
            current_taint_sources,
            effective_capabilities,
        )

        spec = TOOL_REGISTRY.get(name)
        if spec is not None:
            data["capabilities"] = sorted(effective_capabilities(spec, params))
        data["taint_sources"] = current_taint_sources()
    except Exception:  # noqa: BLE001 - 注册表不可用时保持旧形状
        pass
    return {
        "ok": False,
        "data": data,
        "message": (
            f"上次中断在 {name}，该步结果未知，继续前先核实；"
            "续做时该工具必须重新审批。"
        ),
    }


def _execute_tool(
    name: str,
    params: dict[str, Any],
    callbacks: llm.StreamCallbacks | None = None,
    *,
    mode: str | None = None,
    allowed_tools: list[str] | None = None,
    observer: Callable[[str, dict[str, Any]], None] | None = None,
    permission_mode: str | None = None,
    approval_handler: (
        Callable[
            [str, dict[str, Any], dict[str, Any]],
            str | dict[str, Any],
        ]
        | None
    ) = None,
    call_id: str | None = None,
    force_approval_tools: list[str] | None = None,
) -> dict[str, Any]:
    """统一工具执行入口：按注册表取 handler，异常转为工具错误结构。

    返回固定结构 ``{"ok": bool, "data": dict, "message": str}``。
    未知工具、未注册 handler、权限拦截、参数校验失败、handler 异常、
    返回结构异常都不向上抛出。

    阶段 III（P1 #12）：handler 之前先过全局权限闸门
    ``tools.registry.check_tool_permission``（readonly / ask / plan / 工具子集）。
    模型参数里的 ``confirm`` 一律先剥离，不能自我授权；只有 ``approval_handler``
    返回 allow 后才以 ``approved=True`` 重试闸门，并在 handler 执行期间建立
    审批作用域。审批回调可返回 ``"allow_once"`` 字符串，或
    ``{"decision": "allow_once", "approvalToken": ...}``；令牌只写入服务端
    审批上下文（``approved_tool_call(name, token)``），绝不并入模型参数。
    工具自身的权限检查保留不动（重复拦截无害）。

    工具状态通过 ``callbacks.on_tool_state`` 广播，顺序为
    ``start`` → （``ok`` 或 ``error``）→ ``end``。
    """
    _graph = _graph_module()
    _resolve_handler = _graph._resolve_handler
    _validate_tool_params = _graph._validate_tool_params
    _check_permission = _graph._check_permission
    _approve_tool_call = _graph._approve_tool_call
    _notify_tool = _graph._notify_tool
    _notify_tool_state = _graph._notify_tool_state
    _force_approval_names = _graph._force_approval_names
    _forced_reapproval_denial = _graph._forced_reapproval_denial
    _tool_is_mutating = _graph._tool_is_mutating
    _harden_handler_failure = _graph._harden_handler_failure

    if not isinstance(params, dict):
        result = {
            "ok": False,
            "data": {"error_code": "invalid_params", "side_effect_state": "none"},
            "message": "工具参数格式错误，应为对象",
        }
        _notify_tool_state(callbacks, name, "error")
        _notify_tool_state(callbacks, name, "end")
        return result

    started = time.perf_counter()
    logger.info("工具执行开始 name=%s params=%s", name, _summarize_params(params))
    _notify_tool_state(callbacks, name, "start")
    handler = _resolve_handler(name)
    if handler is None:
        logger.warning(
            "未知或未注册的工具：%s duration=%.3fs",
            name,
            time.perf_counter() - started,
        )
        result: dict[str, Any] = {
            "ok": False,
            "data": {"error_code": "unknown_tool", "side_effect_state": "none"},
            "message": f"未知工具：{name}",
        }
        _notify_tool("tool_end", name, {"result": result}, observer=observer, call_id=call_id)
        _notify_tool_state(callbacks, name, "error")
        _notify_tool_state(callbacks, name, "end")
        return result

    # 阶段 III：分发前的全局权限闸门（readonly / ask / plan / 工具子集）。
    # 模型自己带的 confirm=true 永远不是授权来源：无论 CLI 还是 daemon，
    # 都先剥掉它让闸门产生 needs_confirmation，再由真实用户/UI 决定；
    # 批准后 _approve_tool_call 以 approved=True 重试并通过闸门。
    gate_params = {key: value for key, value in params.items() if key != "confirm"}
    denial = _check_permission(
        name,
        gate_params,
        mode=mode,
        allowed_tools=allowed_tools,
        permission_mode=permission_mode,
    )
    # F7：崩溃恢复续做时，断点里标记为结果未知的高危工具即使在 auto
    # 模式也必须重新走审批，不能直接执行。
    if denial is None and name in _force_approval_names(force_approval_tools):
        denial = _forced_reapproval_denial(name, gate_params)
    approval_granted = False
    approval_token: str | None = None
    if denial is not None:
        approval = _approve_tool_call(
            name,
            params,
            denial,
            approval_handler,
            mode=mode,
            allowed_tools=allowed_tools,
            permission_mode=permission_mode,
        )
        if approval is None:
            # 权限拒绝发生在 handler 之前：副作用明确为无，重试不会被本工具
            # 的未知执行状态挡住（但拒绝原因仍保留在 data 里）。
            denial_data = denial.get("data")
            denial_data = dict(denial_data) if isinstance(denial_data, dict) else {}
            denial_data["side_effect_state"] = "none"
            denial = {**denial, "data": denial_data}
            logger.warning("工具被权限闸门拦截 name=%s：%s", name, denial.get("message"))
            _notify_tool("tool_end", name, {"result": denial}, observer=observer, call_id=call_id)
            _notify_tool_state(callbacks, name, "error")
            _notify_tool_state(callbacks, name, "end")
            return denial
        if isinstance(approval, dict) and approval.get("parked"):
            # C1：审批超时后已转存待批准操作，模型收到统一的 parked 结果；
            # handler 未执行（side_effect_state=none），不重复重试。
            parked_result = approval.get("result")
            if not isinstance(parked_result, dict):
                parked_result = {
                    "ok": False,
                    "data": {"error_code": "parked", "side_effect_state": "none"},
                    "message": (
                        "已存为待批准操作，用户批准后执行；不要重试，也不要换别的工具绕过"
                    ),
                }
            logger.info("工具已转为待批准 name=%s", name)
            _notify_tool("tool_end", name, {"result": parked_result}, observer=observer, call_id=call_id)
            _notify_tool_state(callbacks, name, "error")
            _notify_tool_state(callbacks, name, "end")
            return parked_result
        params, approval_token = approval
        approval_granted = True

    # P1-2：分发前按 schema 校验参数，不合法直接返回错误，不进入 handler。
    # confirm 是内核给旧 handler 的内部字段，不属于模型可见 schema，校验时忽略。
    errors = _validate_tool_params(
        name, {key: value for key, value in params.items() if key != "confirm"}
    )
    if errors:
        logger.warning("工具参数校验失败 name=%s：%s", name, "；".join(errors))
        if approval_granted and _graph_module().release_approval_token is not None:
            # handler 未执行：立即丢弃绑定，避免 TTL 内残留可消费授权。
            _graph_module().release_approval_token(name, approval_token)
        result = {
            "ok": False,
            "data": {"error_code": "invalid_params", "side_effect_state": "none"},
            "message": "参数校验失败：" + "；".join(errors),
        }
        _notify_tool("tool_end", name, {"result": result}, observer=observer, call_id=call_id)
        _notify_tool_state(callbacks, name, "error")
        _notify_tool_state(callbacks, name, "end")
        return result

    _notify_tool("tool_start", name, {"params": params}, observer=observer, call_id=call_id)
    override_token = (
        config.set_permission_override(permission_mode)
        if permission_mode is not None
        else None
    )
    try:
        if approval_granted and _graph_module().approved_tool_call is not None:
            # 只有真实审批回调返回 allow 后才建立作用域，handler 的第二层
            # 权限检查据此放行；一次性令牌也只写入该作用域，模型参数本身
            # 无法伪造审批或令牌。
            with _graph_module().approved_tool_call(name, approval_token=approval_token):
                result = handler(params)
        else:
            result = handler(params)
    except Exception as exc:  # 工具内部异常不得中断主循环
        logger.error(
            "工具执行异常 name=%s duration=%.3fs：%s",
            name,
            time.perf_counter() - started,
            exc,
            exc_info=True,
        )
        # handler 已进入执行阶段：mutating 工具的异常无法判定是否已产生部分
        # 副作用，必须标 unknown 阻止整轮重试；只读工具明确标记 none。
        if approval_granted and _graph_module().release_approval_token is not None:
            # 若 handler 尚未消费令牌，异常退出时立即丢弃绑定。
            _graph_module().release_approval_token(name, approval_token)
        result = {
            "ok": False,
            "data": {
                "error_code": "handler_exception",
                "retryable": False,
                "side_effect_state": "unknown" if _tool_is_mutating(name) else "none",
            },
            "message": f"工具执行失败：{exc}",
        }
        _notify_tool("tool_end", name, {"result": result}, observer=observer, call_id=call_id)
        _notify_tool_state(callbacks, name, "error")
        _notify_tool_state(callbacks, name, "end")
        return result
    finally:
        if override_token is not None:
            config.reset_permission_override(override_token)

    elapsed = time.perf_counter() - started
    if not isinstance(result, dict) or "ok" not in result:
        logger.error("工具返回结构异常 name=%s duration=%.3fs：%r", name, elapsed, result)
        result = {
            "ok": False,
            "data": {
                "error_code": "invalid_result",
                "retryable": False,
                "side_effect_state": "unknown" if _tool_is_mutating(name) else "none",
            },
            "message": "工具返回结构异常",
        }
    else:
        # 普通 ok=False 返回值同样可能已产生副作用（handler 自行捕获错误）；
        # mutating 工具必须补 unknown + retryable=False 才能挡住整轮重试。
        result = _harden_handler_failure(name, result)

    logger.info("工具执行完成 name=%s ok=%s duration=%.3fs", name, result.get("ok"), elapsed)
    _notify_tool("tool_end", name, {"result": result}, observer=observer, call_id=call_id)
    _notify_tool_state(callbacks, name, "ok" if result.get("ok") else "error")
    _notify_tool_state(callbacks, name, "end")
    return result


def _approve_tool_call(
    name: str,
    params: dict[str, Any],
    denial: dict[str, Any],
    approval_handler: (
        Callable[
            [str, dict[str, Any], dict[str, Any]],
            str | dict[str, Any],
        ]
        | None
    ),
    *,
    mode: str | None,
    allowed_tools: list[str] | None,
    permission_mode: str | None,
) -> tuple[dict[str, Any], str | None] | dict[str, Any] | None:
    """在 ``needs_confirmation`` 拒绝上挂起等待用户决定。

    返回 ``(带 confirm=True 的参数字典, 一次性审批令牌或 None)`` 表示放行；
    ``None`` 表示维持拒绝（无 handler、用户拒绝、超时、handler 异常或重试
    仍被拦截）。

    审批回调可返回旧的 ``"allow_once"`` 字符串（无令牌，apply_patch 这类
    需要预览绑定的工具会因缺少令牌而 fail-closed），或
    ``{"decision": "allow_once", "approvalToken": "..."}``。令牌只通过
    ``approved_tool_call`` 作用域传给工具，绝不写入模型可见参数。

    兼容旧回调的 ``allow_always`` 会降级为 ``allow_once``：一次放行、不持久化，
    下一次调用必须重新审批。
    """
    if approval_handler is None:
        return None
    data = denial.get("data")
    if not isinstance(data, dict) or not data.get("needs_confirmation"):
        return None
    # Permission infrastructure being unavailable is never an approval case:
    # a denial must stay a denial so the handler cannot run.
    if data.get("permission_blocked") == "permission_unavailable":
        return None
    try:
        raw_decision = approval_handler(name, dict(params), dict(denial))
    except Exception as exc:  # noqa: BLE001 - 审批失败必须按拒绝处理
        logger.error("审批回调异常 name=%s：%s", name, exc, exc_info=True)
        return None
    approval_token: str | None = None
    decision: Any = raw_decision
    if isinstance(raw_decision, dict):
        decision = raw_decision.get("decision")
        token_value = raw_decision.get("approvalToken")
        if isinstance(token_value, str) and token_value.strip():
            approval_token = token_value
    if decision == "parked":
        parked_result = (
            raw_decision.get("parkedResult")
            if isinstance(raw_decision, dict)
            else None
        )
        if isinstance(parked_result, dict):
            logger.info("工具审批结果：已转为待批准 name=%s", name)
            return {"parked": True, "result": parked_result}
        logger.warning("工具审批返回 parked 但缺少 parkedResult name=%s", name)
        return None
    if decision == "allow_always":
        # 核心不再支持持久授权：旧审批方返回 allow_always 时也只放行这一次，
        # 绝不落成可复用的 grant（daemon 早已降级；CLI 走同一规则）。
        logger.info("工具审批 allow_always 已降级为 allow_once name=%s", name)
        decision = "allow_once"
    if decision != "allow_once":
        logger.info("工具审批被拒绝 name=%s decision=%r", name, decision)
        return None
    approved = dict(params)
    approved["confirm"] = True
    retry = _graph_module()._check_permission(
        name,
        approved,
        mode=mode,
        allowed_tools=allowed_tools,
        permission_mode=permission_mode,
        approved=True,
    )
    if retry is not None:
        logger.warning("审批放行后仍被拦截 name=%s：%s", name, retry.get("message"))
        return None
    logger.info(
        "工具审批通过 name=%s decision=%s token=%s",
        name,
        decision,
        "present" if approval_token else "none",
    )
    return approved, approval_token


def _check_permission(
    name: str,
    params: dict[str, Any],
    *,
    mode: str | None = None,
    allowed_tools: list[str] | None = None,
    permission_mode: str | None = None,
    approved: bool = False,
) -> dict[str, Any] | None:
    """调用注册表权限闸门，采用 fail-closed 语义。

    注册表不可用（``check_tool_permission is None``）或闸门抛异常时返回
    拒绝结果而不是 None：无法校验权限的调用一律不得执行。

    参数：name 为工具名，params 为参数，mode 为会话模式，allowed_tools 为子集，
    permission_mode 为本轮显式权限（daemon 并发隔离；None 读全局配置），
    approved 表示本轮调用已获真实用户/UI 批准（只有审批回调 allow 后才为 True）。
    返回：拦截结果或 None（放行）。
    """
    checker = _graph_module().check_tool_permission
    if checker is None:
        return _permission_unavailable(name, "权限注册表不可用")
    try:
        return checker(
            name,
            params,
            permission_mode=permission_mode,
            plan_mode=_is_plan_mode(mode),
            allowed_tools=allowed_tools,
            approved=approved,
        )
    except Exception as exc:  # noqa: BLE001 - 闸门异常必须按拒绝处理
        logger.error("权限闸门异常，已拒绝执行 name=%s：%s", name, exc, exc_info=True)
        return _permission_unavailable(name, str(exc))


def _permission_unavailable(name: str, detail: str) -> dict[str, Any]:
    """权限基础设施不可用时的拒绝结果（fail-closed）。"""
    return {
        "ok": False,
        "data": {"permission_blocked": "permission_unavailable", "tool": name},
        "message": f"无法校验工具权限，已拒绝执行 {name}（{detail}）。",
    }


def _notify_tool(
    event: str,
    name: str,
    payload: dict[str, Any],
    *,
    observer: Callable[[str, dict[str, Any]], None] | None = None,
    call_id: str | None = None,
) -> None:
    """向观察者广播工具事件；观察者异常不影响主流程。

    ``observer`` 非空时优先（daemon 并发隔离）；否则回退全局观察者（CLI）。
    """
    observer = observer if observer is not None else _graph_module()._TOOL_OBSERVER
    if observer is None:
        return
    body = {"name": name, **payload}
    if call_id:
        body["callId"] = call_id
    try:
        observer(event, body)
    except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断内核
        logger.warning("工具事件回调异常：%s", exc)


def _notify_tool_state(
    callbacks: llm.StreamCallbacks | None, name: str, state: str
) -> None:
    """广播工具状态给流式回调（``start`` / ``ok`` / ``error`` / ``end``）。

    回调异常由 :meth:`agent.llm.StreamCallbacks.fire_tool_state` 兜住
    （只记 WARNING），不得中断内核。
    """
    if callbacks is None:
        return
    callbacks.fire_tool_state(name, state)

