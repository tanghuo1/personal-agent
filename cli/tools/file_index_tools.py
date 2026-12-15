"""本地文件索引（阶段 D′ D3）：SQLite FTS5 全文索引的建立 / 搜索 / 状态 / 清理。

索引库固定为 ``DATA_DIR/file_index.sqlite``，只使用标准库 ``sqlite3``：

- ``files``     普通表，保存 path / root / name / mtime / size / content；
- ``files_fts`` FTS5 虚表（trigram 分词，支持中文等 CJK 子串检索），
                冗余保存 path / name / content；
- ``meta``      key/value，记录 ``last_built`` 等元信息。

约定：
- 建索引是增量式的：mtime 未变的文件跳过，磁盘上已删除的文件从索引移除；
- 单文件 > 2MB 跳过；内容含 ``\\x00`` 视为二进制跳过；入索引前仍会剔除 ``\\x00``；
- FTS5 未编译进当前 SQLite 时返回可读错误，而不是抛异常；
- 路径统一用 ``pathlib`` 处理，兼容 Windows 中文路径。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from agent.memory.paths import data_dir, now_iso

from . import fail, ok, validate_params
from .path_safety import canonical

logger = logging.getLogger(__name__)

INDEX_FILENAME = "file_index.sqlite"
DEFAULT_MAX_FILES = 5000
MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_EXTENSIONS = [
    ".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".html", ".log",
]
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 200
SNIPPET_RADIUS = 80
# trigram 分词要求查询串至少 3 个字符，短查询改用 LIKE 兜底。
_TRIGRAM_MIN_CHARS = 3
# 单次搜索最多从 FTS 取多少候选再按 root 过滤 / 截断，防止大索引拖垮内存。
_MAX_CANDIDATES = 2000

_EXCLUDED_DIRS = frozenset(
    name.casefold()
    for name in (".git", "node_modules", "__pycache__", ".venv", "dist", "build")
)

# FTS5 是否可用：只在确认可用后缓存 True，避免每次连接都扫 PRAGMA。
_fts5_available: bool = False


# ---------------------------------------------------------------------------
# 数据库连接与建表
# ---------------------------------------------------------------------------
def _db_path() -> Path:
    """返回索引库路径：``DATA_DIR/file_index.sqlite``。"""
    return data_dir() / INDEX_FILENAME


def _fts5_error(conn: sqlite3.Connection) -> str | None:
    """检查当前 SQLite 是否编译了 FTS5；不支持时返回可读原因。"""
    global _fts5_available
    if _fts5_available:
        return None
    try:
        options = {str(row[0]) for row in conn.execute("PRAGMA compile_options")}
    except sqlite3.Error as exc:
        return f"无法读取 SQLite 编译选项：{exc}"
    if not any(option == "ENABLE_FTS5" or "ENABLE_FTS5" in option for option in options):
        return (
            "当前 SQLite 未启用 FTS5 全文索引（PRAGMA compile_options 中没有 "
            "ENABLE_FTS5），无法建立文件索引。请换用带 FTS5 的 Python/SQLite 构建。"
        )
    _fts5_available = True
    return None


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,
        root TEXT NOT NULL,
        name TEXT NOT NULL,
        mtime REAL NOT NULL,
        size INTEGER NOT NULL,
        content TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
        path UNINDEXED,
        name,
        content,
        tokenize='trigram'
    )
    """,
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """建立普通表 / FTS5 虚表 / meta 表（幂等）。"""
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    conn.commit()


def _open_index(*, write: bool) -> sqlite3.Connection | None:
    """打开索引库。

    参数：write 为 True 时创建目录/库文件与表结构；False 时只打开已存在的库。
    返回：连接对象；只读模式下库不存在返回 None。
    """
    path = _db_path()
    if not write:
        if not path.exists():
            return None
        return sqlite3.connect(str(path), timeout=10)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    _ensure_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# 参数与路径小工具
