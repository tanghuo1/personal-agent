"""Runtime 辅助类型与校验（由 :mod:`daemon.runtime` 集中 re-export）。"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.llm import (
    AUTH_ERROR_MESSAGE,
    GATEWAY_ERROR_MESSAGE,
    GENERIC_ERROR_MESSAGE,
    TIMEOUT_ERROR_MESSAGE,
)
from tools import patch_tool

from . import protocol

logger = logging.getLogger("daemon.runtime")


# ``agent.llm`` 把连接/超时/鉴权异常都转成固定兜底文案返回（异常不会冒泡到
# 调用方），所以 daemon 只能按这些文案识别“本轮其实失败了”，避免把错误
# 回复当成正常 done 展示给用户。文案来自 agent.llm，不在此处另写字面量。
_MODEL_ERROR_CODES: dict[str, str] = {
    GENERIC_ERROR_MESSAGE: "model_unavailable",
    GATEWAY_ERROR_MESSAGE: "model_unavailable",
    AUTH_ERROR_MESSAGE: "model_unavailable",
    TIMEOUT_ERROR_MESSAGE: "model_timeout",
}


def _model_error_code(reply: str) -> str | None:
    """识别模型失败兜底文案并返回 error_code；正常回复返回 ``None``。"""
    return _MODEL_ERROR_CODES.get((reply or "").strip())


#: 终态：模型重试后仍没有输出任何内容（不是 done，也不是预算暂停）。
STATUS_EMPTY_REPLY = "empty_reply"


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RESERVED_SESSION_IDS = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

# Cheap risk classification shown to the client with the approval request.
_TOOL_RISK: dict[str, str] = {
    "run_shell": "high",
    "write_file": "medium",
    "edit_file": "medium",
}


def _approval_preview(name: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """Build a bounded, read-only preview for reviewable approvals.

    apply_patch 与 F6 的 browser_click/browser_fill 有规范化预览；任何失败都
    不阻断审批流程（客户端可回退到原始参数，浏览器预览绝不解析 value_secret）。
    """
    if name == patch_tool.ACTION_APPLY_PATCH:
        try:
            return patch_tool.approval_preview(params)
        except Exception:  # noqa: BLE001 - preview must never block an approval
            logger.warning("生成 %s 审批预览失败", name, exc_info=True)
            return None
    if name in ("browser_click", "browser_fill"):
        try:
            from tools import browser_tool

            return browser_tool.approval_preview(name, params)
        except Exception:  # noqa: BLE001 - preview must never block an approval
            logger.warning("生成 %s 审批预览失败", name, exc_info=True)
            return None
    try:
        from tools import approval_previews

        preview = approval_previews.build_approval_preview(name, params)
        if preview is not None:
            return preview
    except Exception:  # noqa: BLE001 - preview must never block an approval
        logger.warning("生成 %s 审批预览失败", name, exc_info=True)
    return None


def validate_session_id(session_id: str) -> str:
    """Reject empty, traversal, reserved-device, and overlong session ids."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("sessionId must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    if session_id.lower() in _RESERVED_SESSION_IDS:
        raise ValueError("sessionId is a reserved Windows device name")
    return session_id


class BusyError(RuntimeError):
    pass


class RequestConflictError(RuntimeError):
    """A requestId was reused with a different request payload.

    Only an exact resend of the same prompt/mode/model/permission may be
    answered with the existing turn. Anything else is a client bug: returning
    the old run would silently discard the new prompt, so the transport
    rejects the receipt and reports ``request_id_reused`` (HTTP-equivalent
    409) instead.
    """

    code = protocol.ERROR_REQUEST_ID_REUSED
    status_code = 409

    def __init__(self, session_id: str, request_id: str) -> None:
        super().__init__(
            f"requestId {request_id!r} was already used with a different payload"
        )
        self.session_id = session_id
        self.request_id = request_id


def request_fingerprint(
    text: str,
    *,
    mode: str = "normal",
    model: str | None = None,
    permission_mode: str | None = None,
) -> str:
    """Normalized JSON identifying the payload behind a requestId.

    The *requested* fields are hashed (not resolved defaults), so prefixing a
    request with a version keeps future fingerprint changes distinguishable.
    Turns persisted before this column existed keep ``NULL`` and are matched
    by requestId alone (see ``Runtime._existing_turn``).
    """
    return json.dumps(
        {
            "version": 1,
            "prompt": text,
            "mode": mode,
            "model": model,
            "permission": permission_mode,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


class TurnCancelled(BaseException):
    """Control flow that passes through callback Exception-safe wrappers."""


def release_unused_approval_token(name: str, token: str | None) -> None:
    """A8：审批未把令牌交回内核时立即丢弃一次性绑定（失败不阻断主流程）。"""
    if not isinstance(token, str) or not token:
        return
    try:
        from tools import registry

        registry.release_approval_token(name, token)
    except Exception:  # noqa: BLE001 - 清理失败不影响主流程
        logger.warning("释放审批令牌绑定失败 name=%s", name)


@dataclass
class ActiveTurn:
    id: str
    request_id: str
    session_id: str
    cancel: threading.Event
    # R18：由助手创建的定时任务触发的回合。强制 ask 模式并在需要确认时
    # 把工具调用送入审批队列、写一条通知。
    schedule_id: str | None = None
    agent_schedule: bool = False

