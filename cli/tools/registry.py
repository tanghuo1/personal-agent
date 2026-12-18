"""阶段 2 工具注册表：统一管理工具名、用途、参数 JSON Schema 与执行函数。

内核只通过 get_tool_schemas() / get_handler() 使用本模块，
因此新增工具只需在此登记，无需修改 agent/graph.py 节点代码。

阶段 III（P1 #12）新增两件事：
- ``ToolSpec.mutating`` / ``ToolSpec.confirm_required``：工具级权限标注；
- :func:`check_tool_permission`：统一分发前的全局权限闸门（只读 / 询问 / 只读模式
  与计划模式的拦截全部集中在这里，handler 自身的检查保留不动）。
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import threading
from collections.abc import Iterable
from typing import Any, Callable

from .mail_contacts import known_recipients
from .shell_tool import dangerous_command_reason
from .specs import CAPABILITIES, ToolSpec, build_tool_specs
from .untrusted import source_for_tool, wrap_untrusted

logger = logging.getLogger(__name__)

# 运行时注册（阶段 II）：MCP 工具等外部能力在进程内动态登记/撤销。
# 用锁保护字典读写，避免与主线程的 schema 下发并发时出现不一致。
_REGISTRY_LOCK = threading.RLock()

# 本次调用是否已经获得真实用户/UI 批准。
# 审批只能由上层（CLI 终端回调 / desktop 审批界面）在拿到用户决定后
# 通过 :func:`approved_tool_call` 建立作用域；模型参数里的 confirm 永远
# 不会写入这个上下文，因此不能自我授权。contextvar 与线程/协程隔离，
# 并发 turn（daemon）之间不会互相放行。
_APPROVED_CALLS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "approved_tool_calls", default=frozenset()
)

# 审批回调随决定返回的一次性令牌（如 apply_patch 的审批预览令牌）。
# 令牌只存在于服务端审批上下文，绝不来自模型参数；工具必须用
# :func:`approval_token_for` 读取并以「预览 → 应用」快照校验消费。
_APPROVAL_TOKENS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "approval_tokens", default=None
)

# S3：本轮是否已读过外部不可信内容。由 graph.tool_node 按 AgentState.tainted
# 在执行工具时设置作用域；get_handler 的包装层据此强制外发/写操作需确认。
_TAINTED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tool_result_tainted", default=False
)

# R21（阶段 E · F11）：操作记录作用域。由 graph.tool_node 按 TurnContext
# 设置 session_id / turn_id；registry 在带能力标签的工具执行后据此写 actions 表。
_ACTION_CONTEXT: contextvars.ContextVar[tuple[str | None, str | None]] = (
    contextvars.ContextVar("tool_action_context", default=(None, None))
)


@contextlib.contextmanager
def action_context(
    session_id: str | None = None, turn_id: str | None = None
):
    """在 ``with`` 作用域内设置操作记录归属的会话与回合 id。"""
    sid = str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else None
    tid = str(turn_id).strip() if isinstance(turn_id, str) and turn_id.strip() else None
    token = _ACTION_CONTEXT.set((sid, tid))
    try:
        yield
    finally:
        _ACTION_CONTEXT.reset(token)


def current_action_context() -> tuple[str | None, str | None]:
    """返回当前操作记录作用域 ``(session_id, turn_id)``。"""
    return _ACTION_CONTEXT.get()


def is_tainted() -> bool:
    """当前工具执行作用域是否处于「已读外部内容」状态。"""
    return bool(_TAINTED.get())


def set_tainted(value: bool) -> None:
    """直接设置当前上下文的外部内容污染标记（测试/直接调用用）。"""
    _TAINTED.set(bool(value))


@contextlib.contextmanager
def tainted_scope(value: bool = True):
    """在 ``with`` 作用域内设置 tainted 标记，退出时恢复原值。"""
    token = _TAINTED.set(bool(value))
    try:
        yield
    finally:
        _TAINTED.reset(token)


@contextlib.contextmanager
def approved_tool_call(name: str, approval_token: str | None = None):
    """在 ``with`` 作用域内标记 ``name`` 已获用户批准。

    参数：name 为工具名；approval_token 为审批方返回的一次性令牌
    （可选，仅用于需要绑定预览快照的工具，如 apply_patch）。
    返回：上下文管理器；退出时恢复原批准集合与令牌映射。
    """
    current = _APPROVED_CALLS.get()
    current_tokens = _APPROVAL_TOKENS.get() or {}
    token_handle = None
    if isinstance(approval_token, str) and approval_token:
        token_handle = _APPROVAL_TOKENS.set(
            {**current_tokens, str(name): approval_token}
        )
    approved_handle = _APPROVED_CALLS.set(current | {str(name)})
    try:
        yield
    finally:
        _APPROVED_CALLS.reset(approved_handle)
        if token_handle is not None:
            _APPROVAL_TOKENS.reset(token_handle)


def is_tool_call_approved(name: str) -> bool:
    """判断当前作用域内 ``name`` 是否已获真实用户批准。

    参数：name 为工具名。
    返回：在 :func:`approved_tool_call` 作用域内返回 True，否则 False。
    """
    return str(name) in _APPROVED_CALLS.get()


def approval_token_for(name: str) -> str | None:
    """返回当前审批作用域内 ``name`` 的一次性令牌（没有则 None）。

    参数：name 为工具名。
    返回：真实审批回调返回的令牌；模型参数永远不能写入该值。
    """
    tokens = _APPROVAL_TOKENS.get()
    if not tokens:
        return None
    return tokens.get(str(name))


def release_approval_token(name: str, token: str | None) -> None:
    """审批已通过但 handler 未执行时，丢弃对应一次性绑定。

    目前只有 ``apply_patch`` 持有预览快照；任何清理失败都不应阻断主流程，
    但绑定本身会按 TTL/容量淘汰。该函数只清理由服务端生成的 token，不接受
    模型参数。
    """
    if not isinstance(token, str) or not token:
        return
    if str(name) != "apply_patch":
        return
    try:
        from . import patch_tool

        patch_tool.discard_approval_binding(token)
    except Exception:  # noqa: BLE001 - 清理失败不影响 fail-closed
        return



# 工具定义已按领域拆分到 tools/specs/*.py；registry 只负责汇总与分发。
TOOL_REGISTRY: dict[str, ToolSpec] = build_tool_specs()


# 基础 JSON Schema 类型检查器；bool 是 int 的子类，需显式排除。
_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}
_TYPE_LABELS = {
    "string": "字符串",
    "number": "数字",
    "integer": "整数",
    "boolean": "布尔值",
    "array": "数组",
    "object": "对象",
}


def _validate_value(key: str, value: Any, prop: dict[str, Any]) -> list[str]:
    """按单个属性的 JSON Schema 校验取值，返回结构化错误列表。"""
    errors: list[str] = []
    expected = prop.get("type")
    checker = _TYPE_CHECKS.get(expected) if isinstance(expected, str) else None
    if checker is not None and not checker(value):
        label = (
            _TYPE_LABELS.get(expected, expected)
            if isinstance(expected, str)
            else str(expected)
        )
        return [f"参数 {key} 类型错误：应为{label}"]

    if "enum" in prop and value not in prop["enum"]:
        errors.append(f"参数 {key} 取值不合法：{value!r} 不在允许范围内")

    if isinstance(value, str):
        if "minLength" in prop and len(value) < prop["minLength"]:
            errors.append(f"参数 {key} 长度不足：至少 {prop['minLength']} 个字符")
        if "maxLength" in prop and len(value) > prop["maxLength"]:
            errors.append(f"参数 {key} 长度超限：最多 {prop['maxLength']} 个字符")

    if isinstance(value, list):
        if "minItems" in prop and len(value) < prop["minItems"]:
            errors.append(f"参数 {key} 条目数不足：至少 {prop['minItems']} 项")
        if "maxItems" in prop and len(value) > prop["maxItems"]:
            errors.append(f"参数 {key} 条目数超限：最多 {prop['maxItems']} 项")
        item_schema = prop.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_validate_value(f"{key}[{index}]", item, item_schema))

    if isinstance(value, dict) and isinstance(prop.get("properties"), dict):
        for sub_key, sub_value in value.items():
            sub_schema = prop["properties"].get(sub_key)
            if isinstance(sub_schema, dict):
                errors.extend(_validate_value(f"{key}.{sub_key}", sub_value, sub_schema))

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in prop and value < prop["minimum"]:
            errors.append(f"参数 {key} 小于最小值 {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            errors.append(f"参数 {key} 大于最大值 {prop['maximum']}")
    return errors


def validate_params(name: str, params: Any) -> list[str]:
    """分发前按注册表 schema 校验工具参数。

    参数：name 为工具名，params 为待校验的参数对象。
    返回：错误说明字符串列表；空列表表示校验通过，不调用任何 handler。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    if spec is None:
        return [f"未知工具：{name}"]
    if not isinstance(params, dict):
        return ["工具参数必须是对象"]

    schema = spec.parameters
    properties = schema.get("properties", {})
    errors: list[str] = []

    for key in schema.get("required", []):
        if key not in params:
            errors.append(f"缺少必填参数：{key}")

    if schema.get("additionalProperties", True) is False:
        for key in params:
            if key not in properties:
                errors.append(f"不允许的额外参数：{key}")

    for key, value in params.items():
        prop = properties.get(key)
        if isinstance(prop, dict):
            errors.extend(_validate_value(key, value, prop))
    return errors


