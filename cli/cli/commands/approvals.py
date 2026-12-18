"""D6 审批中心命令：查看 / 批准 / 拒绝 / 清理待审批操作。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .base import CommandContext, CommandOutcome, _error_text


APPROVALS_FILENAME = "approvals.json"
_APPROVALS_USAGE = (
    "用法：/approvals | /approvals allow <id|序号> | "
    "/approvals deny <id|序号> | /approvals clear"
)
_RESOLVED_STATUSES = frozenset(
    {"resolved", "allowed", "denied", "done", "cancelled", "canceled"}
)


def _approvals_path() -> Path:
    """审批记录 JSON 文件路径：``DATA_DIR/approvals.json``。"""
    from agent.memory.paths import data_dir

    return data_dir() / APPROVALS_FILENAME


def _record_id(item: dict[str, Any]) -> str:
    """兼容 daemon registry 与 JSON 文件里的 id 字段。"""
    for key in ("id", "approvalId", "approval_id"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _record_session(item: dict[str, Any]) -> str:
    """审批所属会话；缺失显示 ``-``。"""
    for key in ("sessionId", "session_id", "session"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "-"


def _record_params(item: dict[str, Any]) -> dict[str, Any]:
    """审批参数；兼容 params / arguments 两种字段名。"""
    for key in ("params", "arguments"):
        value = item.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _record_risk(item: dict[str, Any]) -> str:
    """风险等级；优先顶层 risk，其次参数 / denial 里的声明，缺失为 unknown。"""
    denial = item.get("denial")
    denial_risk = denial.get("risk") if isinstance(denial, dict) else None
    for value in (
        item.get("risk"),
        _record_params(item).get("risk"),
        denial_risk,
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "unknown"


def _is_pending_record(item: dict[str, Any]) -> bool:
    """判断一条审批记录是否仍未处理。"""
    status = item.get("status")
    normalized = status.strip().lower() if isinstance(status, str) else ""
    if normalized in _RESOLVED_STATUSES:
        return False
    if normalized == "pending":
        return True
    decision = item.get("decision")
    return not (isinstance(decision, str) and decision.strip())


def _approval_detail(item: dict[str, Any]) -> str:
    """列表里的第二行：命令 / 路径 / 链接 / 其它参数。"""
    params = _record_params(item)
    command = params.get("command") or item.get("command")
    if isinstance(command, str) and command.strip():
        return f"命令：{command.strip()}"
    path = params.get("path") or item.get("path")
    if isinstance(path, str) and path.strip():
        return f"路径：{path.strip()}"
    url = params.get("url") or item.get("url")
    if isinstance(url, str) and url.strip():
        return f"链接：{url.strip()}"
    if params:
        return "参数：" + json.dumps(params, ensure_ascii=False, sort_keys=True)
    return ""


def _format_approvals(items: list[dict[str, Any]]) -> str:
    """把待审批列表格式化成 /approvals 的文本。"""
    if not items:
        return "没有待审批的操作"
    lines = [f"待审批 {len(items)} 项："]
    for index, item in enumerate(items, start=1):
        approval_id = _record_id(item) or "?"
        tool = str(item.get("tool") or item.get("name") or "unknown")
        lines.append(
            f"  [{index}] {approval_id}  {tool}  "
            f"会话 {_record_session(item)}  风险 {_record_risk(item)}"
        )
        detail = _approval_detail(item)
        if detail:
            lines.append(f"      {detail}")
    return "\n".join(lines)


class _JsonApprovalStore:
    """基于 ``DATA_DIR/approvals.json`` 的简易审批存储（daemon 不在线时使用）。

    文件结构：``{"approvals": [{"id", "tool", "session_id", "risk",
    "params", "status", "decision", "created_at"}, ...]}``；也接受顶层直接是
    数组的旧格式。读失败按空列表处理，写失败抛给调用方转可读提示。
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _approvals_path()

    def _load(self) -> list[dict[str, Any]]:
        from agent.memory.paths import read_json

        raw = read_json(self._path, [])
        if isinstance(raw, dict):
            for key in ("approvals", "items", "pending"):
                candidate = raw.get(key)
                if isinstance(candidate, list):
                    return [item for item in candidate if isinstance(item, dict)]
            return []
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    def _save(self, records: list[dict[str, Any]]) -> None:
        from agent.memory.paths import write_json_atomic

        write_json_atomic(self._path, {"approvals": records})

    def list(self) -> list[dict[str, Any]]:
        """返回全部记录（含已解决项），由调用方筛选 pending。"""
        return self._load()

    def resolve(self, approval_id: str, decision: str) -> bool:
        """把指定待审批项标记为 allowed / denied；找不到或已解决返回 False。"""
        records = self._load()
        target: dict[str, Any] | None = None
        for item in records:
            if _record_id(item) == approval_id and _is_pending_record(item):
                target = item
                break
        if target is None:
            return False

        from agent.memory.paths import now_iso

        status = "allowed" if decision == "allow" else "denied"
        target["status"] = status
        target["decision"] = status
        target["resolved_at"] = now_iso()
        self._save(records)
        return True

    def clear_resolved(self) -> int:
        """删除全部已解决记录，返回删除条数。"""
        records = self._load()
        pending = [item for item in records if _is_pending_record(item)]
        removed = len(records) - len(pending)
        if removed:
            self._save(pending)
        return removed