# ---------------------------------------------------------------------------
def _coerce_int(value: Any, default: int) -> int:
    """把参数里的整数（或纯数字字符串）转成 int；其它类型回退默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("+").isdigit():
        return int(value.strip())
    return default


def _normalize_path(value: Any, *, require_dir: bool) -> tuple[Path | None, str | None]:
    """把参数里的路径规范成绝对 Path。

    参数：value 为原始参数；require_dir 为 True 时要求目标存在且是目录。
    返回：(Path, None) 或 (None, 可读错误)。
    """
    if not isinstance(value, str) or not value.strip():
        return None, "路径必须是非空字符串（绝对路径）"
    try:
        candidate = Path(value.strip()).expanduser()
    except (OSError, ValueError) as exc:
        return None, f"路径无效：{exc}"
    if not candidate.is_absolute():
        return None, f"路径必须是绝对路径：{value!r}"
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(candidate)))
    if require_dir and not resolved.is_dir():
        return None, f"目录不存在或不是目录：{resolved}"
    return resolved, None


def _normalize_extensions(value: Any) -> tuple[set[str] | None, str | None]:
    """规范化扩展名列表：小写、补前导点；None 使用默认列表。"""
    if value is None:
        items: Any = DEFAULT_EXTENSIONS
    else:
        items = value
    if not isinstance(items, list) or not items:
        return None, "extensions 必须是非空字符串数组"
    extensions: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            return None, "extensions 的每一项都必须是非空字符串"
        text = item.strip().lower()
        if not text.startswith("."):
            text = "." + text
        extensions.add(text)
    return extensions, None


def _iter_files(root: Path) -> Iterator[Path]:
    """遍历 root 下的文件，跳过固定的大目录。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name.casefold() not in _EXCLUDED_DIRS
        )
        for filename in sorted(filenames):
            yield Path(dirpath) / filename


def _is_under(path: Path, root: Path) -> bool:
    """判断 path 是否位于 root 目录内（含 root 自身）。

    两边先 ``canonical()``：Windows 8.3 短名与长名混用时直接比较会误判。
    """
    try:
        canonical(path).relative_to(canonical(root))
    except ValueError:
        return False
    return True


def _iso_from_epoch(value: Any) -> str:
    """把 epoch 秒转成本地时间 ISO 字符串；非法值返回空串。"""
    try:
        return datetime.fromtimestamp(float(value)).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _make_snippet(content: str, query: str) -> str:
    """截取命中位置前后各 80 个字符的片段，无命中时取开头。"""
    text = " ".join(str(content).split())
    if not text:
        return ""
    needle = query.lower()
    position = text.lower().find(needle) if needle else -1
    if position < 0 and needle:
        # 多词查询或空白被折叠时，退化为第一个词。
        first_word = needle.split(" ", 1)[0]
        position = text.lower().find(first_word) if first_word else -1
    if position < 0:
        position = 0
    start = max(0, position - SNIPPET_RADIUS)
    end = min(len(text), position + max(len(needle), 1) + SNIPPET_RADIUS)
    snippet = text[start:end]
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