# 全盘模式下的工具说明覆盖：默认文案把范围写成「项目根/工作区」，模型读了
# 会自我设限（实测：它能读 D:/E: 却回答「只能读 C 盘」）。这里按实际模式改写，
# 让模型看到的范围与运行时一致。
_UNRESTRICTED_DESCRIPTIONS: dict[str, str] = {
    "read_text_file": (
        "读取本机任意位置的 UTF-8 文本文件（全盘模式：不限于工作区；"
        "仍拒绝 ../ 越界与符号链接/联接点），超长内容自动截断。"
        "当用户要求查看本地文件内容时使用。绝对路径可直接传入。"
    ),
    "write_file": (
        "在本机任意位置新建或覆盖 UTF-8 文本文件（全盘模式：不限于工作区；"
        "仍拒绝 ../ 越界与符号链接/联接点）。"
        "写操作受权限模式约束：readonly 一律拒绝；ask（默认）由真实用户审批后执行，"
        "工具结果会带 needs_confirmation，等待用户决定即可，不要自行补 confirm；"
        "auto 无需确认。"
        "目标已存在且未指定 overwrite=true 时拒绝写入，需改用 edit_file 或显式要求覆盖；"
        "同一会话里本工具已经写过的文件可直接覆盖，无需 overwrite。"
        "当用户要求创建文件、写入内容、覆盖保存文档时使用。绝对路径可直接传入。"
    ),
    "edit_file": (
        "对本机任意位置的文本文件做精确字符串替换（全盘模式：不限于工作区；"
        "仍拒绝 ../ 越界与符号链接/联接点）。"
        "old 必须唯一命中，0 次或多次都拒绝并说明，不做猜测。"
    ),
    "list_dir": (
        "列出本机任意目录的目录树（全盘模式：不限于工作区；仍拒绝 ../ 越界），"
        "包含每个条目的类型、字节大小与文本行数（二进制文件行数显示为 -），"
        "最多递归 3 层，并排除 .git/.venv/__pycache__。"
        "当用户需要查看有哪些文件、目录结构长什么样时使用。绝对路径可直接传入。"
    ),
}

