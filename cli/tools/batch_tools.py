"""批量搜索与批量读取工具。

解决「读一个文件算一次工具调用」的低效问题：
- :func:`grep_files`：一次在目录树里按正则搜索，返回多条 ``file/line/text``；
- :func:`read_many`：一次读取最多 20 个文件，单个失败不影响其他。

两者都是只读工具（``mutating=False``），路径复用 ``file_tools._resolve_in_root``
的边界检查（``..`` 穿越、根外路径、符号链接/联接点、全盘模式）。

两个工具都带总量上限，避免一次性把上下文撑爆：
- ``grep_files`` 的 ``max_chars``（默认 8000）限制返回命中内容的总字符数；
- ``read_many`` 的 ``max_total_chars``（默认 20000）限制整批返回内容总量。
截断时返回里会有 ``notice`` 提醒模型缩小范围；未截断时该字段不存在。
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections import deque
from pathlib import Path
from typing import Any

from agent import config as _config

from . import fail, ok, validate_params
from .file_tools import _resolve_in_root
from .path_safety import is_link_like

#: read_many 一次最多读取的文件数。
MAX_PATHS = 20
#: read_many 单文件默认/最大字符数。
DEFAULT_MAX_CHARS_PER_FILE = 2000
MAX_CHARS_PER_FILE = 20000
#: read_many 整批默认/最大字符数（所有文件 content 之和）。
DEFAULT_MAX_TOTAL_CHARS = 20000
MAX_TOTAL_CHARS = 100000
#: grep_files 默认/最大命中数。
DEFAULT_MAX_RESULTS = 50
MAX_MAX_RESULTS = 1000
#: grep_files 默认/最小/最大返回字符数。
DEFAULT_MAX_CHARS = 8000
MIN_MAX_CHARS = 500
MAX_MAX_CHARS = 50000
#: grep_files 每条命中最多附带的上下文行数（前后各这么多行）。
MAX_CONTEXT_LINES = 20
#: 递归搜索默认跳过的目录（避免扫 .venv/.git/node_modules 把结果撑爆）。
EXCLUDED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
#: 判定二进制文件的取样字节数（含 NUL 即跳过）。
_BINARY_SAMPLE_BYTES = 8192
#: 返回里最多保留多少条读取错误明细（其余只计数）。
_MAX_ERRORS = 20


def _display_path(path: Path) -> str:
    """返回相对工作区的 posix 路径；无法相对时退回绝对路径字符串。"""
    try:
        return path.relative_to(_config.workspace_base()).as_posix()
    except Exception:  # noqa: BLE001 - 全盘模式下路径可能在工作区外
        return str(path)


def _glob_parts(pattern: str) -> tuple[str, ...]:
    """把 glob 规范成 posix 分段；反斜杠按分隔符处理。"""
    return tuple(part for part in pattern.replace("\\", "/").split("/") if part)


def _match_parts(path_parts: tuple[str, ...], pattern_parts: tuple[str, ...]) -> bool:
    """按分段匹配 glob：``**`` 匹配零个或多个路径段，其余段用 fnmatch。"""
    if not pattern_parts:
        return not path_parts
    head = pattern_parts[0]
    if head == "**":
        return _match_parts(path_parts, pattern_parts[1:]) or (
            bool(path_parts) and _match_parts(path_parts[1:], pattern_parts)
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], head) and _match_parts(
        path_parts[1:], pattern_parts[1:]
    )


def _matches_glob(relative: str, glob: str) -> bool:
    """判断相对路径是否命中 glob。

    - 不含 ``/`` 的模式（如 ``*.py``）按文件名匹配任意层级；
    - 含 ``/`` 的模式按相对搜索根的完整路径分段匹配，``**`` 可跨层。
    """
    normalized = glob.replace("\\", "/").strip()
    if "/" not in normalized:
        return fnmatch.fnmatchcase(Path(relative).name, normalized)
    return _match_parts(tuple(Path(relative).parts), _glob_parts(normalized))


def _is_binary(path: Path) -> bool:
    """取样判断文件是否像二进制（含 NUL 字节）；读取失败按二进制跳过。"""
    try:
        with path.open("rb") as handle:
            sample = handle.read(_BINARY_SAMPLE_BYTES)
    except OSError:
        return True
    return b"\x00" in sample


def _finalize_context(item: dict[str, Any], context_lines: int) -> dict[str, Any]:
    """把内部上下文缓冲整理成可序列化的一条命中。"""
    before = item.pop("_before", [])
    after = item.pop("_after", [])
    item.pop("_after_left", None)
    if context_lines > 0:
        block = [*before, f"{item['line']}: {item['text']}", *after]
        item["context"] = "\n".join(block)
    return item


def _grep_result(
    matches: list[dict[str, Any]],
    *,
    truncated: bool,
    root: Path,
    glob: str,
    files_scanned: int,
    errors: list[str],
    error_count: int,
) -> dict:
    """组装 grep_files 的返回结构（总字符数按实际返回的命中计算）。"""
    total_chars = len(json.dumps(matches, ensure_ascii=False)) if matches else 0
    data: dict[str, Any] = {
        "matches": matches,
        "count": len(matches),
        "truncated": truncated,
        "total_chars": total_chars,
        "path": _display_path(root),
        "glob": glob,
        "files_scanned": files_scanned,
        "errors": errors,
        "error_count": error_count,
    }
    if truncated:
        data["notice"] = (
            f"结果已截断（已返回 {len(matches)} 条 / {total_chars} 字符）。"
            "缩小 pattern 或 path 范围再查，不要一次要全部。"
        )
    message = f"搜索完成：{len(matches)} 条命中，扫描 {files_scanned} 个文件"
    if truncated:
        message += "（结果已截断）"
    if error_count:
        message += f"；{error_count} 个文件读取失败"
    return ok(data, message)


def grep_files(params: dict) -> dict:
    """按正则在允许的目录树内搜索文本文件。

    参数：params = {"pattern": str, "path": str（默认 "."）,
          "glob": str（默认 "**/*"）, "max_results": int（默认 50）,
          "max_chars": int（默认 8000）, "context_lines": int（默认 0）}。
    返回：成功时 data = {"matches": [{file, line, text, context?}], "count",
          "truncated", "total_chars", "path", "glob", "files_scanned",
          "errors", "error_count", "notice?"}；
          正则非法、路径越界或搜索根不是目录时返回 ok: false。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    pattern = checked.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return fail("pattern 必须是非空字符串")
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return fail(f"正则表达式无效：{exc}")

    raw_path = checked.get("path", ".")
    if raw_path is None:
        raw_path = "."
    if not isinstance(raw_path, str) or not raw_path.strip():
        return fail("path 必须是非空字符串")
    raw_path = raw_path.strip()

    glob = checked.get("glob", "**/*")
    if glob is None:
        glob = "**/*"
    if not isinstance(glob, str) or not glob.strip():
        return fail("glob 必须是非空字符串")
    glob = glob.strip()

    max_results = checked.get("max_results", DEFAULT_MAX_RESULTS)
    if max_results is None:
        max_results = DEFAULT_MAX_RESULTS
    if isinstance(max_results, bool) or not isinstance(max_results, int):
        return fail("max_results 必须是整数")
    if max_results < 1 or max_results > MAX_MAX_RESULTS:
        return fail(f"max_results 必须在 1 到 {MAX_MAX_RESULTS} 之间")

    max_chars = checked.get("max_chars", DEFAULT_MAX_CHARS)
    if max_chars is None:
        max_chars = DEFAULT_MAX_CHARS
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        return fail("max_chars 必须是整数")
    if max_chars < MIN_MAX_CHARS or max_chars > MAX_MAX_CHARS:
        return fail(f"max_chars 必须在 {MIN_MAX_CHARS} 到 {MAX_MAX_CHARS} 之间")

    context_lines = checked.get("context_lines", 0)
    if context_lines is None:
        context_lines = 0
    if isinstance(context_lines, bool) or not isinstance(context_lines, int):
        return fail("context_lines 必须是整数")
    if context_lines < 0 or context_lines > MAX_CONTEXT_LINES:
        return fail(f"context_lines 必须在 0 到 {MAX_CONTEXT_LINES} 之间")

    root, resolution_error = _resolve_in_root(raw_path)
    if root is None or resolution_error:
        return fail(resolution_error or "搜索路径无效")
    if not root.exists():
        return fail(f"搜索路径不存在：{raw_path}")
    if not root.is_dir():
        return fail(f"搜索路径不是目录：{raw_path}")

    matches: list[dict[str, Any]] = []
    errors: list[str] = []
    error_count = 0
    files_scanned = 0
    truncated = False
    stop = False

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # 剪掉噪声目录与链接/联接点目录，避免越界读取与无谓扫描。
        dirnames[:] = [
            name
            for name in dirnames
            if name not in EXCLUDED_DIRS
            and not is_link_like(Path(dirpath) / name)
        ]
        for filename in filenames:
            file_path = Path(dirpath) / filename
            if is_link_like(file_path):
                continue
            try:
                relative_to_root = file_path.relative_to(root).as_posix()
            except ValueError:
                relative_to_root = str(file_path)
            if not _matches_glob(relative_to_root, glob):
                continue
            if _is_binary(file_path):
                continue
            display = _display_path(file_path)
            try:
                with file_path.open(
                    "r", encoding="utf-8", errors="replace", newline=""
                ) as handle:
                    files_scanned += 1
                    before: deque[tuple[int, str]] = deque(maxlen=context_lines)
                    pending: list[dict[str, Any]] = []
                    for line_number, raw_line in enumerate(handle, start=1):
                        text = raw_line.rstrip("\r\n")
                        # 先把本行作为前面命中项的 after 上下文。
                        if pending:
                            for item in list(pending):
                                if item["_after_left"] <= 0:
                                    pending.remove(item)
                                    continue
                                item["_after"].append(f"{line_number}: {text}")
                                item["_after_left"] -= 1
                        if regex.search(text):
                            if len(matches) >= max_results:
                                truncated = True
                                stop = True
                                break
                            item: dict[str, Any] = {
                                "file": display,
                                "line": line_number,
                                "text": text,
                                "_before": [
                                    f"{number}: {value}" for number, value in before
                                ],
                                "_after": [],
                                "_after_left": context_lines,
                            }
                            matches.append(item)
                            if context_lines > 0:
                                pending.append(item)
                        before.append((line_number, text))
            except OSError as exc:
                error_count += 1
                if len(errors) < _MAX_ERRORS:
                    errors.append(f"{display}: {exc}")
            if stop:
                break
        if stop:
            break

    finalized = [_finalize_context(item, context_lines) for item in matches]
    # 按整份返回体的 JSON 字符数做硬上限：先按命中内容裁剪，再逐条回收，
    # 保证 len(json.dumps(result)) <= max_chars。
    kept = list(finalized)
    result = _grep_result(
        kept,
        truncated=truncated,
        root=root,
        glob=glob,
        files_scanned=files_scanned,
        errors=errors,
        error_count=error_count,
    )
    while kept and len(json.dumps(result, ensure_ascii=False)) > max_chars:
        kept.pop()
        truncated = True
        result = _grep_result(
            kept,
            truncated=truncated,
            root=root,
            glob=glob,
            files_scanned=files_scanned,
            errors=errors,
            error_count=error_count,
        )
    return result


