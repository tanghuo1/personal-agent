"""本地监控工具（阶段 D′ D5）：盯文件 / 目录 / URL / 进程的变化。

数据文件为 ``DATA_DIR/watches.json``::

    {"watches": [{"id": "w_001", "kind": "file|dir|url|process",
                  "target": "...", "last_state": "...", "last_changed": "...",
                  "created_at": "...", "enabled": true, "note": "..."}]}

状态统一存成字符串，直接比较即可：

- ``file``    ：mtime + size 的 sha256；
- ``dir``     ：直接子文件 ``(name, mtime, size)`` 列表的 sha256；
- ``url``     ：响应体的 sha256，请求失败为 ``error``（超时 10 秒）；
- ``process`` ：``running`` / ``not_running`` / ``error``
                （Windows 用 tasklist，其它平台用 pgrep）。

``watch_check`` 按规格登记为只读：它只探测状态并回写``watches.json``
里的 last_state / last_changed，不改动用户工作区。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import urllib.request
from pathlib import Path
from stat import S_ISREG
from typing import Any

from agent.memory.paths import data_dir, now_iso, read_json, write_json_atomic

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

WATCHES_FILENAME = "watches.json"
KINDS = ("file", "dir", "url", "process")
URL_TIMEOUT = 10
PROCESS_TIMEOUT = 10

_ID_PATTERN = re.compile(r"^w_(\d+)$")


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------
def _watches_path() -> Path:
    """监控数据文件路径：``DATA_DIR/watches.json``。"""
    return data_dir() / WATCHES_FILENAME


def _load_watches() -> list[dict[str, Any]]:
    """读取 watch 列表；文件缺失 / 结构异常时返回空列表。"""
    raw = read_json(_watches_path(), {"watches": []})
    if isinstance(raw, dict):
        items = raw.get("watches")
    elif isinstance(raw, list):
        # 兼容顶层直接是数组的旧格式。
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _save_watches(watches: list[dict[str, Any]]) -> None:
    """整体原子写回 ``{"watches": [...]}``。"""
    write_json_atomic(_watches_path(), {"watches": watches})


def _next_id(watches: list[dict[str, Any]]) -> str:
    """生成下一个 ``w_NNN`` id：取已有数字 id 的最大值 + 1。"""
    largest = 0
    for watch in watches:
        match = _ID_PATTERN.match(str(watch.get("id") or ""))
        if match:
            largest = max(largest, int(match.group(1)))
    return f"w_{largest + 1:03d}"


def _find_watch(watches: list[dict[str, Any]], watch_id: str) -> int:
    """返回指定 id 在列表中的下标；不存在返回 -1。"""
    for index, watch in enumerate(watches):
        if str(watch.get("id") or "") == watch_id:
            return index
    return -1


# ---------------------------------------------------------------------------
# 状态计算
# ---------------------------------------------------------------------------
def _hash_text(text: str) -> str:
    """对文本做 sha256，返回十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _file_state(target: str) -> str:
    """file 状态：mtime + size 的 hash；缺失为 missing，异常为 error。"""
    path = Path(target)
    try:
        if not path.is_file():
            return "missing"
        stat_result = path.stat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        logger.warning("读取文件状态失败：%s（%s）", target, exc)
        return "error"
    return _hash_text(f"{stat_result.st_mtime_ns}:{stat_result.st_size}")


def _dir_state(target: str) -> str:
    """dir 状态：直接子文件 (name, mtime, size) 列表的 hash。"""
    directory = Path(target)
    try:
        if not directory.is_dir():
            return "missing"
        entries: list[list[Any]] = []
        for child in directory.iterdir():
            try:
                stat_result = child.stat()
            except OSError:
                continue
            if not S_ISREG(stat_result.st_mode):
                continue
            entries.append([child.name, stat_result.st_mtime_ns, stat_result.st_size])
    except OSError as exc:
        logger.warning("读取目录状态失败：%s（%s）", target, exc)
        return "error"
    entries.sort(key=lambda item: str(item[0]))
    return _hash_text(json.dumps(entries, ensure_ascii=False, separators=(",", ":")))