_UNRESTRICTED_PARAM_HINTS: dict[str, str] = {
    "path": "本机路径（绝对路径或相对当前工作目录的路径），不允许 ../ 越界",
}


def _effective_description(spec: ToolSpec) -> str:
    """按当前工作区模式返回工具说明（全盘模式改写范围措辞）。"""
    try:
        from agent import config as _config

        if _config.workspace_unrestricted():
            override = _UNRESTRICTED_DESCRIPTIONS.get(spec.name)
            if override:
                return override
    except Exception:  # noqa: BLE001 - 配置不可用时用默认文案
        pass
    return spec.description


def _effective_parameters(spec: ToolSpec) -> dict[str, Any]:
    """按当前工作区模式返回参数 schema（全盘模式改写 path 提示）。"""
    params = copy.deepcopy(spec.parameters)
    try:
        from agent import config as _config

        if not _config.workspace_unrestricted():
            return params
    except Exception:  # noqa: BLE001
        return params
    if spec.name not in _UNRESTRICTED_DESCRIPTIONS:
        return params
    properties = params.get("properties")
    if isinstance(properties, dict):
        path_schema = properties.get("path")
        if isinstance(path_schema, dict):
            path_schema["description"] = _UNRESTRICTED_PARAM_HINTS["path"]
    return params


