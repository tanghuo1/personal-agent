"""对话历史读写（规格 3.2.3 / CLI v2 P2-4，P2-3：JSONL 追加式存储）。

存储格式：``history.json`` 实际是 JSONL —— 一行一个 JSON object，UTF-8 无
BOM，行尾 ``\\n``。追加只做一次 ``write`` + ``flush``，不再整份读改写；只有
超过 ``HISTORY_MAX_ENTRIES`` 时才 compact 一次。读取从文件尾部按块倒读，
凑够需要的条数即停，不把整个文件读进内存。

兼容旧版 JSON 数组文件：读取照旧解析；下一次 append 时先写临时文件再原子
替换，一次性迁移为 JSONL（迁移失败保留原文件，不丢已有数据）。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Iterable

from .paths import history_path, now_iso

logger = logging.getLogger(__name__)

# 历史文件条数上限（CLI v2 P2-4）：超限时裁剪最旧记录。
# 配置项 HISTORY_MAX_ENTRIES；<= 0 表示不限制（保留旧行为）。
DEFAULT_HISTORY_MAX_ENTRIES = 500

#: 从文件尾部倒读的块大小（P2-3）。
TAIL_CHUNK_SIZE = 64 * 1024
#: 判断旧 JSON 数组文件时探测的头部字节数。
_HEAD_PROBE_BYTES = 4096

# 追加后的条数缓存：key = 绝对路径，value = (size, mtime_ns, count)。
# append 保持 O(1)：文件没有被别的进程改动时直接用缓存判断是否超限，
# stat 不匹配才回退到一次全量计数。
_COUNT_CACHE: dict[str, tuple[int, int, int]] = {}


def _max_entries() -> int:
    """读取历史条数上限。

    优先用环境变量 ``HISTORY_MAX_ENTRIES``；未设置时用默认值 500。
    非法取值回退到默认值，<= 0 表示不限制。
    """
    raw = os.getenv("HISTORY_MAX_ENTRIES", "").strip()
    if not raw:
        return DEFAULT_HISTORY_MAX_ENTRIES
    try:
        value = int(raw)
    except ValueError:
        logger.warning("HISTORY_MAX_ENTRIES 取值非法：%r，回退 %d", raw, DEFAULT_HISTORY_MAX_ENTRIES)
        return DEFAULT_HISTORY_MAX_ENTRIES
    return value


def _resolve_path(path: Path | None) -> Path:
    return Path(path) if path is not None else history_path()


def _cache_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _invalidate_cache(path: Path) -> None:
    _COUNT_CACHE.pop(_cache_key(path), None)


def _refresh_cache(path: Path, count: int) -> None:
    try:
        stat = path.stat()
    except OSError:
        _invalidate_cache(path)
        return
    _COUNT_CACHE[_cache_key(path)] = (stat.st_size, stat.st_mtime_ns, count)


def _starts_with_array(path: Path) -> bool:
    """文件（跳过 BOM/空白）是否以 ``[`` 开头——旧版 JSON 数组格式。"""
    try:
        with path.open("rb") as handle:
            head = handle.read(_HEAD_PROBE_BYTES)
    except OSError:
        return False
    head = head.lstrip(b"\xef\xbb\xbf").lstrip()
    return head.startswith(b"[")


def _parse_legacy(path: Path) -> list[dict]:
    """解析旧版 JSON 数组文件；损坏/结构非法时按空列表处理。"""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        logger.warning("历史文件（旧 JSON 数组）解析失败，按空处理：%s", exc)
        return []
    if not isinstance(parsed, list):
        logger.warning("历史文件结构异常（不是数组），按空处理")
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _parse_line(raw: bytes) -> dict | None:
    """解析一行 JSONL；空行静默跳过，坏行 warning 后跳过，绝不抛异常。"""
    text = raw.decode("utf-8", errors="replace").strip().lstrip("﻿")
    if not text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        logger.warning("历史 JSONL 坏行已跳过：%s", text[:80])
        return None
    if not isinstance(value, dict):
        logger.warning("历史 JSONL 行不是对象，已跳过：%s", text[:80])
        return None
    return value


def _read_all_jsonl(path: Path) -> list[dict]:
    entries: list[dict] = []
    try:
        with path.open("rb") as handle:
            for raw in handle:
                record = _parse_line(raw)
                if record is not None:
                    entries.append(record)
    except OSError as exc:
        logger.warning("读取历史 JSONL 失败，按空处理：%s", exc)
        return []
    return entries


def _read_tail_jsonl(path: Path, limit: int) -> list[dict]:
    """从文件尾部按 ``TAIL_CHUNK_SIZE`` 倒读，返回最后 ``limit`` 条（升序）。"""
    if limit <= 0:
        return []
    entries: list[dict] = []
    buffer = b""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        while position > 0 and len(entries) < limit:
            read_size = min(TAIL_CHUNK_SIZE, position)
            position -= read_size
            handle.seek(position)
            buffer = handle.read(read_size) + buffer
            lines = buffer.split(b"\n")
            if position > 0:
                # 第一段可能是不完整行，留给更早的块拼接。
                buffer = lines[0]
                candidates = lines[1:]
            else:
                buffer = b""
                candidates = lines
            for raw in reversed(candidates):
                record = _parse_line(raw)
                if record is None:
                    continue
                entries.append(record)
                if len(entries) >= limit:
                    break
    entries.reverse()
    return entries


def _count_jsonl(path: Path) -> int:
    count = 0
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if _parse_line(raw) is not None:
                    count += 1
    except OSError:
        return 0
    return count


def _entry_count(path: Path) -> int:
    """有效历史条数（带 stat 缓存；文件变化时重新计数）。"""
    try:
        stat = path.stat()
    except OSError:
        _invalidate_cache(path)
        return 0
    key = _cache_key(path)
    cached = _COUNT_CACHE.get(key)
    if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
        return cached[2]
    count = len(_parse_legacy(path)) if _starts_with_array(path) else _count_jsonl(path)
    _COUNT_CACHE[key] = (stat.st_size, stat.st_mtime_ns, count)
    return count


def _update_cache_after_append(
    path: Path, before: int, size_before: int, written: int
) -> None:
    try:
        stat = path.stat()
    except OSError:
        _invalidate_cache(path)
        return
    if stat.st_size == size_before + written:
        _COUNT_CACHE[_cache_key(path)] = (stat.st_size, stat.st_mtime_ns, before + 1)
    else:
        # 期间有别的进程写过：缓存失效，下次重新计数。
        _invalidate_cache(path)


def read_history(path: Path | None = None) -> list[dict]:
    """读取全部有效历史条目（兼容旧 JSON 数组与 JSONL）。"""
    target = _resolve_path(path)
    if not target.is_file():
        return []
    if _starts_with_array(target):
        return _parse_legacy(target)
    return _read_all_jsonl(target)


def count_history(path: Path | None = None) -> int:
    """返回历史有效条目数（JSONL 逐行统计，不构建完整列表）。"""
    target = _resolve_path(path)
    if not target.is_file():
        return 0
    return _entry_count(target)


def load_history(limit: int, path: Path | None = None) -> list[dict]:
    """返回最近 ``limit`` 条对话历史；``limit <= 0`` 返回空列表。

    语义与旧版一致：只按条数截断，不受文件上限影响。JSONL 从文件尾部
    倒读，凑够 ``limit`` 条即停；旧 JSON 数组照旧整份解析。
    ``path`` 非空时读写该文件（daemon 的每会话历史）；为空时沿用全局路径。
    """
    if not isinstance(limit, int) or limit <= 0:
        return []
    target = _resolve_path(path)
    if not target.is_file():
        return []
    if _starts_with_array(target):
        entries = _parse_legacy(target)[-limit:]
    else:
        entries = _read_tail_jsonl(target, limit)
    logger.info("读取历史：最近 %d 条（limit=%d）", len(entries), limit)
    return entries


def _write_history_atomic(path: Path, entries: Iterable[dict]) -> None:
    """把条目原子写成 JSONL（临时文件 + os.replace）；失败向上抛出。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False))
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def write_history(entries: Iterable[dict], *, path: Path | None = None) -> None:
    """整份写入历史（快照恢复用）：原子替换成 JSONL。

    非 dict 条目会被跳过；写入失败只记 warning（保持旧版
    ``write_json_atomic`` 的不抛异常语义）。
    """
    target = _resolve_path(path)
    valid = [item for item in entries if isinstance(item, dict)]
    try:
        _write_history_atomic(target, valid)
    except OSError as exc:
        logger.warning("写入历史文件失败（保留原文件）：%s", exc)
        return
    _refresh_cache(target, len(valid))
    logger.info("写入历史：%d 条（JSONL）", len(valid))


