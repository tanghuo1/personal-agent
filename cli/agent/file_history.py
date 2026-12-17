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

#: 每轮目录内的清单文件名（内部元数据）。
MANIFEST_NAME = "manifest.json"
#: 配额常量（对外暴露，测试可临时 monkeypatch；环境变量优先）。
MAX_FILE_BYTES = _config.FILE_HISTORY_MAX_FILE_BYTES
MAX_TURNS = _config.FILE_HISTORY_MAX_TURNS
MAX_BYTES = _config.FILE_HISTORY_MAX_BYTES
_INITIAL_MAX_FILE_BYTES = MAX_FILE_BYTES
_INITIAL_MAX_TURNS = MAX_TURNS
_INITIAL_MAX_BYTES = MAX_BYTES

_SAFE_TURN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DEFAULT_TURN_ID = "default"
_DEFAULT_SESSION_ID = "default"

_SCOPE: contextvars.ContextVar[tuple[str | None, str | None] | None] = (
    contextvars.ContextVar("file_history_turn_scope", default=None)
)
_LOCK = threading.RLock()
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


def _safe_turn_id(turn_id: object) -> str:
    raw = str(turn_id or "").strip() or _DEFAULT_TURN_ID
    if raw in {".", ".."}:
        raw = _DEFAULT_TURN_ID
    safe = _SAFE_TURN_RE.sub("_", raw)[:80].strip("._-")
    return safe or _DEFAULT_TURN_ID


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


def history_root(data_dir: str | Path | None = None) -> Path:
    """返回 ``<DATA_DIR>/file-history``。"""
    base = Path(data_dir) if data_dir is not None else _config.get_settings().data_dir
    return base / _config.FILE_HISTORY_DIRNAME


def turn_dir(turn_id: str, data_dir: str | Path | None = None) -> Path:
    return history_root(data_dir) / _safe_turn_id(turn_id)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _workspace_root_for(override: str | Path | None = None) -> Path:
    if override is not None:
        try:
            return Path(override).resolve()
        except (OSError, RuntimeError):
            pass
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _absolute_target(path: str | Path) -> Path:
    target = Path(path)
    if not target.is_absolute():
        target = Path.cwd() / target
    try:
        return target.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(str(target)))


def _relative_display(target: Path, root: Path) -> str:
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return str(target)


def _backup_relpath(target: Path, root: Path) -> str:
    """备份文件在回合目录下的相对路径：工作区内用相对路径（任务书口径）。"""
    try:
        relative = target.relative_to(root)
        posix = relative.as_posix()
    except ValueError:
        posix = ""
    if not posix or posix in {".", ".."} or ".." in Path(posix).parts:
        digest = hashlib.sha1(str(target).encode("utf-8")).hexdigest()[:16]
        posix = f"_external/{digest}/{target.name}"
    elif posix == MANIFEST_NAME:
        # 极端碰撞：工作区里真有名为 manifest.json 的文件，备份改放保留子目录。
        posix = f"_meta_backup/{posix}"
    return posix


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(temp, path)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


# ---------------------------------------------------------------------------
# 清单读写
# ---------------------------------------------------------------------------
def _manifest_path(turn_id: str, data_dir: str | Path | None = None) -> Path:
    return turn_dir(turn_id, data_dir) / MANIFEST_NAME


def load_manifest(turn_id: str, data_dir: str | Path | None = None) -> dict[str, Any] | None:
    """读取某轮清单；不存在/损坏返回 None。"""
    path = _manifest_path(turn_id, data_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    entries = data.get("entries")
    if not isinstance(entries, list):
        data["entries"] = []
    data["turn_id"] = str(data.get("turn_id") or _safe_turn_id(turn_id))
    return data


def _next_timestamp(base: Path) -> float:
    now = time.time()
    latest = 0.0
    try:
        for directory in base.iterdir():
            if not directory.is_dir():
                continue
            manifest = load_manifest(directory.name)
            if manifest:
                try:
                    latest = max(latest, float(manifest.get("created_at") or 0.0))
                except (TypeError, ValueError):
                    pass
    except OSError:
        pass
    if latest >= now:
        now = latest + 1e-6
    return now


def _save_manifest(manifest: dict[str, Any], data_dir: str | Path | None = None) -> None:
    manifest["updated_at"] = time.time()
    directory = turn_dir(str(manifest["turn_id"]), data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(directory / MANIFEST_NAME, payload)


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
# 预览与恢复
# ---------------------------------------------------------------------------
def list_turns(
    session_id: str | None = None, data_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    """按时间从新到旧列出历史回合（可按会话筛选）。"""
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
        item["reason"] = _record_notice(entry) or "原文件超过 20 MB，未备份，无法还原"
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
        prune_turns(data_dir=data_dir)
    return {
        "ok": not errors,
        "turn_id": turn_id,
        "restored": restored,
        "deleted": deleted,
        "skipped": skipped,
        "errors": errors,
    }


def _prune_empty_parents(parent: Path, root: Path | None) -> None:
    """删除新建文件后，向上清理因此变空的父目录（不越过工作区根）。"""
    if root is None:
        return
    try:
        stop = root.resolve()
    except (OSError, RuntimeError):
        return
    current = parent
    while True:
        try:
            resolved = current.resolve()
        except (OSError, RuntimeError):
            return
        if resolved == stop:
            return
        try:
            resolved.relative_to(stop)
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
