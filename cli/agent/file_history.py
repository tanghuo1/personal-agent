"""阶段 E · F13：文件改动历史与 ``/undo`` 恢复。

存储布局（任务书原文）::

    <DATA_DIR>/file-history/<turn_id>/<相对路径>   # 覆盖/修改前原文件备份
    <DATA_DIR>/file-history/<turn_id>/manifest.json # 本轮改动清单（内部元数据）

- 新建文件只记路径（不复制原文件）；
- 删除文件（若有调用方记录）也保存原文件备份，供撤销时还原；
- 单个文件超过 20 MB 不备份，并在工具结果里提示；
- 配额：保留最近 50 轮或 1 GB，先到先清（按创建时间从旧到新整轮清理）。

本模块只负责文件历史读写、冲突检测与恢复计划/执行，不直接写 F11
操作记录（由 ``cli/commands.py`` 的 ``/undo`` 在恢复后写入）。
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from agent import config as _config

logger = logging.getLogger(__name__)

from .file_history_base import (  # noqa: F401
    MANIFEST_NAME,
    _LOCK,
    _SAFE_TURN_RE,
    _DEFAULT_TURN_ID,
    _DEFAULT_SESSION_ID,
    _absolute_target,
    _atomic_write_bytes,
    _backup_relpath,
    _dir_size,
    _manifest_path,
    _next_timestamp,
    _relative_display,
    _safe_turn_id,
    _save_manifest,
    _sha256,
    _sha256_file,
    _workspace_root_for,
    ensure_history_schema,
    history_root,
    load_manifest,
    turn_dir,
)
from .file_history_restore import (  # noqa: F401
    _ACTION_LABELS,
    _UNDO_LABELS,
    _plan_item_for,
    _prune_empty_parents,
    apply_undo,
    format_plan,
    format_result,
    latest_turn,
    list_turns,
    plan_undo,
)

#: 配额常量（对外暴露，测试可临时 monkeypatch；环境变量优先）。
MAX_FILE_BYTES = _config.FILE_HISTORY_MAX_FILE_BYTES
MAX_TURNS = _config.FILE_HISTORY_MAX_TURNS
MAX_BYTES = _config.FILE_HISTORY_MAX_BYTES
_INITIAL_MAX_FILE_BYTES = MAX_FILE_BYTES
_INITIAL_MAX_TURNS = MAX_TURNS
_INITIAL_MAX_BYTES = MAX_BYTES

_SCOPE: contextvars.ContextVar[tuple[str | None, str | None] | None] = (
    contextvars.ContextVar("file_history_turn_scope", default=None)
)
#: 预览后等待确认的回合：``session_key -> {"turn_id", "created_at"}``。
_PENDING: dict[str, dict[str, Any]] = {}



# ---------------------------------------------------------------------------
# 上下文：把工具写操作归属到某一轮（turn）
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def turn_scope(
    session_id: str | None = None, turn_id: str | None = None
) -> Iterator[None]:
    """在 ``with`` 作用域内绑定文件历史归属的会话与回合 id。"""
    token = _SCOPE.set((session_id, turn_id))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_scope() -> tuple[str | None, str | None]:
    """返回显式作用域 ``(session_id, turn_id)``；未设置时两者为 None。"""
    scope = _SCOPE.get()
    if not scope:
        return None, None
    return scope


def _resolve_context(
    session_id: str | None = None, turn_id: str | None = None
) -> tuple[str, str] | None:
    """解析本轮 ``(session_id, turn_id)``；无法归属时返回 None（不产生落盘副作用）。

    优先级：显式参数 → :func:`turn_scope` → 工具注册表 ``action_context``。
    若完全没有上下文但显式设置了 ``DATA_DIR``（测试/脚本直接调用工具），
    归到 ``default`` 轮次；否则跳过（避免污染仓库默认数据目录）。
    """
    sid = str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else None
    tid = str(turn_id).strip() if isinstance(turn_id, str) and turn_id.strip() else None
    scope_sid, scope_tid = _SCOPE.get() or (None, None)
    if not sid and isinstance(scope_sid, str) and scope_sid.strip():
        sid = scope_sid.strip()
    if not tid and isinstance(scope_tid, str) and scope_tid.strip():
        tid = scope_tid.strip()
    if not sid or not tid:
        try:
            from tools import registry

            reg_sid, reg_tid = registry.current_action_context()
        except Exception:  # noqa: BLE001 - 注册表不可用时按无上下文处理
            reg_sid, reg_tid = None, None
        if not sid and isinstance(reg_sid, str) and reg_sid.strip():
            sid = reg_sid.strip()
        if not tid and isinstance(reg_tid, str) and reg_tid.strip():
            tid = reg_tid.strip()
    if not tid:
        if not sid and not os.environ.get("DATA_DIR", "").strip():
            return None
        tid = _DEFAULT_TURN_ID
    if not sid:
        sid = _DEFAULT_SESSION_ID
    safe_tid = _safe_turn_id(tid)
    safe_sid = str(sid)
    return safe_sid, safe_tid


# ---------------------------------------------------------------------------
# 配额与路径
# ---------------------------------------------------------------------------
def max_file_bytes() -> int:
    """单文件备份上限（环境变量 > 模块 monkeypatch > config 默认）。"""
    if os.environ.get(_config.FILE_HISTORY_MAX_FILE_BYTES_ENV, "").strip():
        return _config.get_file_history_max_file_bytes()
    if MAX_FILE_BYTES != _INITIAL_MAX_FILE_BYTES:
        return int(MAX_FILE_BYTES)
    return _config.get_file_history_max_file_bytes()


def max_turns() -> int:
    if os.environ.get(_config.FILE_HISTORY_MAX_TURNS_ENV, "").strip():
        return _config.get_file_history_max_turns()
    if MAX_TURNS != _INITIAL_MAX_TURNS:
        return int(MAX_TURNS)
    return _config.get_file_history_max_turns()


def max_bytes() -> int:
    if os.environ.get(_config.FILE_HISTORY_MAX_BYTES_ENV, "").strip():
        return _config.get_file_history_max_bytes()
    if MAX_BYTES != _INITIAL_MAX_BYTES:
        return int(MAX_BYTES)
    return _config.get_file_history_max_bytes()

# ---------------------------------------------------------------------------
# 记录改动
# ---------------------------------------------------------------------------
def record_change(
    path: str | Path,
    *,
    before: bytes | None = None,
    after: bytes | None = None,
    after_exists: bool = True,
    existed_before: bool | None = None,
    size_before: int | None = None,
    oversize: bool | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    workspace_root: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """记录一次文件改动（写工具在改动成功后调用）。

    - ``before`` 为改动前原始字节（新建文件为 None）；
    - ``after`` 为改动后字节（删除时为 None 且 ``after_exists=False``）；
    - 已有文件且不超过单文件上限时把 ``before`` 复制到
      ``file-history/<turn_id>/<相对路径>``；新建只记路径；
    - 同一轮内对同一文件多次改动只保留最初的备份，更新写入后哈希用于冲突检测。

    返回记录摘要字典；无归属上下文/写盘失败时返回 None（不影响工具主流程）。
    """
    try:
        context = _resolve_context(session_id, turn_id)
        if context is None:
            return None
        sid, tid = context
        target = _absolute_target(path)
        ws_root = _workspace_root_for(workspace_root)
        relative = _relative_display(target, ws_root)
        if existed_before is None:
            existed_before = before is not None or size_before is not None or bool(oversize)
        before_size = (
            len(before)
            if before is not None
            else int(size_before)
            if isinstance(size_before, int)
            else 0
        )
        limit = max_file_bytes()
        if oversize is None:
            oversize_flag = bool(
                existed_before and before is not None and len(before) > limit
            )
        else:
            oversize_flag = bool(oversize)
        if existed_before and before is None and not oversize_flag:
            # 原文件存在但调用方没给原始字节：无法备份，按未备份处理。
            unbacked_flag = True
        else:
            unbacked_flag = False

        if after_exists:
            after_bytes = after if after is not None else b""
            after_sha = _sha256(after_bytes)
            size_after = len(after_bytes)
            action = "modified" if existed_before else "created"
        else:
            after_sha = None
            size_after = 0
            action = "deleted"

        base = history_root(data_dir)
        ensure_history_schema(data_dir)
        with _LOCK:
            manifest = load_manifest(tid, data_dir)
            now = time.time()
            if manifest is None:
                manifest = {
                    "version": 1,
                    "turn_id": tid,
                    "session_id": sid,
                    "workspace_root": str(ws_root),
                    "created_at": _next_timestamp(base),
                    "updated_at": now,
                    "entries": [],
                }
            directory = turn_dir(tid, data_dir)
            directory.mkdir(parents=True, exist_ok=True)
            key = os.path.normcase(str(target))
            entries = manifest.setdefault("entries", [])
            entry = next(
                (
                    item
                    for item in entries
                    if isinstance(item, dict)
                    and os.path.normcase(str(item.get("path") or "")) == key
                ),
                None,
            )
            backup_rel: str | None = None
            if entry is None:
                if existed_before and before is not None and not oversize_flag:
                    backup_rel = _backup_relpath(target, ws_root)
                    _atomic_write_bytes(directory / backup_rel, before)
                entry = {
                    "path": str(target),
                    "relative_path": relative,
                    "action": action,
                    "backup": backup_rel,
                    "size_before": before_size,
                    "size_after": size_after,
                    "before_sha256": _sha256(before) if before is not None else None,
                    "after_sha256": after_sha,
                    "oversize": oversize_flag,
                    "unbacked": unbacked_flag,
                    "order": len(entries),
                    "recorded_at": now,
                }
                entries.append(entry)
            else:
                # 同一轮重复写同一文件：保留最初的备份与动作类型。
                entry["size_after"] = size_after
                entry["after_sha256"] = after_sha
                if not after_exists:
                    entry["after_exists"] = False
                else:
                    entry["after_exists"] = True
                if not entry.get("relative_path"):
                    entry["relative_path"] = relative
            _save_manifest(manifest, data_dir)
            prune_turns(data_dir=data_dir, protect_turn_id=tid)
            backup_abs = directory / entry["backup"] if entry.get("backup") else None
            return {
                "turn_id": tid,
                "session_id": manifest.get("session_id") or sid,
                "action": entry.get("action"),
                "relative_path": entry.get("relative_path") or relative,
                "backed_up": bool(entry.get("backup")),
                "oversize": bool(entry.get("oversize")),
                "unbacked": bool(entry.get("unbacked")),
                "size_before": entry.get("size_before") or 0,
                "backup_path": str(backup_abs) if backup_abs is not None else None,
                "notice": _record_notice(entry),
            }
    except Exception as exc:  # noqa: BLE001 - 历史记录失败绝不影响工具主流程
        logger.warning("记录文件历史失败 path=%s：%s", path, exc)
        return None


def _record_notice(entry: dict[str, Any]) -> str:
    if entry.get("oversize"):
        size = int(entry.get("size_before") or 0)
        limit = max_file_bytes()
        limit_text = f"{limit / (1024 * 1024):g} MB"
        return (
            f"原文件大小 {size} 字节超过单文件备份上限 {limit_text}，"
            "未备份到文件历史，/undo 无法恢复该文件。"
        )
    return ""


def record_delete(
    path: str | Path,
    *,
    before: bytes | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    workspace_root: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """记录一次文件删除（调用方随后从磁盘删除）；保留原文件备份供 /undo 还原。"""
    target = Path(path)
    existed = True
    size_before: int | None = None
    oversize = False
    if before is None:
        try:
            if target.is_file():
                size_before = target.stat().st_size
                if size_before > max_file_bytes():
                    oversize = True
                else:
                    before = target.read_bytes()
            else:
                existed = False
        except OSError:
            existed = False
    return record_change(
        target,
        before=before,
        after=None,
        after_exists=False,
        existed_before=existed,
        size_before=size_before,
        oversize=oversize,
        session_id=session_id,
        turn_id=turn_id,
        workspace_root=workspace_root,
        data_dir=data_dir,
    )


def attach_history_notices(
    result: dict[str, Any], records: list[dict[str, Any] | None]
) -> dict[str, Any]:
    """把文件历史摘要/超大文件提示合并到工具返回结果（原地修改并返回）。"""
    if not isinstance(result, dict):
        return result
    info = [item for item in records if isinstance(item, dict)]
    if not info:
        return result
    data = result.get("data")
    data = data if isinstance(data, dict) else {}
    oversize = [item for item in info if item.get("oversize")]
    data["file_history"] = {
        "turn_id": info[0].get("turn_id"),
        "files": [
            {
                "path": item.get("relative_path"),
                "action": item.get("action"),
                "backed_up": bool(item.get("backed_up")),
                "oversize": bool(item.get("oversize")),
            }
            for item in info
        ],
        "oversize": bool(oversize),
    }
    if oversize:
        notices = [str(item.get("notice") or "").strip() for item in oversize]
        notice = "\n".join(text for text in notices if text)
        if notice:
            message = str(result.get("message") or "")
            result["message"] = f"{message}\n{notice}".strip()
            data["file_history_notice"] = notice
        result["data"] = data
    else:
        result["data"] = data
    return result


# ---------------------------------------------------------------------------
# 配额清理
# ---------------------------------------------------------------------------
def prune_turns(
    *,
    max_turns_limit: int | None = None,
    max_bytes_limit: int | None = None,
    data_dir: str | Path | None = None,
    protect_turn_id: str | None = None,
) -> list[str]:
    """按「最近 N 轮 / 总字节上限」清理最旧回合目录，返回被删除的轮次 id。

    先到先清；当前正在写入的回合受保护，不会被本轮清理删掉。
    """
    base = history_root(data_dir)
    if not base.is_dir():
        return []
    limit_turns = max(1, int(max_turns_limit if max_turns_limit is not None else max_turns()))
    limit_bytes = max(1, int(max_bytes_limit if max_bytes_limit is not None else max_bytes()))
    with _LOCK:
        items: list[dict[str, Any]] = []
        for directory in base.iterdir():
            if not directory.is_dir():
                continue
            manifest = load_manifest(directory.name, data_dir)
            created = 0.0
            if manifest:
                try:
                    created = float(manifest.get("created_at") or 0.0)
                except (TypeError, ValueError):
                    created = 0.0
            if created <= 0.0:
                try:
                    created = directory.stat().st_mtime
                except OSError:
                    created = 0.0
            items.append(
                {
                    "name": directory.name,
                    "path": directory,
                    "created": created,
                    "size": _dir_size(directory),
                }
            )
        items.sort(key=lambda item: (item["created"], item["name"]))
        total = sum(int(item["size"]) for item in items)
        removed: list[str] = []
        while items:
            over_turns = len(items) > limit_turns
            over_bytes = total > limit_bytes
            if not (over_turns or over_bytes):
                break
            candidate_index = None
            for index, item in enumerate(items):
                if protect_turn_id and item["name"] == _safe_turn_id(protect_turn_id):
                    continue
                candidate_index = index
                break
            if candidate_index is None:
                break
            item = items.pop(candidate_index)
            total -= int(item["size"])
            try:
                shutil.rmtree(item["path"])
                removed.append(str(item["name"]))
            except OSError as exc:
                logger.warning("清理文件历史失败 %s：%s", item["path"], exc)
        return removed

# ---------------------------------------------------------------------------
# 待确认预览（/undo 两步式确认）
# ---------------------------------------------------------------------------
def session_key(session_id: str | None) -> str:
    return str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else "*"


def remember_pending(session_id: str | None, turn_id: str) -> None:
    with _LOCK:
        _PENDING[session_key(session_id)] = {
            "turn_id": str(turn_id),
            "created_at": time.time(),
        }


def pop_pending(session_id: str | None) -> str | None:
    with _LOCK:
        item = _PENDING.pop(session_key(session_id), None)
    if not isinstance(item, dict):
        return None
    return str(item.get("turn_id") or "") or None


def clear_pending() -> None:
    with _LOCK:
        _PENDING.clear()


__all__ = [
    "MANIFEST_NAME",
    "MAX_FILE_BYTES",
    "MAX_TURNS",
    "MAX_BYTES",
    "apply_undo",
    "attach_history_notices",
    "clear_pending",
    "current_scope",
    "ensure_history_schema",
    "format_plan",
    "format_result",
    "history_root",
    "latest_turn",
    "list_turns",
    "load_manifest",
    "max_bytes",
    "max_file_bytes",
    "max_turns",
    "plan_undo",
    "pop_pending",
    "prune_turns",
    "record_change",
    "record_delete",
    "remember_pending",
    "session_key",
    "turn_dir",
    "turn_scope",
]