def _compact_jsonl(path: Path, limit: int) -> None:
    """超限时 compact：只保留最后 ``limit`` 条并原子重写。"""
    try:
        entries = _read_tail_jsonl(path, limit)
        _write_history_atomic(path, entries)
    except OSError as exc:
        logger.warning("历史 compact 失败（保留原文件）：%s", exc)
        _invalidate_cache(path)
        return
    _refresh_cache(path, len(entries))
    logger.info("历史条数超过上限 %d，已压缩为最后 %d 条", limit, len(entries))


def _migrate_legacy(path: Path, record: dict, limit: int) -> None:
    """把旧 JSON 数组迁移成 JSONL；失败时原文件保持不变。"""
    entries = _parse_legacy(path)
    entries.append(record)
    if limit > 0 and len(entries) > limit:
        removed = len(entries) - limit
        entries = entries[-limit:]
        logger.info("历史条数超过上限 %d，迁移时裁剪最旧的 %d 条", limit, removed)
    try:
        _write_history_atomic(path, entries)
    except OSError as exc:
        logger.warning(
            "旧历史迁移为 JSONL 失败（原文件保持不变，本次追加未写入）：%s", exc
        )
        _invalidate_cache(path)
        return
    _refresh_cache(path, len(entries))
    logger.info("已将旧 JSON 数组历史迁移为 JSONL：%d 条", len(entries))


