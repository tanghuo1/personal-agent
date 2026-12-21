"""文件历史预览与恢复（由 :mod:`agent.file_history` re-export）。"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from agent import config as _config
from .file_history_base import (
    _LOCK,
    _atomic_write_bytes,
    _dir_size,
    _safe_turn_id,
    _sha256_file,
    _workspace_root_for,
    ensure_history_schema,
    history_root,
    load_manifest,
    turn_dir,
)

logger = logging.getLogger("agent.file_history")


def list_turns(
    session_id: str | None = None, data_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    """按时间从新到旧列出历史回合（可按会话筛选）。"""
    ensure_history_schema(data_dir)
    base = history_root(data_dir)
    if not base.is_dir():
        return []
    turns: list[dict[str, Any]] = []
    for directory in base.iterdir():
        if not directory.is_dir():
            continue
        manifest = load_manifest(directory.name, data_dir)
        if not manifest:
            continue
        if session_id and str(manifest.get("session_id") or "") != str(session_id):
            continue
        try:
            created = float(manifest.get("created_at") or 0.0)
        except (TypeError, ValueError):
            created = 0.0
        manifest["_created_sort"] = (created, directory.name)
        turns.append(manifest)
    turns.sort(key=lambda item: item.get("_created_sort"), reverse=True)
    for item in turns:
        item.pop("_created_sort", None)
    return turns


def latest_turn(
    session_id: str | None = None, data_dir: str | Path | None = None
) -> dict[str, Any] | None:
    """返回最近一轮（可限定会话）的清单。"""
    turns = list_turns(session_id=session_id, data_dir=data_dir)
    return turns[0] if turns else None


def _plan_item_for(
    manifest: dict[str, Any], entry: dict[str, Any], data_dir: str | Path | None
) -> dict[str, Any]:
    from . import file_history as _fh

    target = Path(str(entry.get("path") or ""))
    relative = str(entry.get("relative_path") or target)
    action = str(entry.get("action") or "modified")
    directory = turn_dir(str(manifest.get("turn_id") or ""), data_dir)
    backup_rel = entry.get("backup")
    backup_path = (directory / str(backup_rel)) if backup_rel else None
    undo = "delete" if action == "created" else "restore"
    item: dict[str, Any] = {
        "path": str(target),
        "relativePath": relative,
        "action": action,
        "undo": undo,
        "status": "ok",
        "reason": "",
        "backup_path": str(backup_path) if backup_path is not None else None,
    }
    if action == "created":
        if not target.exists():
            item["status"] = "missing"
            item["reason"] = "文件已不存在，跳过"
        elif not target.is_file():
            item["status"] = "conflict"
            item["reason"] = "目标不再是普通文件（冲突）"
        elif entry.get("after_sha256") and _sha256_file(target) != entry.get("after_sha256"):
            item["status"] = "conflict"
            item["reason"] = "新建文件在撤销前已被手动修改（冲突）"
        return item

    # modified / deleted 都需要原文件备份
    if entry.get("oversize"):
        item["status"] = "unbacked"
        item["reason"] = _fh._record_notice(entry) or "原文件超过 20 MB，未备份，无法还原"
        return item
    if backup_path is None or not backup_path.is_file():
        item["status"] = "unbacked"
        item["reason"] = "缺少原文件备份，无法还原"
        return item
    if action == "deleted":
        if target.exists():
            item["status"] = "conflict"
            item["reason"] = "文件已重新出现（冲突）"
        return item
    if not target.exists():
        item["status"] = "conflict"
        item["reason"] = "文件已被删除或移动（冲突）"
        return item
    if not target.is_file():
        item["status"] = "conflict"
        item["reason"] = "目标不再是普通文件（冲突）"
        return item
    if entry.get("after_sha256") and _sha256_file(target) != entry.get("after_sha256"):
        item["status"] = "conflict"
        item["reason"] = "文件在撤销前已被手动修改（冲突）"
        return item
    return item


def plan_undo(
    manifest: dict[str, Any], data_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    """计算撤销计划（纯读，不修改任何文件）。"""
    entries = [item for item in manifest.get("entries", []) if isinstance(item, dict)]
    entries.sort(key=lambda item: int(item.get("order") or 0))
    return [_plan_item_for(manifest, entry, data_dir) for entry in entries]


_ACTION_LABELS = {"created": "新建", "modified": "修改", "deleted": "删除"}
_UNDO_LABELS = {"delete": "删除", "restore": "还原"}


def format_plan(manifest: dict[str, Any], plan: list[dict[str, Any]]) -> str:
    """把撤销计划格式化为给用户确认的清单文本。"""
    turn_id = str(manifest.get("turn_id") or "")
    lines = [f"将撤销回合 {turn_id} 的 {len(plan)} 个文件改动："]
    for item in plan:
        action = _ACTION_LABELS.get(str(item.get("action")), str(item.get("action")))
        undo = _UNDO_LABELS.get(str(item.get("undo")), str(item.get("undo")))
        line = f"  - [{action}] {item.get('relativePath')} → {undo}"
        status = item.get("status")
        if status == "conflict":
            line += f"（冲突，跳过：{item.get('reason')}）"
        elif status == "unbacked":
            line += f"（跳过：{item.get('reason')}）"
        elif status == "missing":
            line += f"（跳过：{item.get('reason')}）"
        lines.append(line)
    conflicts = sum(1 for item in plan if item.get("status") == "conflict")
    if conflicts:
        lines.append(f"注意：{conflicts} 个文件与当前磁盘内容不一致（冲突），恢复时将跳过。")
    return "\n".join(lines)


def apply_undo(
    manifest: dict[str, Any],
    plan: list[dict[str, Any]],
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """执行撤销计划，并消费（删除）该轮历史记录。"""
    restored: list[str] = []
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    workspace_root = manifest.get("workspace_root")
    root_path = _workspace_root_for(workspace_root) if workspace_root else None

    for item in plan:
        relative = str(item.get("relativePath") or item.get("path") or "")
        status = str(item.get("status") or "ok")
        if status != "ok":
            skipped.append({"path": relative, "reason": str(item.get("reason") or "跳过")})
            continue
        target = Path(str(item.get("path") or ""))
        try:
            if item.get("undo") == "delete":
                if target.exists():
                    target.unlink()
                    _prune_empty_parents(target.parent, root_path)
                deleted.append(relative)
            else:
                backup_text = item.get("backup_path")
                backup = Path(str(backup_text)) if backup_text else None
                if backup is None or not backup.is_file():
                    skipped.append({"path": relative, "reason": "缺少原文件备份，无法还原"})
                    continue
                payload = backup.read_bytes()
                _atomic_write_bytes(target, payload)
                restored.append(relative)
        except OSError as exc:
            errors.append({"path": relative, "reason": str(exc)})

    turn_id = str(manifest.get("turn_id") or "")
    with _LOCK:
        try:
            shutil.rmtree(turn_dir(turn_id, data_dir), ignore_errors=True)
        except OSError:
            pass
        from . import file_history as _fh

        _fh.prune_turns(data_dir=data_dir)
    return {
        "ok": not errors,
        "turn_id": turn_id,
        "restored": restored,
        "deleted": deleted,
        "skipped": skipped,
        "errors": errors,
    }


def _prune_empty_parents(parent: Path, root: Path | None) -> None:
    """删除新建文件后，向上清理因此变空的父目录。

    规则固定：只清理位于当前 ``workspace_base()`` 之内的父目录，永不删除
    ``workspace_base()`` 本身及其祖先；目标在 base 外时不清理父目录。
    旧版本清单的根可能是盘符根，清理时同样不越过当前 ``workspace_base()``。
    """
    if root is None:
        return
    try:
        stop_root = root.resolve()
    except (OSError, RuntimeError):
        return
    try:
        base = _config.workspace_base()
        if not isinstance(base, Path) or not base.is_absolute():
            return
        stop_base = base.resolve()
    except (AttributeError, OSError, RuntimeError):
        return
    current = parent
    while True:
        try:
            resolved = current.resolve()
        except (OSError, RuntimeError):
            return
        if resolved == stop_base or resolved == stop_root:
            return
        try:
            resolved.relative_to(stop_base)
            resolved.relative_to(stop_root)
        except ValueError:
            return
        try:
            next(resolved.iterdir())
            return
        except StopIteration:
            try:
                resolved.rmdir()
            except OSError:
                return
        except OSError:
            return
        current = resolved.parent


def format_result(result: dict[str, Any]) -> str:
    """把恢复结果格式化为可读文本。"""
    lines = [
        f"已撤销回合 {result.get('turn_id') or ''} 的文件改动："
        f"还原 {len(result.get('restored') or [])} 个，"
        f"删除 {len(result.get('deleted') or [])} 个，"
        f"跳过 {len(result.get('skipped') or [])} 个。"
    ]
    for path in result.get("restored") or []:
        lines.append(f"  - 已还原：{path}")
    for path in result.get("deleted") or []:
        lines.append(f"  - 已删除（新建文件）：{path}")
    for item in result.get("skipped") or []:
        lines.append(f"  - 跳过（冲突或未备份）：{item.get('path')} —— {item.get('reason')}")
    for item in result.get("errors") or []:
        lines.append(f"  - 失败：{item.get('path')} —— {item.get('reason')}")
    return "\n".join(lines)