def get_tool_schemas(
    mode: str | None = None,
    allowed: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """输出 OpenAI chat.completions 所需的 tools 参数。

    参数：
        mode 为会话模式（``normal`` / ``plan``）；``plan`` 时过滤掉所有
            ``mutating`` 工具（写文件 / 执行命令 / 待办写入），模型看不到。
        allowed 为可选的白名单；非 None 时只下发名单内的工具
            （子代理的只读工具子集走这个参数）。
    返回：列表，每项为 {"type": "function", "function": {"name",
          "description", "parameters"}}；每次深拷贝，避免调用方污染注册表。
          ``hidden`` 工具（如 echo_params）不下发。
    """
    plan = str(mode or "").strip().lower() == MODE_PLAN
    allow = {str(item) for item in allowed} if allowed is not None else None
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": _effective_description(spec),
                "parameters": _effective_parameters(spec),
            },
        }
        for spec in TOOL_REGISTRY.values()
        if not spec.hidden
        and not (plan and spec.mutating)
        and (allow is None or spec.name in allow)
    ]


# R1：tainted 状态下无论权限模式都必须确认的高危能力标签。
_HIGH_RISK_CAPABILITIES = frozenset(
    {"execute", "send_external", "persist", "delete", "write_outside"}
)


def effective_capabilities(spec: ToolSpec, values: dict[str, Any]) -> frozenset[str]:
    """计算一次调用实际生效的能力标签集合。

    有 ``capabilities_for`` 时按本次参数判定（失败回退到静态 ``capabilities``）；
    否则直接返回静态标签。
    """
    resolver = spec.capabilities_for
    if resolver is None:
        return frozenset(spec.capabilities)
    try:
        resolved = resolver(values if isinstance(values, dict) else {})
        return frozenset(str(item) for item in resolved)
    except Exception as exc:  # noqa: BLE001 - 判定异常回退静态标签
        logger.warning("工具能力按调用判定异常 name=%s：%s", spec.name, exc)
        return frozenset(spec.capabilities)


def _spec_needs_taint_guard(spec: ToolSpec) -> bool:
    """该工具是否需要经守卫包装（tainted 或未知收件人）。"""
    return bool(
        spec.returns_untrusted
        or spec.capabilities
        or spec.capabilities_for is not None
    )


