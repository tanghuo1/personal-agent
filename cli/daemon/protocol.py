"""桌面端协议 v1：信封、事件名与校验。

协议只定义**线上形状**，不依赖 agent/cli，也不做 I/O；daemon 负责传输，
前端按同一份定义实现。所有消息都是 UTF-8 JSON 对象，``type`` 字段决定形状。

客户端 → 服务端：``hello`` / ``prompt`` / ``abort`` / ``approval.respond``
服务端 → 客户端：``welcome`` / ``snapshot`` / ``receipt`` / ``event`` /
``approval.request`` / ``error``

事件以 ``seq`` 单调递增（每个会话独立），先落库再广播；重连时客户端带
``lastSeq``，服务端只补缺失事件。
"""

from __future__ import annotations

import json
import time
from typing import Any, Final

PROTOCOL_VERSION: Final = 1

# ---------------------------------------------------------------------------
# 消息类型
# ---------------------------------------------------------------------------
CLIENT_HELLO: Final = "hello"
CLIENT_PROMPT: Final = "prompt"
CLIENT_ABORT: Final = "abort"
CLIENT_APPROVAL_RESPOND: Final = "approval.respond"
CLIENT_SUBSCRIBE: Final = "subscribe"
CLIENT_UNSUBSCRIBE: Final = "unsubscribe"

SERVER_WELCOME: Final = "welcome"
SERVER_SNAPSHOT: Final = "snapshot"
SERVER_RECEIPT: Final = "receipt"
SERVER_EVENT: Final = "event"
SERVER_APPROVAL_REQUEST: Final = "approval.request"
SERVER_ERROR: Final = "error"

CLIENT_TYPES: Final = frozenset(
    {
        CLIENT_HELLO,
        CLIENT_PROMPT,
        CLIENT_ABORT,
        CLIENT_APPROVAL_RESPOND,
        CLIENT_SUBSCRIBE,
        CLIENT_UNSUBSCRIBE,
    }
)
SERVER_TYPES: Final = frozenset(
    {
        SERVER_WELCOME,
        SERVER_SNAPSHOT,
        SERVER_RECEIPT,
        SERVER_EVENT,
        SERVER_APPROVAL_REQUEST,
        SERVER_ERROR,
    }
)

# ---------------------------------------------------------------------------
# 事件名（``type == "event"`` 的 ``name`` 字段）
# ---------------------------------------------------------------------------
EVENT_TURN_START: Final = "turn.start"
# 任务级续跑：单轮预算耗尽但任务额度未用完时，同一 turn 内自动开下一轮。
EVENT_TURN_CONTINUING: Final = "turn.continuing"
EVENT_ASSISTANT_DELTA: Final = "assistant.delta"
EVENT_ASSISTANT_DONE: Final = "assistant.done"
EVENT_REASONING_DELTA: Final = "reasoning.delta"
EVENT_TOOL_REQUESTED: Final = "tool.requested"
EVENT_TOOL_START: Final = "tool.start"
EVENT_TOOL_END: Final = "tool.end"
EVENT_APPROVAL_REQUEST: Final = "approval.request"
EVENT_APPROVAL_RESOLVED: Final = "approval.resolved"
EVENT_USAGE: Final = "usage"
EVENT_CONTEXT: Final = "context"
EVENT_ERROR: Final = "error"
EVENT_TURN_END: Final = "turn.end"
EVENT_SESSION_UPDATED: Final = "session.updated"
EVENT_SESSION_TAINTED: Final = "session.tainted"
EVENT_SCHEDULE_FIRED: Final = "schedule.fired"

EVENT_NAMES: Final = (
    EVENT_TURN_START,
    EVENT_TURN_CONTINUING,
    EVENT_ASSISTANT_DELTA,
    EVENT_ASSISTANT_DONE,
    EVENT_REASONING_DELTA,
    EVENT_TOOL_REQUESTED,
    EVENT_TOOL_START,
    EVENT_TOOL_END,
    EVENT_APPROVAL_REQUEST,
    EVENT_APPROVAL_RESOLVED,
    EVENT_USAGE,
    EVENT_CONTEXT,
    EVENT_ERROR,
    EVENT_TURN_END,
    EVENT_SESSION_UPDATED,
    EVENT_SESSION_TAINTED,
    EVENT_SCHEDULE_FIRED,
)

# ---------------------------------------------------------------------------
# 回执与错误
# ---------------------------------------------------------------------------
RECEIPT_ACCEPTED: Final = "accepted"
RECEIPT_REJECTED: Final = "rejected"
RECEIPT_VALUES: Final = frozenset({RECEIPT_ACCEPTED, RECEIPT_REJECTED})

APPROVAL_ALLOW_ONCE: Final = "allow_once"
APPROVAL_ALLOW_ALWAYS: Final = "allow_always"
APPROVAL_DENY: Final = "deny"
APPROVAL_DECISIONS: Final = frozenset(
    {APPROVAL_ALLOW_ONCE, APPROVAL_ALLOW_ALWAYS, APPROVAL_DENY}
)