def _url_state(target: str) -> str:
    """url 状态：响应体 sha256；任何请求失败都记为 error，不抛异常。"""
    try:
        response = urllib.request.urlopen(target, timeout=URL_TIMEOUT)
        try:
            body = response.read()
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    except Exception as exc:  # noqa: BLE001 - 网络失败一律转为 error 状态
        logger.warning("URL 探测失败：%s（%s）", target, exc)
        return "error"
    if isinstance(body, str):
        body = body.encode("utf-8", errors="replace")
    if not isinstance(body, (bytes, bytearray)):
        return "error"
    return hashlib.sha256(bytes(body)).hexdigest()


def _process_running(name: str) -> str:
    """进程状态：running / not_running / error。

    Windows 调用 ``tasklist /FO CSV /NH`` 解析映像名；其它平台用 ``pgrep -f``。
    """
    target = name.strip()
    if not target:
        return "not_running"
    try:
        if os.name == "nt":
            completed = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=PROCESS_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode != 0:
                return "error"
            images: set[str] = set()
            for row in csv.reader(io.StringIO(completed.stdout or "")):
                if row and row[0].strip():
                    images.add(row[0].strip().casefold())
            needle = target.casefold()
            if needle in images or f"{needle}.exe" in images:
                return "running"
            return "not_running"
        completed = subprocess.run(
            ["pgrep", "-f", target],
            capture_output=True,
            text=True,
            timeout=PROCESS_TIMEOUT,
        )
        return "running" if completed.returncode == 0 else "not_running"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("进程探测失败：%s（%s）", target, exc)
        return "error"


def _compute_state(kind: str, target: str) -> str:
    """按 kind 计算当前状态字符串。"""
    if kind == "file":
        return _file_state(target)
    if kind == "dir":
        return _dir_state(target)
    if kind == "url":
        return _url_state(target)
    if kind == "process":
        return _process_running(target)
    return "error"


# ---------------------------------------------------------------------------
# 工具 1：watch_add（mutating，低风险写）
# ---------------------------------------------------------------------------
def watch_add(params: dict) -> dict:
    """新增一个监控项，并立即计算一次 last_state。

    参数：params = {
        "kind": "file" | "dir" | "url" | "process"（必填）,
        "target": str（必填；file/dir 必须存在，url 必须 http(s):// 开头）,
        "note": str（可选，提醒自己为什么盯）,
    }
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    kind_value = checked.get("kind")
    if not isinstance(kind_value, str) or kind_value.strip().lower() not in KINDS:
        return fail(f"kind 必须是 {' / '.join(KINDS)} 之一")
    kind = kind_value.strip().lower()

    target_value = checked.get("target")
    if not isinstance(target_value, str) or not target_value.strip():
        return fail("target 必须是非空字符串")
    target = target_value.strip()

    note_value = checked.get("note", "")
    if note_value is None:
        note_value = ""
    if not isinstance(note_value, str):
        return fail("note 必须是字符串")
    note = note_value.strip()

    if kind in ("file", "dir"):
        try:
            path = Path(target).expanduser().resolve()
        except OSError:
            path = Path(os.path.abspath(os.path.expanduser(target)))
        if kind == "file" and not path.is_file():
            return fail(f"文件不存在或不是文件：{path}")
        if kind == "dir" and not path.is_dir():
            return fail(f"目录不存在或不是目录：{path}")
        target = str(path)
    elif kind == "url":
        if not target.lower().startswith(("http://", "https://")):
            return fail("url 必须以 http:// 或 https:// 开头")
    # process：只要求非空，已在上面校验。

    watches = _load_watches()
    if any(
        str(watch.get("kind") or "") == kind
        and str(watch.get("target") or "") == target
        for watch in watches
    ):
        return fail(f"已存在相同的监控项：{kind} {target}")

    watch: dict[str, Any] = {
        "id": _next_id(watches),
        "kind": kind,
        "target": target,
        "last_state": _compute_state(kind, target),
        "last_changed": "",
        "created_at": now_iso(),
        "enabled": True,
        "note": note,
    }
    watches.append(watch)
    _save_watches(watches)

    message = f"已添加监控：{kind} {target}"
    if watch["last_state"] == "error":
        message += "（首次探测失败，状态记为 error）"
    return ok(watch, message)


# ---------------------------------------------------------------------------
# 工具 2：watch_check（只读探测，回写变化状态）
# ---------------------------------------------------------------------------
def watch_check(params: dict) -> dict:
    """重新计算启用的 watch 状态，返回发生变化的条目。

    参数：params = {"id": str（可选，不传查全部）}。
    返回：data = {"changed": [{id, kind, target, note}, ...], "unchanged": N}；
          状态有变化时同时更新 last_state 与 last_changed。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    watch_id: str | None = None
    id_value = checked.get("id")
    if id_value is not None:
        if not isinstance(id_value, str) or not id_value.strip():
            return fail("id 必须是非空字符串")
        watch_id = id_value.strip()

    watches = _load_watches()
    if watch_id is not None and _find_watch(watches, watch_id) < 0:
        return fail(f"未找到 id 为 {watch_id} 的监控项")

    changed: list[dict[str, Any]] = []
    unchanged = 0
    dirty = False
    for watch in watches:
        if watch_id is not None and str(watch.get("id") or "") != watch_id:
            continue
        if not bool(watch.get("enabled", True)):
            continue
        kind = str(watch.get("kind") or "")
        target = str(watch.get("target") or "")
        current_state = _compute_state(kind, target)
        if current_state == str(watch.get("last_state") or ""):
            unchanged += 1
            continue
        watch["last_state"] = current_state
        watch["last_changed"] = now_iso()
        dirty = True
        changed.append(
            {
                "id": str(watch.get("id") or ""),
                "kind": kind,
                "target": target,
                "note": str(watch.get("note") or ""),
            }
        )

    if dirty:
        _save_watches(watches)

    return ok(
        {"changed": changed, "unchanged": unchanged},
        f"检查完成：{len(changed)} 个发生变化，{unchanged} 个未变化",
    )


