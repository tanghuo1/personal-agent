"""L5 每日数据备份：DATA_DIR → ``backups/YYYY-MM-DD.zip``，只保留最近 7 份。

daemon 每天首次启动时调用 :func:`create_daily_backup`：当天已有备份就跳过，
否则把数据目录（不含 ``backups/`` 自身）打成 zip，并清理超出保留份数的旧备份。
所有异常只记日志、不阻止 daemon 启动。
"""

from __future__ import annotations

import logging
import os
import re
import zipfile
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

BACKUP_DIRNAME = "backups"
BACKUP_KEEP = 7
_DATE_ZIP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.zip$")


def backups_dir(data_dir: str | Path) -> Path:
    """返回数据目录下的备份目录 ``<data_dir>/backups``。"""
    return Path(data_dir) / BACKUP_DIRNAME


def _coerce_day(today: date | datetime | str | None) -> date:
    """把 ``today`` 规范为 ``date``；省略时取本地今天。"""
    if today is None:
        return date.today()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    if isinstance(today, str):
        return datetime.strptime(today.strip()[:10], "%Y-%m-%d").date()
    raise TypeError(f"不支持的日期类型：{type(today).__name__}")


def prune_backups(backup_root: str | Path, keep: int = BACKUP_KEEP) -> list[Path]:
    """只保留文件名日期最新的 ``keep`` 份 ``YYYY-MM-DD.zip``，返回被删除的路径。"""
    root = Path(backup_root)
    if not root.is_dir():
        return []
    keep_count = max(1, int(keep))
    dated: list[tuple[str, Path]] = []
    for path in root.iterdir():
        if not path.is_file():
            continue
        match = _DATE_ZIP_RE.match(path.name)
        if match:
            dated.append((match.group(1), path))
    dated.sort(key=lambda item: item[0], reverse=True)
    removed: list[Path] = []
    for _day, path in dated[keep_count:]:
        try:
            path.unlink()
            removed.append(path)
        except OSError as exc:
            logger.warning("删除旧备份失败（已忽略）：%s（%s）", path, exc)
    return removed


def _build_archive(data_dir: Path, backup_root: Path, target: Path) -> None:
    """把 ``data_dir`` 中除 ``backups/`` 外的文件写入 ``target`` zip。"""
    backup_resolved = backup_root.resolve()
    base_resolved = data_dir.resolve()
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(data_dir.rglob("*")):
            if not path.is_file():
                continue
            resolved = path.resolve()
            if resolved == backup_resolved or resolved.is_relative_to(backup_resolved):
                continue
            if resolved == base_resolved:
                continue
            try:
                arcname = path.relative_to(data_dir).as_posix()
                archive.write(path, arcname)
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                # 正在被占用的数据库/WAL 等单个文件失败不拖垮整次备份。
                logger.warning("备份跳过文件 %s（%s）", path, exc)


def create_daily_backup(
    data_dir: str | Path,
    *,
    today: date | datetime | str | None = None,
    keep: int = BACKUP_KEEP,
) -> Path | None:
    """生成当天备份（同一天只生成一次），并清理旧备份。

    参数：data_dir 为要备份的数据目录；today 可注入日期（测试用）；
          keep 为保留份数（默认 7）。
    返回：当天 zip 的路径；数据目录不存在或写入失败时返回 ``None``。
    """
    base = Path(data_dir)
    if not base.is_dir():
        logger.debug("数据目录不存在，跳过每日备份：%s", base)
        return None
    backup_root = backups_dir(base)
    day_text = _coerce_day(today).isoformat()
    target = backup_root / f"{day_text}.zip"
    tmp_path: Path | None = None
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            tmp_path = backup_root / f".{day_text}.zip.{os.getpid()}.tmp"
            _build_archive(base, backup_root, tmp_path)
            os.replace(tmp_path, target)
            tmp_path = None
            logger.info("每日数据备份完成：%s", target)
        prune_backups(backup_root, keep)
        return target
    except Exception as exc:  # noqa: BLE001 - 备份失败不能阻止 daemon 启动
        logger.warning("每日数据备份失败（已忽略）：%s（%s）", target, exc)
        return None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


__all__ = [
    "BACKUP_DIRNAME",
    "BACKUP_KEEP",
    "backups_dir",
    "create_daily_backup",
    "prune_backups",
]