def read_many(params: dict) -> dict:
    """一次读取多个文本文件，每个截断到 ``max_chars_per_file``。

    参数：params = {"paths": list[str]（1..20 个）,
          "max_chars_per_file": int（默认 2000）,
          "max_total_chars": int（默认 20000）}。
    返回：成功（至少一个文件读到）时 data = {"files": [...], "requested",
          "ok_count", "failed_count", "partial", "unread", "notice?"}；
          单个失败项带 ``error`` 字段，不影响其余文件；全部失败时 ok: false。
          总量达到 ``max_total_chars`` 后停止读取后续文件并置 ``partial=True``。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    paths = checked.get("paths")
    if not isinstance(paths, list) or not paths:
        return fail("paths 必须是非空数组")
    if len(paths) > MAX_PATHS:
        return fail(f"paths 最多 {MAX_PATHS} 个，本次收到 {len(paths)} 个")

    max_chars = checked.get("max_chars_per_file", DEFAULT_MAX_CHARS_PER_FILE)
    if max_chars is None:
        max_chars = DEFAULT_MAX_CHARS_PER_FILE
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        return fail("max_chars_per_file 必须是整数")
    if max_chars < 1 or max_chars > MAX_CHARS_PER_FILE:
        return fail(
            f"max_chars_per_file 必须在 1 到 {MAX_CHARS_PER_FILE} 之间"
        )

    max_total = checked.get("max_total_chars", DEFAULT_MAX_TOTAL_CHARS)
    if max_total is None:
        max_total = DEFAULT_MAX_TOTAL_CHARS
    if isinstance(max_total, bool) or not isinstance(max_total, int):
        return fail("max_total_chars 必须是整数")
    if max_total < 1 or max_total > MAX_TOTAL_CHARS:
        return fail(f"max_total_chars 必须在 1 到 {MAX_TOTAL_CHARS} 之间")

    files: list[dict[str, Any]] = []
    unread: list[str] = []
    returned_total = 0
    partial = False

    for raw_path in paths:
        label = raw_path.strip() if isinstance(raw_path, str) else str(raw_path)
        if returned_total >= max_total:
            partial = True
            unread.append(label)
            continue
        if not isinstance(raw_path, str) or not raw_path.strip():
            files.append({"path": str(raw_path), "error": "路径必须是非空字符串"})
            continue
        raw_path = raw_path.strip()
        target, resolution_error = _resolve_in_root(raw_path)
        if target is None or resolution_error:
            files.append({"path": raw_path, "error": resolution_error or "路径无效"})
            continue
        if not target.exists():
            files.append({"path": raw_path, "error": f"文件不存在：{raw_path}"})
            continue
        if not target.is_file():
            files.append({"path": raw_path, "error": f"路径不是文件：{raw_path}"})
            continue
        try:
            # 与 read_text_file 同口径：非法编码替换而不是让整批失败。
            content = target.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - 单文件失败不影响其他
            files.append({"path": raw_path, "error": f"读取文件失败：{exc}"})
            continue

        remaining = max_total - returned_total
        allowed = min(max_chars, remaining)
        returned = content[:allowed]
        item_truncated = len(returned) < len(content)
        returned_total += len(returned)
        files.append(
            {
                "path": str(target),
                "relativePath": _display_path(target),
                "content": returned,
                "truncated": item_truncated,
                "chars": len(content),
                "returned_chars": len(returned),
            }
        )
        if item_truncated and allowed < max_chars:
            # 本次文件被整批上限截短：后面的文件都不再读取。
            partial = True

    ok_count = sum(1 for item in files if "error" not in item)
    failed_count = len(files) - ok_count
    any_truncated = any(item.get("truncated") for item in files if "error" not in item)
    data: dict[str, Any] = {
        "files": files,
        "requested": len(paths),
        "ok_count": ok_count,
        "failed_count": failed_count,
        "max_chars_per_file": max_chars,
        "max_total_chars": max_total,
        "partial": partial,
        "unread": unread,
    }
    if partial or any_truncated:
        data["notice"] = (
            f"结果已截断（已返回 {ok_count} 个文件 / {returned_total} 字符）。"
            "减少文件数或调低 max_chars_per_file 再读，不要一次要全部。"
        )
    message = (
        f"已读取 {ok_count}/{len(paths)} 个文件"
        f"（每个最多 {max_chars} 字符，总计最多 {max_total} 字符）"
    )
    if failed_count:
        message += f"；{failed_count} 个失败"
    if unread:
        message += f"；{len(unread)} 个文件因总量上限未读取"
    elif any_truncated:
        message += "；有文件内容被截断"
    return ok(data, message) if ok_count > 0 else fail(message, data)


__all__ = ["grep_files", "read_many"]