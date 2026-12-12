"""P2-2：破坏性操作前的自动检查点判定（纯逻辑，不依赖存储与网络）。

职责边界：
- 判断一次工具调用是否构成「破坏性写操作」（阈值常量集中在模块顶部）；
- 维护一个用户回合（turn）内的去重状态：无论命中多少次，每轮最多建一个
  自动检查点；
- 记录「这个 tool call 已经建了哪个检查点」，供 runtime 在工具结束时把
  快照提示塞进工具结果。

真正的 checkpoint 落库由 ``daemon.runtime`` 调用 ``Store.create_checkpoint``
完成；本模块不做任何 I/O，也不抛异常（解析失败一律按「不命中」处理）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tools.shell_tool import destructive_command_reason

#: 单次 apply_patch 涉及文件数超过该值（>5）时建快照。
APPLY_PATCH_FILE_THRESHOLD = 5
#: 同一 turn 内 write_file/edit_file 累计超过该值（>5，即第 6 次）时建快照。
WRITE_CALL_THRESHOLD = 5
#: 自动检查点 label 前缀；UI/用户据此识别自动快照。
LABEL_PREFIX = "auto:"
#: 检查点 label 长度上限（与 store/UI 的展示约束保持一致）。
LABEL_MAX_LEN = 80
#: 计入「写操作累计」的工具。
WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file"})


@dataclass(frozen=True)
class SnapshotDecision:
    """一次「需要建快照」的判定结果。"""

    tool: str
    reason: str
    label: str
    detail: dict[str, Any] = field(default_factory=dict)


def analyze_patch(patch: Any) -> dict[str, Any]:
    """统计 unified diff 的文件数与是否含删除行（只做启发式判断）。

    返回 ``{"fileCount": int, "hasDeletion": bool}``。非字符串/空补丁按
    0 文件、无删除处理；这里不校验补丁是否合法（由 patch_tool 负责）。
    """
    if not isinstance(patch, str) or not patch.strip():
        return {"fileCount": 0, "hasDeletion": False}

    lines = patch.splitlines()
    files: set[str] = set()
    has_deletion = False
    index = 0
    while index < len(lines):
        line = lines[index]
        is_header = (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
        )
        if is_header:
            path = line[4:].strip().split("\t", 1)[0]
            if path and path != "/dev/null":
                files.add(path)
            index += 2
            continue
        if line.startswith("-"):
            # 非文件头的 "-" 行就是删除行（补丁里移除的内容）。
            has_deletion = True
        index += 1
    return {"fileCount": len(files), "hasDeletion": has_deletion}


def _make_label(tool: str, reason: str) -> str:
    """构造 ``auto:<tool>:<原因>`` 形式的检查点 label（截断到上限）。"""
    raw = f"{LABEL_PREFIX}{tool}:{reason}".strip()
    return raw[:LABEL_MAX_LEN]


class SnapshotGuard:
    """一个用户回合（turn）内的自动快照判定与去重状态。

    生命周期：runtime 在 ``_run_turn`` 开始时创建一个实例，整个任务
    （含预算耗尽后的自动续跑轮次）共用；``turn`` 结束时丢弃。
    每轮最多返回一次 ``SnapshotDecision``。
    """

    def __init__(self) -> None:
        self._write_calls = 0
        self._created = False
        self._checkpoint_by_call: dict[str, dict[str, Any]] = {}
        self._fallback_checkpoint: dict[str, Any] | None = None

    @property
    def created(self) -> bool:
        """本轮是否已经建过（或决定建）自动检查点。"""
        return self._created

    @property
    def write_calls(self) -> int:
        """已计入的 write_file/edit_file 调用次数。"""
        return self._write_calls

    def on_tool_start(
        self,
        tool: str,
        params: dict[str, Any] | None = None,
        call_id: str | None = None,
    ) -> SnapshotDecision | None:
        """在工具真正执行前调用：命中破坏性条件时返回判定，否则 None。

        每轮最多返回一次判定；命中后即置位去重标记，后续调用一律返回 None。
        """
        if self._created:
            return None
        name = str(tool or "")
        data = params if isinstance(params, dict) else {}
        decision = self._decide(name, data)
        if decision is None:
            return None
        self._created = True
        return decision

    def _decide(self, tool: str, params: dict[str, Any]) -> SnapshotDecision | None:
        if tool == "run_shell":
            command = params.get("command")
            if not isinstance(command, str):
                return None
            reason = destructive_command_reason(command)
            if not reason:
                return None
            return SnapshotDecision(
                tool=tool,
                reason=reason,
                label=_make_label(tool, reason),
                detail={"command": command[:200]},
            )
        if tool == "apply_patch":
            analysis = analyze_patch(params.get("patch"))
            file_count = int(analysis["fileCount"])
            if file_count > APPLY_PATCH_FILE_THRESHOLD:
                reason = (
                    f"补丁涉及 {file_count} 个文件（>{APPLY_PATCH_FILE_THRESHOLD}）"
                )
                return SnapshotDecision(
                    tool=tool,
                    reason=reason,
                    label=_make_label(tool, reason),
                    detail={"fileCount": file_count},
                )
            if analysis["hasDeletion"]:
                reason = "补丁包含删除行"
                return SnapshotDecision(
                    tool=tool,
                    reason=reason,
                    label=_make_label(tool, reason),
                    detail={"fileCount": file_count},
                )
            return None
        if tool in WRITE_TOOLS:
            self._write_calls += 1
            if self._write_calls > WRITE_CALL_THRESHOLD:
                reason = (
                    f"同一轮写操作累计 {self._write_calls} 次"
                    f"（>{WRITE_CALL_THRESHOLD}）"
                )
                return SnapshotDecision(
                    tool=tool,
                    reason=reason,
                    label=_make_label(tool, reason),
                    detail={"writeCalls": self._write_calls},
                )
        return None

    def remember_checkpoint(
        self, call_id: str | None, checkpoint: dict[str, Any]
    ) -> None:
        """记录某个 tool call 已创建的检查点摘要（供工具结果带提示）。"""
        if not checkpoint:
            return
        if call_id:
            self._checkpoint_by_call[str(call_id)] = dict(checkpoint)
        else:
            self._fallback_checkpoint = dict(checkpoint)

    def pop_checkpoint(self, call_id: str | None) -> dict[str, Any] | None:
        """取出并清空某个 tool call 的检查点摘要。"""
        if call_id:
            return self._checkpoint_by_call.pop(str(call_id), None)
        checkpoint, self._fallback_checkpoint = self._fallback_checkpoint, None
        return checkpoint


__all__ = [
    "APPLY_PATCH_FILE_THRESHOLD",
    "LABEL_MAX_LEN",
    "LABEL_PREFIX",
    "WRITE_CALL_THRESHOLD",
    "WRITE_TOOLS",
    "SnapshotDecision",
    "SnapshotGuard",
    "analyze_patch",
]