# ---------------------------------------------------------------------------
# 工具 3：watch_list（只读）
# ---------------------------------------------------------------------------
def watch_list(params: dict) -> dict:
    """列出所有监控项（含 last_changed）。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"count", "watches": [{id, kind, target, note, enabled,
          last_state, last_changed, created_at}, ...]}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    watches = _load_watches()
    items = [
        {
            "id": str(watch.get("id") or ""),
            "kind": str(watch.get("kind") or ""),
            "target": str(watch.get("target") or ""),
            "note": str(watch.get("note") or ""),
            "enabled": bool(watch.get("enabled", True)),
            "last_state": str(watch.get("last_state") or ""),
            "last_changed": str(watch.get("last_changed") or ""),
            "created_at": str(watch.get("created_at") or ""),
        }
        for watch in watches
    ]
    return ok({"count": len(items), "watches": items}, f"共 {len(items)} 个监控项")


# ---------------------------------------------------------------------------
# 工具 4：watch_remove（mutating，需确认）
# ---------------------------------------------------------------------------
def watch_remove(params: dict) -> dict:
    """按 id 删除一个监控项。

    参数：params = {"id": str}。
    返回：成功时 data = {"id", "removed"}；id 不存在返回可读错误。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    id_value = checked.get("id")
    if not isinstance(id_value, str) or not id_value.strip():
        return fail("id 必须是非空字符串")
    watch_id = id_value.strip()

    watches = _load_watches()
    index = _find_watch(watches, watch_id)
    if index < 0:
        return fail(f"未找到 id 为 {watch_id} 的监控项")
    removed = watches.pop(index)
    _save_watches(watches)
    return ok(
        {"id": watch_id, "removed": removed},
        f"已删除监控：{removed.get('kind')} {removed.get('target')}",
    )


__all__ = [
    "KINDS",
    "URL_TIMEOUT",
    "WATCHES_FILENAME",
    "watch_add",
    "watch_check",
    "watch_list",
    "watch_remove",
]