def effective_approval_decision(decision: str) -> str:
    """Map a wire decision to the only grant the daemon honours.

    ``allow_always`` stays accepted on the wire for compatibility, but it has
    no persistent meaning: it is downgraded to ``allow_once``.
    """
    if decision == APPROVAL_ALLOW_ALWAYS:
        return APPROVAL_ALLOW_ONCE
    return decision

ERROR_BAD_MESSAGE: Final = "bad_message"
ERROR_BAD_TOKEN: Final = "bad_token"
ERROR_UNSUPPORTED_PROTOCOL: Final = "unsupported_protocol"
ERROR_SESSION_NOT_FOUND: Final = "session_not_found"
ERROR_BUSY: Final = "busy"
ERROR_REQUEST_ID_REUSED: Final = "request_id_reused"
ERROR_INTERNAL: Final = "internal"

CAPABILITIES: Final = (
    "stream",
    "reasoning",
    "tool_events",
    "approval",
    "abort",
    "replay",
)


class ProtocolError(ValueError):
    """消息形状不合法；``code`` 直接回给客户端。"""

    def __init__(self, message: str, code: str = ERROR_BAD_MESSAGE) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 构造器
# ---------------------------------------------------------------------------
def hello(token: str, *, client: str = "desktop") -> dict[str, Any]:
    return {"type": CLIENT_HELLO, "protocol": PROTOCOL_VERSION, "token": token, "client": client}


def welcome(
    runtime_id: str, epoch: int, *, capabilities: tuple[str, ...] = CAPABILITIES
) -> dict[str, Any]:
    return {
        "type": SERVER_WELCOME,
        "protocol": PROTOCOL_VERSION,
        "runtimeId": runtime_id,
        "epoch": int(epoch),
        "capabilities": list(capabilities),
    }


def snapshot(
    session_id: str,
    *,
    state_version: int = 0,
    last_seq: int = 0,
    is_streaming: bool = False,
    pending_approvals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "type": SERVER_SNAPSHOT,
        "sessionId": session_id,
        "stateVersion": int(state_version),
        "lastSeq": int(last_seq),
        "isStreaming": bool(is_streaming),
        "pendingApprovals": list(pending_approvals or []),
    }


def prompt(
    request_id: str,
    session_id: str,
    text: str,
    *,
    mode: str = "normal",
    permission: str | None = None,
) -> dict[str, Any]:
    return {
        "type": CLIENT_PROMPT,
        "requestId": request_id,
        "sessionId": session_id,
        "text": text,
        "mode": mode,
        "permission": permission,
    }


def abort(request_id: str, session_id: str) -> dict[str, Any]:
    return {"type": CLIENT_ABORT, "requestId": request_id, "sessionId": session_id}


def subscribe(session_id: str, last_seq: int = 0) -> dict[str, Any]:
    return {
        "type": CLIENT_SUBSCRIBE,
        "sessionId": session_id,
        "lastSeq": int(last_seq),
    }


def unsubscribe(session_id: str) -> dict[str, Any]:
    return {"type": CLIENT_UNSUBSCRIBE, "sessionId": session_id}


def approval_response(approval_id: str, decision: str) -> dict[str, Any]:
    return {"type": CLIENT_APPROVAL_RESPOND, "id": approval_id, "decision": decision}