class _RegistryApprovalStore:
    """把 daemon 的 ``ApprovalRegistry`` 包装成与 JSON 存储一致的接口。"""

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._registry.pending()]

    def resolve(self, approval_id: str, decision: str) -> bool:
        item = self._registry.get(approval_id)
        if item is None or getattr(item, "decision", None):
            return False
        from daemon import protocol

        mapped = (
            protocol.APPROVAL_ALLOW_ONCE
            if decision == "allow"
            else protocol.APPROVAL_DENY
        )
        return bool(self._registry.resolve(approval_id, mapped))

    def clear_resolved(self) -> int:
        """已解决项通过 ``wait(0)`` 从注册表移除；仍待审批的保留。"""
        removed = 0
        for item in list(self._registry.pending()):
            if not item.get("decision"):
                continue
            try:
                self._registry.wait(item["id"], 0.1)
            except Exception:  # noqa: BLE001 - 单项清理失败不影响其它项
                continue
            removed += 1
        return removed


def _daemon_approval_registry() -> Any | None:
    """尝试取本进程内 daemon 的 ApprovalRegistry；没有则返回 None。

    延迟导入 daemon，避免 CLI 启动路径上的循环导入与额外开销。
    正式部署里 CLI 与 daemon 是不同进程，此时由 JSON 文件存储兜底。
    """
    try:
        from daemon import server as daemon_server
    except Exception:  # noqa: BLE001 - daemon 不可用时走文件存储
        return None

    candidates: list[Any] = []
    app = getattr(daemon_server, "app", None)
    if app is not None:
        candidates.append(getattr(getattr(app, "state", None), "approvals", None))
    for attr in ("APPROVAL_REGISTRY", "approval_registry", "approvals"):
        candidates.append(getattr(daemon_server, attr, None))
    for candidate in candidates:
        if candidate is not None and callable(getattr(candidate, "pending", None)):
            return candidate
    return None


def _approval_store() -> Any:
    """返回审批存储：优先 daemon registry，其次 JSON 文件实现。

    单独抽成函数便于测试替换（测试直接 patch 本函数即可）。
    """
    pkg = sys.modules.get("cli.commands")
    resolver = (
        getattr(pkg, "_daemon_approval_registry", None)
        if pkg is not None
        else None
    )
    registry = (resolver or _daemon_approval_registry)()
    if registry is not None:
        return _RegistryApprovalStore(registry)
    return _JsonApprovalStore()


def _pending_approvals(store: Any) -> list[dict[str, Any]]:
    """从存储里筛出仍待审批的记录。"""
    return [
        item
        for item in store.list()
        if isinstance(item, dict) and _is_pending_record(item)
    ]


def cmd_approvals(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/approvals：查看、批准、拒绝或清理待审批操作（D6 审批中心）。

    子命令：
    - ``/approvals``：列出全部待审批项；
    - ``/approvals allow <id|序号>``：批准指定项；
    - ``/approvals deny <id|序号>``：拒绝指定项；
    - ``/approvals clear``：清空已解决的审批记录。
    """
    parts = (args or "").strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    try:
        store = _approval_store()
    except Exception as exc:  # noqa: BLE001 - 存储不可用转可读提示
        return CommandOutcome(output=f"读取审批失败：{_error_text(exc)}")

    try:
        if not sub:
            return CommandOutcome(output=_format_approvals(_pending_approvals(store)))
        if sub in {"allow", "deny"}:
            if not rest:
                return CommandOutcome(output=_APPROVALS_USAGE)
            return _approvals_resolve(store, rest, allow=sub == "allow")
        if sub == "clear":
            removed = store.clear_resolved()
            return CommandOutcome(output=f"已清理 {removed} 条")
    except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
        return CommandOutcome(output=f"审批操作失败：{_error_text(exc)}")

    return CommandOutcome(output=_APPROVALS_USAGE)


def _approvals_resolve(
    store: Any, target: str, *, allow: bool
) -> CommandOutcome:
    """按 id 或列表序号处理一条审批，返回可读结果。"""
    approval_id = target
    if target.isdigit():
        items = _pending_approvals(store)
        index = int(target) - 1
        approval_id = (
            _record_id(items[index]) if 0 <= index < len(items) else ""
        )
    if not approval_id:
        return CommandOutcome(output="没有这个审批项")

    if not store.resolve(approval_id, "allow" if allow else "deny"):
        return CommandOutcome(output="没有这个审批项")
    verb = "已批准" if allow else "已拒绝"
    return CommandOutcome(output=f"{verb} {approval_id}")