def append_history(entry: dict, *, path: Path | None = None) -> None:
    """追加一条对话历史并持久化；缺省 ``timestamp`` 时自动补当前时间。

    JSONL 下只做一次追加写（write + flush，O(1)）；只有超过
    ``HISTORY_MAX_ENTRIES`` 时才 compact 一次。旧 JSON 数组文件会在本次
    追加时原子迁移为 JSONL。``path`` 非空时写该文件（daemon 的每会话历史）。
    """
    if not isinstance(entry, dict) or "role" not in entry or "content" not in entry:
        logger.warning("历史条目缺少 role/content，已忽略")
        return
    record = dict(entry)
    record.setdefault("timestamp", now_iso())
    target = _resolve_path(path)
    limit = _max_entries()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("创建历史目录失败：%s", exc)
        return

    if _starts_with_array(target):
        _migrate_legacy(target, record, limit)
        return

    line = json.dumps(record, ensure_ascii=False) + "\n"
    payload = line.encode("utf-8")
    try:
        size_before = target.stat().st_size
    except OSError:
        size_before = 0
    before = _entry_count(target) if size_before else 0

    try:
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
    except OSError as exc:
        logger.warning("追加历史失败：%s", exc)
        return

    _update_cache_after_append(target, before, size_before, len(payload))
    total = before + 1
    if limit > 0 and total > limit:
        _compact_jsonl(target, limit)
        total = limit
    logger.info("追加历史：role=%s 共 %d 条", record.get("role"), total)


__all__ = [
    "DEFAULT_HISTORY_MAX_ENTRIES",
    "TAIL_CHUNK_SIZE",
    "append_history",
    "count_history",
    "load_history",
    "read_history",
    "write_history",
]