def _like_pattern(query: str) -> str:
    """构造 LIKE 模式，转义 ``\\`` / ``%`` / ``_``。"""
    escaped = (
        query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


# ---------------------------------------------------------------------------
# 索引写入 / 删除小工具
# ---------------------------------------------------------------------------
def _upsert_file(
    conn: sqlite3.Connection,
    *,
    path: str,
    root: str,
    name: str,
    mtime: float,
    size: int,
    content: str,
) -> None:
    """写入或更新一条索引记录（普通表 + FTS5 虚表）。"""
    conn.execute(
        """
        INSERT INTO files (path, root, name, mtime, size, content)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            root = excluded.root,
            name = excluded.name,
            mtime = excluded.mtime,
            size = excluded.size,
            content = excluded.content
        """,
        (path, root, name, float(mtime), int(size), content),
    )
    conn.execute("DELETE FROM files_fts WHERE path = ?", (path,))
    conn.execute(
        "INSERT INTO files_fts (path, name, content) VALUES (?, ?, ?)",
        (path, name, content),
    )


def _delete_file(conn: sqlite3.Connection, path: str) -> None:
    """从普通表和 FTS5 虚表删除一条记录。"""
    conn.execute("DELETE FROM files WHERE path = ?", (path,))
    conn.execute("DELETE FROM files_fts WHERE path = ?", (path,))


# ---------------------------------------------------------------------------
# 工具 1：file_index_build（mutating，低风险写）
# ---------------------------------------------------------------------------
def file_index_build(params: dict) -> dict:
    """建立或增量更新本地文件索引。

    参数：params = {
        "root": str（必填，绝对路径）,
        "max_files": int（可选，默认 5000）,
        "extensions": list[str]（可选，默认 DEFAULT_EXTENSIONS）,
    }
    - 跳过 .git / node_modules / __pycache__ / .venv / dist / build；
    - 单文件 > 2MB、二进制（含 ``\\x00``）、读取失败都计为 skipped；
    - mtime 未变跳过；磁盘上已删除的文件从索引移除；
    - 返回 data = {"root", "indexed", "skipped", "removed", "total"}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    root, path_error = _normalize_path(checked.get("root"), require_dir=True)
    if path_error or root is None:
        return fail(path_error or "root 必须是已存在的目录")

    max_files = _coerce_int(checked.get("max_files"), DEFAULT_MAX_FILES)
    if max_files < 1:
        return fail("max_files 必须是正整数")

    extensions, ext_error = _normalize_extensions(checked.get("extensions"))
    if ext_error or extensions is None:
        return fail(ext_error or "extensions 无效")

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_index(write=True)
        if conn is None:  # 理论上不会发生，防御性处理
            return fail("无法打开索引数据库")
        fts_error = _fts5_error(conn)
        if fts_error:
            return fail(fts_error)

        root_text = str(root)
        existing: dict[str, float] = {
            str(row[0]): float(row[1])
            for row in conn.execute(
                "SELECT path, mtime FROM files WHERE root = ?", (root_text,)
            )
        }

        indexed = 0
        skipped = 0
        candidates = 0
        with conn:
            for file_path in _iter_files(root):
                if candidates >= max_files:
                    break
                if file_path.suffix.lower() not in extensions:
                    continue
                candidates += 1
                try:
                    stat = file_path.stat()
                except OSError as exc:
                    logger.warning("读取文件信息失败，跳过：%s（%s）", file_path, exc)
                    skipped += 1
                    continue
                if stat.st_size > MAX_FILE_BYTES:
                    skipped += 1
                    continue

                path_text = str(file_path)
                if path_text in existing and existing[path_text] == stat.st_mtime:
                    skipped += 1
                    continue

                try:
                    raw = file_path.read_bytes()
                except OSError as exc:
                    logger.warning("读取文件失败，跳过：%s（%s）", file_path, exc)
                    skipped += 1
                    continue
                if b"\x00" in raw:
                    skipped += 1
                    continue

                content = raw.decode("utf-8", errors="replace").replace("\x00", "")
                _upsert_file(
                    conn,
                    path=path_text,
                    root=root_text,
                    name=file_path.name,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    content=content,
                )
                indexed += 1

            removed = 0
            for (stored_path,) in list(
                conn.execute("SELECT path FROM files WHERE root = ?", (root_text,))
            ):
                if not Path(stored_path).exists():
                    _delete_file(conn, str(stored_path))
                    removed += 1

            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('last_built', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (now_iso(),),
            )

        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM files WHERE root = ?", (root_text,)
            ).fetchone()[0]
        )
    except sqlite3.Error as exc:
        logger.warning("建立文件索引失败：%s", exc)
        return fail(f"建立文件索引失败：{exc}")
    finally:
        if conn is not None:
            conn.close()

    return ok(
        {
            "root": root_text,
            "indexed": indexed,
            "skipped": skipped,
            "removed": removed,
            "total": total,
        },
        f"索引完成：新增/更新 {indexed} 个，跳过 {skipped} 个，"
        f"移除 {removed} 个，当前共 {total} 个文件",
    )


# ---------------------------------------------------------------------------
# 工具 2：file_index_search（只读）
# ---------------------------------------------------------------------------
def file_index_search(params: dict) -> dict:
    """在全文索引中搜索文件内容。

    参数：params = {
        "query": str（必填）,
        "limit": int（可选，默认 20，最大 200）,
        "root": str（可选，只搜索该目录内的文件）,
    }
    返回：data = {"query", "count", "results": [{path, name, snippet, mtime,
          size}, ...]}；无结果时 results 为 []。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_query = checked.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        return fail("query 必须是非空字符串")
    query = raw_query.strip()

    limit = _coerce_int(checked.get("limit"), DEFAULT_SEARCH_LIMIT)
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))

    search_root: Path | None = None
    root_value = checked.get("root")
    if root_value is not None:
        search_root, root_error = _normalize_path(root_value, require_dir=False)
        if root_error or search_root is None:
            return fail(root_error or "root 无效")

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_index(write=False)
        if conn is None:
            return ok(
                {"query": query, "count": 0, "results": []},
                "文件索引尚未建立，请先用 file_index_build 建立索引",
            )
        fts_error = _fts5_error(conn)
        if fts_error:
            return fail(fts_error)

        fetch_limit = min(max(limit * 20, 200), _MAX_CANDIDATES)
        if len(query) < _TRIGRAM_MIN_CHARS:
            # trigram 不支持 1~2 字查询，退化为 LIKE 子串匹配。
            pattern = _like_pattern(query)
            rows = conn.execute(
                """
                SELECT path, name, mtime, size, content
                FROM files
                WHERE content LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\'
                ORDER BY mtime DESC
                LIMIT ?
                """,
                (pattern, pattern, fetch_limit),
            ).fetchall()
        else:
            match_expr = '"' + query.replace('"', '""') + '"'
            rows = conn.execute(
                """
                SELECT f.path, f.name, f.mtime, f.size, f.content
                FROM files_fts
                JOIN files AS f ON f.path = files_fts.path
                WHERE files_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match_expr, fetch_limit),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for path, name, mtime, size, content in rows:
            if len(results) >= limit:
                break
            stored = Path(str(path))
            if search_root is not None and not _is_under(stored, search_root):
                continue
            results.append(
                {
                    "path": str(path),
                    "name": str(name),
                    "snippet": _make_snippet(content, query),
                    "mtime": _iso_from_epoch(mtime),
                    "size": int(size),
                }
            )
    except sqlite3.Error as exc:
        logger.warning("搜索文件索引失败：%s", exc)
        return fail(f"搜索文件索引失败：{exc}")
    finally:
        if conn is not None:
            conn.close()

    return ok(
        {"query": query, "count": len(results), "results": results},
        f"找到 {len(results)} 个匹配文件",
    )


# ---------------------------------------------------------------------------
# 工具 3：file_index_status（只读）
# ---------------------------------------------------------------------------
def file_index_status(params: dict) -> dict:
    """返回索引概况。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"roots", "total_files", "total_bytes", "last_built"}；
          索引库不存在时 roots=[]、计数为 0、last_built=None。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    empty = {
        "roots": [],
        "total_files": 0,
        "total_bytes": 0,
        "last_built": None,
    }
    if not _db_path().exists():
        return ok(empty, "文件索引尚未建立")

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_index(write=False)
        if conn is None:
            return ok(empty, "文件索引尚未建立")
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "files" not in tables:
            return ok(empty, "文件索引尚未建立")

        roots = [
            str(row[0])
            for row in conn.execute("SELECT DISTINCT root FROM files ORDER BY root")
        ]
        total_files, total_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files"
        ).fetchone()
        last_built: str | None = None
        if "meta" in tables:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_built'"
            ).fetchone()
            if row is not None:
                last_built = str(row[0])
    except sqlite3.Error as exc:
        logger.warning("读取文件索引状态失败：%s", exc)
        return fail(f"读取文件索引状态失败：{exc}")
    finally:
        if conn is not None:
            conn.close()

    data = {
        "roots": roots,
        "total_files": int(total_files),
        "total_bytes": int(total_bytes),
        "last_built": last_built,
    }
    return ok(
        data,
        f"索引共 {int(total_files)} 个文件、{int(total_bytes)} 字节，"
        f"覆盖 {len(roots)} 个目录",
    )