def _record_tool_action(
    spec: ToolSpec, values: dict[str, Any], result: Any
) -> None:
    """R21：把带能力标签的工具调用写入 daemon actions 表（失败也记）。

    任何异常都吞掉并记 warning，绝不影响工具本身的返回结果。
    """
    try:
        capabilities = effective_capabilities(spec, values)
        if not capabilities:
            return
        session_id, turn_id = current_action_context()
        if not session_id:
            # 操作记录归属到会话/回合；无会话上下文的直接调用（离线演练、
            # 裸 handler 调用）不落盘，避免只读/沙箱路径产生磁盘副作用。
            return
        from daemon.actions import record_action

        result_status = None
        queue_id = ""
        if spec.name == "mail_send" and isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, dict) and isinstance(data.get("queue_id"), str):
                queue_id = str(data["queue_id"]).strip()
                if queue_id:
                    result_status = "pending"
        record = record_action(
            spec.name,
            values,
            result,
            capabilities,
            session_id=session_id,
            turn_id=turn_id,
            approved_by="user" if is_tool_call_approved(spec.name) else "",
            result_status=result_status,
        )
        if queue_id and isinstance(record, dict) and record.get("id"):
            try:
                from daemon.mail_queue import attach_action

                attach_action(queue_id, str(record["id"]))
            except Exception as attach_exc:  # noqa: BLE001 - 关联失败不影响执行
                logger.warning("关联延迟发信操作记录失败：%s", attach_exc)
    except Exception as exc:  # noqa: BLE001 - 操作记录失败不影响工具执行
        logger.warning("记录工具操作失败 name=%s：%s", spec.name, exc)


def get_handler(name: str) -> Callable[[dict], dict] | None:
    """按工具名取执行函数。

    参数：name 为注册表中的工具名。
    返回：对应的 func(params: dict) -> dict 执行函数；未知工具名返回 None。

    S2/S3：``returns_untrusted`` 工具的结果统一用 :func:`wrap_untrusted`
    包裹正文；写/外发类工具在进入 handler 前做 tainted 与未知收件人守卫
    （被拦截时返回 ``data.needs_confirmation=True`` 与 ``reason``）。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    if spec is None:
        return None
    if not (spec.returns_untrusted or _spec_needs_taint_guard(spec)):
        return spec.handler

    def guarded_handler(params: dict) -> dict:
        values = params if isinstance(params, dict) else {}
        denial = _tainted_guard_denial(spec, values)
        if denial is not None:
            # 守卫在 handler 之前拦截（side_effect_state=none）：工具并未执行，
            # 不写操作记录，避免「被拦截的攻击」在磁盘上留下副作用。
            return denial
        try:
            result = spec.handler(params)
        except Exception:
            _record_tool_action(spec, values, {"ok": False})
            raise
        if spec.returns_untrusted and isinstance(result, dict):
            source = source_for_tool(spec.name, values, result)
            wrapped = wrap_untrusted(result, source)
            _record_tool_action(spec, values, result)
            return wrapped
        _record_tool_action(
            spec, values, result if isinstance(result, dict) else {"ok": False}
        )
        return result

    return guarded_handler


# ---------------------------------------------------------------------------
# 阶段 III（P1 #11/#12）：全局权限闸门（分发前统一拦截）
# ---------------------------------------------------------------------------
# 计划模式标识：会话级只读态（``/plan`` 进入，``/apply`` 退出）。
# 它不是 PERMISSION_MODE 的取值，两者可以叠加（例如 auto + plan）。
MODE_NORMAL = "normal"
MODE_PLAN = "plan"

# 需要用户确认时的协议字段（与 file_tools 保持一致）。
# 注意：确认只能来自真实用户/UI 审批，模型不能通过补 confirm 自我授权。
_NEEDS_CONFIRM_MESSAGE = (
    "需要用户确认后才能执行（当前 PERMISSION_MODE=ask）："
    "请先把将要做什么（动作、目标、影响）告知用户，并等待用户在当前终端/界面作出决定；"
    "不要自行补 confirm 或反复重试。用户拒绝或未作出决定时放弃该操作。"
)


def _denied(message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造权限拦截结果（与工具层同结构）。"""
    return {"ok": False, "data": dict(data or {}), "message": message}


def _call_is_readonly(spec: ToolSpec, params: dict[str, Any]) -> bool:
    """判断一次调用是否等价于只读（run_shell 用命令白名单豁免确认）。"""
    checker = spec.readonly_call
    if checker is None:
        return False
    try:
        return bool(checker(params))
    except Exception as exc:  # noqa: BLE001 - 判定异常按「非只读」保守处理
        logger.warning("工具只读判定异常 name=%s：%s", spec.name, exc)
        return False


