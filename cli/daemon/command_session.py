"""R11：桌面端斜杠命令的会话上下文适配器。

``POST /api/command`` 携带 ``sessionId`` 时，daemon 用 :class:`DesktopCommandSession`
构造 ``CommandContext.session``，让 ``/model``、``/clear``、``/session``、``/plan``、
``/apply``、``/resume``、``/chat`` 只作用于该会话的模型、模式与历史。
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.logging_setup import get_logger
from agent.memory.history import read_history, write_history

from . import protocol
from .runtime import validate_session_id

logger = get_logger("daemon.command_session")

_MODES = ("normal", "plan")

# B2：每个会话目录最多保留的 /clear 归档数（超出删最旧的）。
MAX_CLEARED_ARCHIVES = 20
_CLEARED_ARCHIVE_RE = re.compile(
    r"^history\.cleared-(\d{8}-\d{6})(?:-(\d+))?\.json$"
)


def _session_history_path(data_dir: str | Path, session_id: str) -> Path:
    """``<data_dir>/sessions/<id>/history.json``；越界时抛 ``ValueError``。"""
    root = (Path(data_dir) / "sessions").resolve()
    target = (root / session_id / "history.json").resolve()
    if not target.is_relative_to(root):
        raise ValueError("sessionId escapes the sessions directory")
    return target


def _cleared_stamp() -> str:
    """归档文件时间戳（本地时间，精确到秒）。"""
    return time.strftime("%Y%m%d-%H%M%S")


def _archive_sort_key(path: Path) -> tuple[int, str, int, str]:
    """按（时间戳，同秒序号）排序；无法解析的文件名视为最旧。"""
    match = _CLEARED_ARCHIVE_RE.match(path.name)
    if not match:
        return (0, "", 0, path.name)
    stamp, counter = match.groups()
    return (1, stamp, int(counter) if counter else 0, path.name)


def _prune_cleared_archives(directory: Path, keep: int = MAX_CLEARED_ARCHIVES) -> None:
    """只保留同目录最近 ``keep`` 个 ``history.cleared-*.json``，删最旧的。

    不符合归档命名规则的同前缀文件（如 ``history.cleared-notes.json``）不参与
    计数，也不会被删除。
    """
    archives = [
        path
        for path in directory.glob("history.cleared-*.json")
        if _CLEARED_ARCHIVE_RE.match(path.name)
    ]
    if len(archives) <= keep:
        return
    archives.sort(key=_archive_sort_key)
    for stale in archives[: len(archives) - keep]:
        try:
            stale.unlink()
        except OSError as exc:
            logger.debug("删除旧归档失败：%s (%s)", stale.name, exc)


def _next_archive_path(path: Path, stamp: str) -> Path:
    """同一时间戳的下一个归档名：已有归档的最大序号 + 1。

    基础名 ``history.cleared-<时间戳>.json`` 只在该时间戳还没有任何归档时使用，
    删掉后不再复用（否则新归档序号为 0、会被当成最旧删掉）。
    """
    prefix = f"history.cleared-{stamp}"
    counters: list[int] = []
    for sibling in path.parent.glob(f"{prefix}*.json"):
        match = _CLEARED_ARCHIVE_RE.match(sibling.name)
        if not match or match.group(1) != stamp:
            continue
        counter = match.group(2)
        counters.append(int(counter) if counter else 0)
    if not counters:
        return path.with_name(f"{prefix}.json")
    return path.with_name(f"{prefix}-{max(counters) + 1}.json")


def _archive_history(path: Path) -> Path | None:
    """清空前把历史原内容另存为同目录 ``history.cleared-<时间戳>.json``。

    同一秒内已有归档时序号取最大序号 + 1；历史文件不存在或为空时
    返回 ``None``。内容按原字节复制，保证归档与清空前完全一致。
    """
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    if not content:
        return None
    stamp = _cleared_stamp()
    while True:
        candidate = _next_archive_path(path, stamp)
        try:
            with candidate.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _prune_cleared_archives(candidate.parent)
            return candidate
        except FileExistsError:
            continue


@dataclass
class DesktopChat:
    """``/session`` 展示所需的最小会话信息（与 CLI ChatSession 同名属性）。"""

    id: str
    label: str
    active_model: str
    history_file: str


class DesktopCommandSession:
    """把 daemon 的某个会话适配成 ``CommandContext.session``。"""

    def __init__(self, daemon: Any, session_id: str) -> None:
        self._daemon = daemon
        self._session_id = validate_session_id(session_id)
        # 兼容 CLI Session 的少量属性读取（_sync_session_after_resume 等）。
        self.cleared = False
        self.messages: list[dict[str, Any]] = []
        self.session_manager = DesktopSessionManager(self)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def id(self) -> str:
        return self._session_id

    @property
    def history_path(self) -> Path:
        return _session_history_path(self._daemon.config.data_dir, self._session_id)

    @property
    def history_file(self) -> str:
        return str(self.history_path)

    @property
    def label(self) -> str:
        row = self._row()
        return str((row or {}).get("title") or self._session_id)

    @property
    def active_model(self) -> str:
        return self.current_model()

    def _row(self) -> dict[str, Any] | None:
        return self._daemon.store.get_session(self._session_id)

    # -- 模型 -------------------------------------------------------------
    def current_model(self) -> str:
        """当前会话显式设置的模型；未设置时返回空串。"""
        row = self._row()
        return str((row or {}).get("model") or "").strip()

    def set_model(self, model: str) -> str:
        """把模型写回当前会话记录并通知前端刷新。"""
        value = str(model or "").strip()
        if not value:
            raise ValueError("模型名不能为空，请提供有效的模型 id")
        self._write_config(model=value, model_set=True)
        return value

    # -- 模式 -------------------------------------------------------------
    @property
    def mode(self) -> str:
        row = self._row()
        value = str((row or {}).get("mode") or "normal").strip().lower()
        return value if value in _MODES else "normal"

    @mode.setter
    def mode(self, value: str) -> None:
        normalized = value if value in _MODES else "normal"
        self._write_config(mode=normalized, mode_set=True)

    def _write_config(
        self,
        *,
        model: str | None = None,
        model_set: bool = False,
        mode: str | None = None,
        mode_set: bool = False,
    ) -> dict[str, Any]:
        store = self._daemon.store
        row = self._row()
        if row is None:
            # 桌面端新会话首次发送 prompt 前可能尚未落库；命令也要能先改配置。
            summary = store.upsert_session(
                self._session_id,
                model=model if model_set else None,
                permission_mode=None,
                mode=mode if mode_set else "normal",
            )
        else:
            summary = store.update_session_config(
                self._session_id,
                model=model,
                mode=mode,
                model_set=model_set,
                mode_set=mode_set,
            )
            if summary is None:
                summary = self._row() or {}
        self._publish_updated()
        return summary

    def _publish_updated(self) -> None:
        try:
            self._daemon.events.publish(
                self._session_id,
                "config",
                protocol.EVENT_SESSION_UPDATED,
                {"id": self._session_id},
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响命令结果
            logger.debug("发布会话更新事件失败：%s", exc)

    # -- 历史 -------------------------------------------------------------
    def history_entries(self) -> list[dict[str, Any]]:
        """当前会话的完整历史（供 /chat save 快照）。"""
        return read_history(self.history_path)

    def clear(self) -> None:
        """清空当前会话的历史文件（不删除会话本身）。

        清空前先把原内容另存为同目录的 ``history.cleared-<时间戳>.json``；
        归档失败时异常上抛、不清空，避免丢失历史。
        """
        archived = _archive_history(self.history_path)
        if archived is not None:
            logger.info("会话历史已归档：%s", archived.name)
        write_history([], path=self.history_path)
        self.cleared = True
        self.messages = []
        self._publish_updated()

    def on_history_restored(self) -> None:
        """/resume 写回历史后调用：重置内存覆盖标记，不再次清空文件。"""
        self.cleared = False
        self.messages = []

    def apply_chat_session(self, chat: Any) -> None:
        """``/session new|switch`` 后把适配器指向新会话。"""
        new_id = str(getattr(chat, "id", "") or "").strip()
        if new_id:
            self._session_id = validate_session_id(new_id)
        self.cleared = False
        self.messages = []


class DesktopSessionManager:
    """桌面端 ``/session`` 命令使用的会话管理器（基于 daemon store）。"""

    def __init__(self, session: DesktopCommandSession) -> None:
        self._session = session

    @property
    def _data_dir(self) -> Path:
        return Path(self._session._daemon.config.data_dir)

    @property
    def _store(self) -> Any:
        return self._session._daemon.store

    def _chat_for(self, session_id: str, row: dict[str, Any] | None = None) -> DesktopChat:
        if row is None:
            row = self._store.get_session(session_id)
        path = _session_history_path(self._data_dir, session_id)
        return DesktopChat(
            id=session_id,
            label=str((row or {}).get("title") or session_id),
            active_model=str((row or {}).get("model") or ""),
            history_file=str(path),
        )

    def current(self) -> DesktopChat:
        return self._chat_for(self._session.session_id)

    def sessions(self) -> list[DesktopChat]:
        rows = self._store.list_sessions(include_archived=False)
        chats = [self._chat_for(row["id"], row) for row in rows]
        if all(chat.id != self._session.session_id for chat in chats):
            chats.insert(0, self.current())
        return chats

    def history_count(self, chat: DesktopChat) -> int:
        try:
            path = _session_history_path(self._data_dir, str(chat.id))
            return len(read_history(path))
        except Exception:  # noqa: BLE001 - 统计失败按 0 条展示
            return 0

    def create(self, label: str | None = None) -> DesktopChat:
        new_id = f"s-{uuid.uuid4().hex[:12]}"
        title = str(label or "").strip() or None
        row = self._store.upsert_session(
            new_id,
            model=self._session.current_model() or None,
            permission_mode=None,
            mode="normal",
            title=title,
        )
        return self._chat_for(new_id, row)

    def activate(self, chat: DesktopChat) -> DesktopChat:
        self._session.apply_chat_session(chat)
        return chat

    def switch(self, key: str) -> DesktopChat:
        target = str(key or "").strip()
        if not target:
            raise ValueError("请输入会话 id 或名称")
        chats = self.sessions()
        for chat in chats:
            if chat.id == target:
                return chat
        lowered = target.lower()
        for chat in chats:
            if chat.label.lower() == lowered:
                return chat
        raise ValueError(f"未找到会话：{target}")


__all__ = ["DesktopChat", "DesktopCommandSession", "DesktopSessionManager"]