# ---------------------------------------------------------------------------
# 工具 4：file_index_clear（mutating，需确认）
# ---------------------------------------------------------------------------
def file_index_clear(params: dict) -> dict:
    """清空索引：指定 root 时只清该目录，不传 root 时清空全部。

    参数：params = {"root": str（可选）}。
    返回：data = {"root", "removed"}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    root: Path | None = None
    root_value = checked.get("root")
    if root_value is not None:
        root, root_error = _normalize_path(root_value, require_dir=False)
        if root_error or root is None:
            return fail(root_error or "root 无效")

    if not _db_path().exists():
        return ok({"root": str(root) if root else None, "removed": 0}, "索引为空，无需清理")

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_index(write=True)
        if conn is None:
            return ok({"root": str(root) if root else None, "removed": 0}, "索引为空，无需清理")
        removed = 0
        with conn:
            if root is None:
                removed = int(
                    conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                )
                conn.execute("DELETE FROM files_fts")
                conn.execute("DELETE FROM files")
                conn.execute("DELETE FROM meta WHERE key = 'last_built'")
            else:
                stored_paths = [
                    str(row[0]) for row in conn.execute("SELECT path FROM files")
                ]
                for stored_path in stored_paths:
                    if _is_under(Path(stored_path), root):
                        _delete_file(conn, stored_path)
                        removed += 1
    except sqlite3.Error as exc:
        logger.warning("清理文件索引失败：%s", exc)
        return fail(f"清理文件索引失败：{exc}")
    finally:
        if conn is not None:
            conn.close()

    scope = f"目录 {root}" if root is not None else "全部索引"
    return ok(
        {"root": str(root) if root is not None else None, "removed": removed},
        f"已清理{scope}：移除 {removed} 个文件记录",
    )


__all__ = [
    "DEFAULT_EXTENSIONS",
    "DEFAULT_MAX_FILES",
    "INDEX_FILENAME",
    "MAX_FILE_BYTES",
    "file_index_build",
    "file_index_clear",
    "file_index_search",
    "file_index_status",
]