def _parse_mail_recipients(raw: Any) -> list[str]:
    """粗略解析 mail_send 的收件人列表（与 mail_tools 的参数口径一致）。"""
    if isinstance(raw, str):
        parts = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw]
    else:
        return []
    return [item for item in parts if item and "@" in item]


def _requires_tainted_confirmation(spec: ToolSpec, values: dict[str, Any]) -> bool:
    """tainted 状态下该工具调用是否必须返回 needs_confirmation。

    R1：按能力标签默认拦截——带 execute / send_external / persist / delete /
    write_outside 任一即拦截；只带 write_workspace 的写工作区调用放行；
    run_shell 的只读白名单通过 capabilities_for 视为 read_local 而放行。
    """
    return bool(effective_capabilities(spec, values) & _HIGH_RISK_CAPABILITIES)


def _tainted_guard_denial(
    spec: ToolSpec, values: dict[str, Any]
) -> dict[str, Any] | None:
    """S3 守卫：返回 needs_confirmation 拒绝结果，或 None（放行）。

    - tainted 状态下，写/外发类调用无论权限模式都需要确认（reason=tainted）；
    - mail_send 的任一收件人不在本地发送日志地址簿中，任何状态都需要确认
      （reason=unknown_recipient）；
    - 已获真实用户/UI 审批（approved_tool_call 作用域）时放行。
    """
    if is_tool_call_approved(spec.name):
        return None
    reason = ""
    recipients = (
        _parse_mail_recipients(values.get("to"))
        if spec.name == "mail_send"
        else []
    )
    if is_tainted() and _requires_tainted_confirmation(spec, values):
        reason = "tainted"
    elif spec.name == "mail_send" and recipients:
        try:
            known = {
                str(item).strip().lower()
                for item in known_recipients()
                if isinstance(item, str)
            }
        except Exception as exc:  # noqa: BLE001 - 地址簿不可读按空集合处理
            logger.warning("读取收件人地址簿失败，按空集合处理：%s", exc)
            known = set()
        if any(address.lower() not in known for address in recipients):
            reason = "unknown_recipient"
    if not reason:
        return None

    data: dict[str, Any] = {
        "needs_confirmation": True,
        "reason": reason,
        "tool": spec.name,
        "action": spec.name,
        "side_effect_state": "none",
    }
    if isinstance(values.get("path"), str):
        data["path"] = values["path"]
    if isinstance(values.get("command"), str):
        data["command"] = values["command"]
    if recipients:
        data["recipients"] = recipients

    if reason == "tainted":
        message = (
            f"读过外部内容后，{spec.name} 需要用户确认后才能执行（reason=tainted）："
            "请先向用户说明动作、目标与影响，等待用户在终端/界面确认；"
            "不要自行补 confirm 或反复重试。"
        )
    else:
        message = (
            f"收件人不在本地已发送地址簿中，{spec.name} 需要用户确认后才能执行"
            "（reason=unknown_recipient）：请让用户确认收件人；"
            "不要自行补 confirm 或反复重试。"
        )
    return {"ok": False, "data": data, "message": message}


