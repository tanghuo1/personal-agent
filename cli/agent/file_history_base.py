"""文件历史底层工具：路径、清单与原子写入（由 :mod:`agent.file_history` re-export）。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from agent import config as _config

logger = logging.getLogger("agent.file_history")

#: 每轮目录内的清单文件名（内部元数据）。
MANIFEST_NAME = "manifest.json"

_SAFE_TURN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DEFAULT_TURN_ID = "default"
_DEFAULT_SESSION_ID = "default"

_LOCK = threading.RLock()

def _safe_turn_id(turn_id: object) -> str:
    raw = str(turn_id or "").strip() or _DEFAULT_TURN_ID
    if raw in {".", ".."}:
        raw = _DEFAULT_TURN_ID
    safe = _SAFE_TURN_RE.sub("_", raw)[:80].strip("._-")
    return safe or _DEFAULT_TURN_ID



def history_root(data_dir: str | Path | None = None) -> Path:
    """返回 ``<DATA_DIR>/file-history``。"""
    base = Path(data_dir) if data_dir is not None else _config.get_settings().data_dir
    return base / _config.FILE_HISTORY_DIRNAME


#: 文件历史目录结构的当前版本（根目录 ``.schema-version`` 标记）。
FILE_HISTORY_SCHEMA_VERSION = 1
SCHEMA_MARKER_NAME = ".schema-version"


def ensure_history_schema(data_dir: str | Path | None = None) -> bool:
    """确保 ``file-history`` 目录带当前结构版本标记。

    目录已存在但缺少版本标记（旧版本留下的）时，先调用
    ``daemon/backups.py`` 的 ``create_daily_backup`` 备份数据目录，再把
    旧清单一并规范到当前版本并写标记；返回是否执行了迁移。幂等：标记
    已是最新时不做任何写入/备份。
    """
    base = Path(data_dir) if data_dir is not None else _config.get_settings().data_dir
    root = history_root(base)
    marker = root / SCHEMA_MARKER_NAME
    if root.is_dir():
        current: int | None = None
        try:
            current = int(marker.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            current = None
        if current is not None and current >= FILE_HISTORY_SCHEMA_VERSION:
            return False
        try:
            from daemon.backups import create_daily_backup

            create_daily_backup(base)
        except Exception as exc:  # noqa: BLE001 - 备份失败不阻止迁移
            logger.warning("文件历史迁移前备份失败（已忽略）：%s", exc)
        with _LOCK:
            for directory in sorted(root.iterdir()):
                if not directory.is_dir():
                    continue
                manifest = load_manifest(directory.name, base)
                if (
                    manifest is not None
                    and manifest.get("version") != FILE_HISTORY_SCHEMA_VERSION
                ):
                    manifest["version"] = FILE_HISTORY_SCHEMA_VERSION
                    _save_manifest(manifest, base)
            _atomic_write_bytes(
                marker, f"{FILE_HISTORY_SCHEMA_VERSION}\n".encode("utf-8")
            )
        return True
    root.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(marker, f"{FILE_HISTORY_SCHEMA_VERSION}\n".encode("utf-8"))
    return False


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
        # A1：不传值时默认用真实工作目录（workspace_base），全盘模式下
        # 不再放大到盘符根。
        root = _config.workspace_base()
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