def receipt(
    request_id: str,
    status: str,
    *,
    message: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": SERVER_RECEIPT, "requestId": request_id, "status": status}
    if message:
        payload["message"] = message
    if session_id:
        payload["sessionId"] = session_id
    return payload


def event(
    seq: int,
    turn_id: str,
    name: str,
    data: dict[str, Any] | None = None,
    *,
    ts: float | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": SERVER_EVENT,
        "seq": int(seq),
        "turnId": turn_id,
        "name": name,
        "ts": float(time.time() if ts is None else ts),
        "data": dict(data or {}),
    }
    if session_id is not None:
        payload["sessionId"] = session_id
    return payload


def approval_request(
    approval_id: str,
    tool: str,
    params: dict[str, Any] | None = None,
    *,
    risk: str | None = None,
    session_id: str | None = None,
    preview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": SERVER_APPROVAL_REQUEST,
        "id": approval_id,
        "tool": tool,
        "params": dict(params or {}),
    }
    if risk:
        payload["risk"] = risk
    if session_id:
        payload["sessionId"] = session_id
    if preview is not None:
        payload["preview"] = dict(preview)
    return payload


def error(code: str, message: str, *, request_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": SERVER_ERROR, "code": code, "message": message}
    if request_id:
        payload["requestId"] = request_id
    return payload


# ---------------------------------------------------------------------------
# 编解码与校验
# ---------------------------------------------------------------------------
def dumps(message: dict[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def loads(raw: str | bytes) -> dict[str, Any]:
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        message = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"消息不是合法 JSON：{exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("消息必须是 JSON 对象")
    return message


def _require(message: dict[str, Any], key: str, typ: type | tuple[type, ...]) -> Any:
    if key not in message:
        raise ProtocolError(f"缺少字段 {key!r}")
    value = message[key]
    bool_as_number = isinstance(value, bool) and (
        typ is int or (isinstance(typ, tuple) and int in typ)
    )
    if not isinstance(value, typ) or bool_as_number:
        raise ProtocolError(f"字段 {key!r} 类型不合法：{type(value).__name__}")
    return value


def validate_client_message(message: dict[str, Any]) -> dict[str, Any]:
    """校验客户端消息；返回原对象，非法时抛 :class:`ProtocolError`。"""
    mtype = message.get("type")
    if mtype not in CLIENT_TYPES:
        raise ProtocolError(f"未知客户端消息类型：{mtype!r}")

    if mtype == CLIENT_HELLO:
        protocol = _require(message, "protocol", int)
        if protocol != PROTOCOL_VERSION:
            raise ProtocolError(
                f"不支持协议版本 {protocol}，本端为 {PROTOCOL_VERSION}",
                ERROR_UNSUPPORTED_PROTOCOL,
            )
        _require(message, "token", str)
        _require(message, "client", str)
        session_id = message.get("sessionId")
        if session_id is not None and not isinstance(session_id, str):
            raise ProtocolError("hello.sessionId 必须是字符串")
        last_seq = message.get("lastSeq")
        if last_seq is not None:
            if not isinstance(last_seq, int) or isinstance(last_seq, bool) or last_seq < 0:
                raise ProtocolError("hello.lastSeq 必须是非负整数")
    elif mtype == CLIENT_PROMPT:
        _require(message, "requestId", str)
        _require(message, "sessionId", str)
        _require(message, "text", str)
        model = message.get("model")
        if model is not None and (
            not isinstance(model, str) or not model.strip()
        ):
            raise ProtocolError("prompt.model 必须是非空字符串")
        mode = message.get("mode", "normal")
        if mode not in ("normal", "plan"):
            raise ProtocolError(f"非法 mode：{mode!r}")
        permission = message.get("permission")
        if permission is not None and permission not in ("readonly", "ask", "auto"):
            raise ProtocolError(f"非法 permission：{permission!r}")
    elif mtype == CLIENT_ABORT:
        _require(message, "requestId", str)
        _require(message, "sessionId", str)
    elif mtype == CLIENT_SUBSCRIBE:
        _require(message, "sessionId", str)
        last_seq = message.get("lastSeq", 0)
        if not isinstance(last_seq, int) or isinstance(last_seq, bool) or last_seq < 0:
            raise ProtocolError("subscribe.lastSeq 必须是非负整数")
    elif mtype == CLIENT_UNSUBSCRIBE:
        _require(message, "sessionId", str)
    else:  # approval.respond
        _require(message, "id", str)
        decision = _require(message, "decision", str)
        if decision not in APPROVAL_DECISIONS:
            raise ProtocolError(f"非法审批决定：{decision!r}")
    return message


def validate_server_message(message: dict[str, Any]) -> dict[str, Any]:
    """校验服务端消息；返回原对象，非法时抛 :class:`ProtocolError`。"""
    mtype = message.get("type")
    if mtype not in SERVER_TYPES:
        raise ProtocolError(f"未知服务端消息类型：{mtype!r}")

    if mtype == SERVER_WELCOME:
        _require(message, "protocol", int)
        _require(message, "runtimeId", str)
        _require(message, "epoch", int)
        caps = _require(message, "capabilities", list)
        if not all(isinstance(item, str) for item in caps):
            raise ProtocolError("capabilities 必须是字符串数组")
    elif mtype == SERVER_SNAPSHOT:
        _require(message, "sessionId", str)
        _require(message, "stateVersion", int)
        _require(message, "lastSeq", int)
        _require(message, "isStreaming", bool)
        if not isinstance(message.get("pendingApprovals"), list):
            raise ProtocolError("pendingApprovals 必须是数组")
    elif mtype == SERVER_RECEIPT:
        _require(message, "requestId", str)
        status = _require(message, "status", str)
        if status not in RECEIPT_VALUES:
            raise ProtocolError(f"非法回执状态：{status!r}")
        session_id = message.get("sessionId")
        if session_id is not None and not isinstance(session_id, str):
            raise ProtocolError("receipt.sessionId 必须是字符串")
    elif mtype == SERVER_EVENT:
        seq = _require(message, "seq", int)
        if seq < 1:
            raise ProtocolError("seq 必须从 1 开始")
        _require(message, "turnId", str)
        _require(message, "sessionId", str)
        name = _require(message, "name", str)
        if name not in EVENT_NAMES:
            raise ProtocolError(f"未知事件名：{name!r}")
        _require(message, "ts", (int, float))
        if not isinstance(message.get("data"), dict):
            raise ProtocolError("event.data 必须是对象")
    elif mtype == SERVER_APPROVAL_REQUEST:
        _require(message, "id", str)
        _require(message, "tool", str)
        session_id = message.get("sessionId")
        if session_id is not None and not isinstance(session_id, str):
            raise ProtocolError("approval.sessionId 必须是字符串")
        if not isinstance(message.get("params"), dict):
            raise ProtocolError("approval.params 必须是对象")
        preview = message.get("preview")
        if preview is not None and not isinstance(preview, dict):
            raise ProtocolError("approval.preview 必须是对象")
    else:  # error
        _require(message, "code", str)
        _require(message, "message", str)
    return message