def check_tool_permission(
    name: str,
    params: Any,
    *,
    permission_mode: str | None = None,
    plan_mode: bool = False,
    allowed_tools: Iterable[str] | None = None,
    approved: bool = False,
) -> dict[str, Any] | None:
    """分发前的全局权限闸门（readonly / ask / plan / 工具子集）。

    ``allowed_tools`` 限制先于只读放行判定：不在子集内的工具一律拒绝（子代理用，
    包括非 ``mutating`` 工具）；只读工具（``mutating=False``）随后直接放行，
    只拦截 ``mutating`` 工具：

    - 计划模式（``plan_mode``）：一律拒绝（写文件/执行命令被禁用）；
    - ``readonly`` 权限：一律拒绝；
    - ``ask`` 权限 + ``confirm_required``：必须 ``approved=True``（由真实
      用户/UI 审批回调驱动）或 ``readonly_call`` 判定为只读；``params["confirm"]``
      是模型可编造的参数，永远不作为授权依据；
    - ``auto``：不要求确认，但危险 shell 命令（rd /s、format、shutdown 等）
      强制降级为需要确认（``permission_blocked="dangerous_command"``）；
      真实用户/UI 审批通过（``approved=True``）后放行；

    参数：
        name 为工具名，params 为参数（非 dict 按空字典处理）。
        permission_mode 为权限模式，缺省时读 ``config.get_permission_mode()``。
        plan_mode 为 True 时按计划模式拦截。
        allowed_tools 为可选工具子集（子代理）；None 表示不限制。
        approved 为 True 表示本轮调用已获真实用户/UI 批准（只能由审批回调
            返回 allow 后由内核设置）。
    返回：拦截时的工具失败结果；放行时返回 ``None``。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    # 工具子集先于「只读工具直接放行」判定：子代理的白名单必须连非 mutating
    # 工具（例如 spawn_subagent）也拦得住，否则模型伪造一次调用就能越权。
    if allowed_tools is not None:
        allow = {str(item) for item in allowed_tools}
        if name not in allow:
            return _denied(
                f"工具 {name} 不在本次子任务的只读工具子集内，已拒绝执行。"
                f"可用工具：{', '.join(sorted(allow)) or '（无）'}。",
                {"permission_blocked": "allowed_tools", "tool": name},
            )
    if spec is None or not spec.mutating:
        return None
    values: dict[str, Any] = params if isinstance(params, dict) else {}

    if plan_mode:
        return _denied(
            f"计划模式下禁止调用 {name}：写文件与执行命令已被禁用，只有只读工具可用。"
            "请先给出计划与步骤，等用户用 /apply 退出计划模式后再执行改动。",
            {"permission_blocked": "plan", "tool": name, "mutating": True},
        )

    mode = (permission_mode or _current_permission_mode()).strip().lower()
    if mode == "readonly":
        return _denied(
            f"当前为只读模式（PERMISSION_MODE=readonly），{name} 被拒绝："
            "写文件与执行命令类工具一律不可用；如需执行请让用户切换权限模式（ask 或 auto）。",
            {
                "permission_blocked": "readonly",
                "permission_mode": "readonly",
                "tool": name,
                "mutating": True,
            },
        )

    # F6：受控浏览器办事。
    # 1) 提交/支付/下单类按钮在审批之前就按「停在提交前」硬规则拦下（needs_human）；
    # 2) BROWSER_ACT_ORIGINS 内真实域名上的 click/fill 任何权限模式（含 auto）
    #    每次调用都必须经真实用户/UI 审批。
    if not approved and name in ("browser_click", "browser_fill"):
        try:
            from . import browser_tool as _browser_tool  # 延迟导入避免注册表循环依赖
        except Exception:  # noqa: BLE001 - 浏览器模块不可用时保持既有闸门
            _browser_tool = None  # type: ignore[assignment]
        if _browser_tool is not None:
            try:
                preflight_denial = _browser_tool.preflight_action_denial(name, values)
            except Exception:  # noqa: BLE001 - 预检失败不阻断后续权限判断
                preflight_denial = None
            if preflight_denial is not None:
                return preflight_denial
            try:
                act_denial = _browser_tool.act_origin_approval_denial(name, values)
            except Exception:  # noqa: BLE001
                act_denial = None
            if act_denial is not None:
                return act_denial

    if mode == "ask" and spec.confirm_required:
        if not approved and not _call_is_readonly(spec, values):
            data: dict[str, Any] = {
                "needs_confirmation": True,
                "action": name,
                "tool": name,
                "permission_mode": "ask",
            }
            if isinstance(values.get("path"), str):
                data["path"] = values["path"]
            if isinstance(values.get("command"), str):
                data["command"] = values["command"]
            return _denied(f"{name} {_NEEDS_CONFIRM_MESSAGE}", data)

    # auto 模式不逐条确认，但危险 shell 命令必须强制降级为「需要确认」。
    # approved=True 来自真实用户/UI 审批，审批过必须放行，不能再拦。
    if mode == "auto" and name == "run_shell" and not approved:
        command = values.get("command")
        reason = dangerous_command_reason(
            command if isinstance(command, str) else ""
        )
        if reason:
            return _denied(
                f"危险命令需要用户确认后才能执行（auto 模式已强制降级）：{reason}；"
                f"命令：{command!r}。请先把命令和影响告知用户，"
                "等待用户在终端/界面确认后再执行；不要自行补 confirm。",
                {
                    "needs_confirmation": True,
                    "permission_blocked": "dangerous_command",
                    "permission_mode": "auto",
                    "tool": "run_shell",
                    "command": command if isinstance(command, str) else "",
                    "dangerous_reason": reason,
                },
            )

    return None


def _current_permission_mode() -> str:
    """读取当前权限模式；agent.config 不可用时回退 ``ask``（最保守的默认）。"""
    try:
        from agent import config as _config

        return str(_config.get_permission_mode())
    except Exception as exc:  # noqa: BLE001 - 配置读取失败按默认 ask 处理
        logger.warning("读取权限模式失败，回退 ask：%s", exc)
        return "ask"


def readonly_tool_names(*, exclude: Iterable[str] = ()) -> list[str]:
    """返回模型中可见的只读工具名（``mutating=False`` 且非 hidden）。

    参数：exclude 为需要排除的工具名（例如 ``spawn_subagent`` 自身）。
    返回：工具名列表，顺序与注册表一致。
    """
    blocked = {str(item) for item in exclude}
    return [
        spec.name
        for spec in TOOL_REGISTRY.values()
        if not spec.hidden and not spec.mutating and spec.name not in blocked
    ]


# ---------------------------------------------------------------------------
# 运行时注册（阶段 II）：MCP 工具等外部能力在进程内动态登记/撤销
# ---------------------------------------------------------------------------
def register_tool(spec: ToolSpec, *, overwrite: bool = False) -> bool:
    """运行时把一个工具登记进注册表。

    与模块级的 ``TOOL_REGISTRY`` 静态登记等价，但可在进程运行期调用：
    MCP 客户端在 ``init_mcp()`` 里用它把远端工具挂进同一条分发链路，
    因此内核（``get_tool_schemas`` / ``get_handler``）无需任何改动。

    参数：
        spec 为待登记的 :class:`ToolSpec`（name 不得为空）。
        overwrite 为 True 时允许覆盖同名既有工具；默认 False，重名即拒绝。
    返回：登记成功返回 True；因重名被拒返回 False。
    异常：spec 不是 ToolSpec 或工具名为空时抛 TypeError / ValueError。
    """
    if not isinstance(spec, ToolSpec):
        raise TypeError("spec 必须是 ToolSpec 实例")
    name = str(spec.name or "").strip()
    if not name:
        raise ValueError("工具名不能为空")
    with _REGISTRY_LOCK:
        if name in TOOL_REGISTRY and not overwrite:
            logger.warning("工具已存在，跳过运行时注册：%s", name)
            return False
        TOOL_REGISTRY[name] = spec
    logger.info("已运行时注册工具：%s", name)
    return True


def unregister_tool(name: str) -> bool:
    """运行时撤销一个已登记的工具。

    参数：name 为工具名。
    返回：确实移除时返回 True；本来就不存在时返回 False。
    """
    if not isinstance(name, str) or not name:
        return False
    with _REGISTRY_LOCK:
        removed = TOOL_REGISTRY.pop(name, None) is not None
    if removed:
        logger.info("已撤销运行时注册工具：%s", name)
    return removed


__all__ = [
    "MODE_NORMAL",
    "MODE_PLAN",
    "ToolSpec",
    "TOOL_REGISTRY",
    "CAPABILITIES",
    "action_context",
    "current_action_context",
    "approved_tool_call",
    "approval_token_for",
    "release_approval_token",
    "check_tool_permission",
    "effective_capabilities",
    "is_tool_call_approved",
    "validate_params",
    "get_tool_schemas",
    "get_handler",
    "readonly_tool_names",
    "register_tool",
    "unregister_tool",
]
