"""Thread-based pending approvals for the blocking agent worker."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import protocol


@dataclass
class PendingApproval:
    id: str
    tool: str
    params: dict[str, Any]
    denial: dict[str, Any]
    session_id: str | None = None
    turn_id: str | None = None
    decision: str | None = None
    preview: dict[str, Any] | None = None
    ready: threading.Event = field(default_factory=threading.Event, repr=False)

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "id": self.id,
            "sessionId": self.session_id,
            "turnId": self.turn_id,
            "tool": self.tool,
            "params": dict(self.params),
            "denial": dict(self.denial),
            "decision": self.decision,
        }
        if self.preview is not None:
            payload["preview"] = dict(self.preview)
        return payload


class ApprovalRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: dict[str, PendingApproval] = {}

    def create(
        self,
        tool: str,
        params: dict[str, Any] | None = None,
        denial: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        approval_id: str | None = None,
        preview: dict[str, Any] | None = None,
    ) -> PendingApproval:
        item = PendingApproval(
            approval_id or uuid.uuid4().hex,
            tool,
            dict(params or {}),
            dict(denial or {}),
            session_id,
            turn_id,
            preview=dict(preview) if preview is not None else None,
        )
        with self._lock:
            self._pending[item.id] = item
        return item

    register = create

    def wait(self, approval_id: str, timeout: float = 60.0) -> str:
        with self._lock:
            item = self._pending.get(approval_id)
        if item is None:
            return protocol.APPROVAL_DENY
        if not item.ready.wait(timeout):
            decision = protocol.APPROVAL_DENY
        else:
            decision = item.decision or protocol.APPROVAL_DENY
        with self._lock:
            self._pending.pop(approval_id, None)
        return decision

    def resolve(self, approval_id: str, decision: str) -> bool:
        if decision not in protocol.APPROVAL_DECISIONS:
            raise ValueError(f"Unknown approval decision: {decision}")
        with self._lock:
            item = self._pending.get(approval_id)
            if item is None:
                return False
            item.decision = decision
            item.ready.set()
        return True

    def get(self, approval_id: str) -> PendingApproval | None:
        with self._lock:
            return self._pending.get(approval_id)

    def pending(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._pending.values())
        return [
            item.as_dict() for item in items
            if session_id is None or item.session_id == session_id
        ]


ApprovalManager = ApprovalRegistry
