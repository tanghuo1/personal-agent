"""TikTok 素材流水线工具（技能包 3/3）：只编排与记账，不真正下载。

数据文件为 ``DATA_DIR/tiktok_pipeline.json``::

    {"items": [{"id": "t_001", "url": "...", "video_id": "...",
                "platform": "tiktok", "title": "",
                "status": "pending|downloading|done|skipped",
                "group": "", "added_at": "...", "note": ""}]}

职责边界：

- 收集链接（pipeline_add）、按 video_id 查重（pipeline_dedup）、
  查看队列状态（pipeline_status）、按平台分组（pipeline_group）、
  查历史台账（pipeline_ledger）；
- 真正的下载交给 yt-dlp / tiktok-helper 等外部工具，本模块不联网、
  不写媒体文件，也不编造标题等视频信息。

所有写入都走 :mod:`agent.memory.paths` 的 ``read_json`` /
``write_json_atomic``，失败只记日志，不向调用方抛出未捕获异常。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent.memory.paths import data_dir, now_iso, read_json, write_json_atomic

from . import fail, ok, validate_params

logger = logging.getLogger(__name__)

PIPELINE_FILENAME = "tiktok_pipeline.json"
STATUSES = ("pending", "downloading", "done", "skipped")
DEFAULT_STATUS = "pending"
DEFAULT_PLATFORM = "tiktok"
GROUP_SIZE = 30
DEFAULT_LEDGER_LIMIT = 20
MAX_LEDGER_LIMIT = 200

_ID_PATTERN = re.compile(r"^t_(\d+)$")
_VIDEO_PATH_PATTERN = re.compile(r"/video/(\d+)", re.IGNORECASE)
_VIDEO_QUERY_PATTERN = re.compile(
    r"[?&](?:aweme_id|item_id|video_id|vid)=(\d+)", re.IGNORECASE
)
_DIGIT_RUN_PATTERN = re.compile(r"\d+")
# 少于 5 位的数字串多半是用户名、页码或无关参数，不当作 video_id。
_MIN_VIDEO_ID_DIGITS = 5


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------
def _pipeline_path() -> Path:
    """流水线数据文件路径：``DATA_DIR/tiktok_pipeline.json``。"""
    return data_dir() / PIPELINE_FILENAME


def _load_items() -> list[dict[str, Any]]:
    """读取队列条目；文件缺失或结构异常时返回空列表。"""
    raw = read_json(_pipeline_path(), {"items": []})
    if isinstance(raw, dict):
        items = raw.get("items")
    elif isinstance(raw, list):
        # 兼容旧格式（顶层直接是数组）。
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _save_items(items: list[dict[str, Any]]) -> None:
    """整体原子写回 ``{"items": [...]}``。"""
    write_json_atomic(_pipeline_path(), {"items": items})


def _next_id(items: list[dict[str, Any]]) -> str:
    """生成下一个 ``t_NNN`` id：取已有数字 id 的最大值 + 1。"""
    largest = 0
    for item in items:
        match = _ID_PATTERN.match(str(item.get("id") or ""))
        if match:
            largest = max(largest, int(match.group(1)))
    return f"t_{largest + 1:03d}"


def _id_number(item: dict[str, Any]) -> int:
    """取条目 id 里的数字部分，用于台账排序；解析失败返回 0。"""
    match = _ID_PATTERN.match(str(item.get("id") or ""))
    return int(match.group(1)) if match else 0


# ---------------------------------------------------------------------------
# 解析与去重
# ---------------------------------------------------------------------------
def extract_video_id(url: str) -> str:
    """从视频链接里解析 video_id（纯数字串）；解析不到返回空字符串。

    解析顺序：``/video/<数字>`` 路径 → ``aweme_id`` / ``item_id`` 等查询参数
    → 链接中最长的数字串（至少 5 位）。不访问网络、不跟随短链。

    参数：url 为视频链接。
    返回：video_id 字符串；无法解析时为空字符串。
    """
    if not isinstance(url, str) or not url.strip():
        return ""
    text = url.strip()
    match = _VIDEO_PATH_PATTERN.search(text) or _VIDEO_QUERY_PATTERN.search(text)
    if match:
        return match.group(1)
    runs = _DIGIT_RUN_PATTERN.findall(text)
    if not runs:
        return ""
    longest = max(runs, key=len)
    return longest if len(longest) >= _MIN_VIDEO_ID_DIGITS else ""


def _detect_platform(url: str) -> str:
    """按域名推断平台；未知域名记为 ``other``。"""
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return DEFAULT_PLATFORM
    if "tiktok" in host:
        return "tiktok"
    if "douyin" in host:
        return "douyin"
    if "kuaishou" in host or "kwai" in host:
        return "kuaishou"
    if "youtube" in host or host.endswith("youtu.be"):
        return "youtube"
    if "instagram" in host:
        return "instagram"
    return "other" if host else DEFAULT_PLATFORM


def _item_key(item: dict[str, Any]) -> tuple[str, str]:
    """去重键：优先 video_id，解析不到时退回原始 URL。"""
    video_id = str(item.get("video_id") or "").strip()
    if video_id:
        return ("video_id", video_id)
    return ("url", str(item.get("url") or "").strip())


def _coerce_int(value: Any, default: int) -> int:
    """把参数里的整数（或纯数字字符串）转成 int；其它类型回退默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("+").isdigit():
        return int(value.strip())
    return default


def _ledger_item(item: dict[str, Any]) -> dict[str, Any]:
    """台账返回字段（统一成可 JSON 序列化的基础类型）。"""
    return {
        "id": str(item.get("id") or ""),
        "url": str(item.get("url") or ""),
        "video_id": str(item.get("video_id") or ""),
        "platform": str(item.get("platform") or DEFAULT_PLATFORM),
        "title": str(item.get("title") or ""),
        "status": str(item.get("status") or DEFAULT_STATUS),
        "group": str(item.get("group") or ""),
        "added_at": str(item.get("added_at") or ""),
        "note": str(item.get("note") or ""),
    }


# ---------------------------------------------------------------------------
# 工具 1：pipeline_add（mutating，低风险写）
# ---------------------------------------------------------------------------
def pipeline_add(params: dict) -> dict:
    """把一批视频链接登记进队列；已存在的按 video_id 跳过。

    参数：params = {"urls": [str, ...]}。
    返回：data = {"added": 新增数, "skipped": 重复数,
          "items": [新增条目...], "skipped_items": [重复链接...],
          "invalid": [无法识别的链接...]}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    urls = checked.get("urls")
    if not isinstance(urls, list) or not urls:
        return fail("urls 必须是非空字符串数组")

    items = _load_items()
    existing_keys = {_item_key(item) for item in items}
    added_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    invalid: list[str] = []

    for raw in urls:
        if not isinstance(raw, str) or not raw.strip():
            invalid.append(str(raw))
            continue
        url = raw.strip()
        if not url.lower().startswith(("http://", "https://")):
            invalid.append(url)
            continue
        video_id = extract_video_id(url)
        key = ("video_id", video_id) if video_id else ("url", url)
        if key in existing_keys:
            skipped_items.append({"url": url, "video_id": video_id})
            continue
        item = {
            "id": _next_id(items),
            "url": url,
            "video_id": video_id,
            "platform": _detect_platform(url),
            "title": "",
            "status": DEFAULT_STATUS,
            "group": "",
            "added_at": now_iso(),
            "note": "",
        }
        items.append(item)
        added_items.append(item)
        existing_keys.add(key)

    if not added_items and not skipped_items:
        detail = "；".join(invalid[:5])
        return fail(f"没有可添加的有效链接：{detail}" if detail else "没有可添加的有效链接")

    if added_items:
        _save_items(items)

    data = {
        "added": len(added_items),
        "skipped": len(skipped_items),
        "items": added_items,
        "skipped_items": skipped_items,
        "invalid": invalid,
    }
    message = f"新增 {len(added_items)} 条，跳过重复 {len(skipped_items)} 条"
    if invalid:
        message += f"，忽略无效链接 {len(invalid)} 条"
    return ok(data, message)


# ---------------------------------------------------------------------------
# 工具 2：pipeline_dedup（只读）
# ---------------------------------------------------------------------------
def pipeline_dedup(params: dict) -> dict:
    """按 video_id 查找队列里的重复条目（只读）。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"count": 重复组数, "duplicates": [
          {"video_id", "count", "ids", "urls"}, ...]}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    items = _load_items()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(_item_key(item), []).append(item)

    duplicates: list[dict[str, Any]] = []
    for (kind, value), group in groups.items():
        if len(group) < 2:
            continue
        duplicates.append(
            {
                "video_id": str(group[0].get("video_id") or "") if kind == "video_id" else "",
                "count": len(group),
                "ids": [str(item.get("id") or "") for item in group],
                "urls": [str(item.get("url") or "") for item in group],
            }
        )

    message = f"发现 {len(duplicates)} 组重复" if duplicates else "没有发现重复"
    return ok({"count": len(duplicates), "duplicates": duplicates}, message)


# ---------------------------------------------------------------------------
# 工具 3：pipeline_status（只读）
# ---------------------------------------------------------------------------
def pipeline_status(params: dict) -> dict:
    """按状态统计队列（只读）。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"pending", "downloading", "done", "skipped", "total"}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    items = _load_items()
    counts = {status: 0 for status in STATUSES}
    for item in items:
        status = str(item.get("status") or DEFAULT_STATUS)
        if status in counts:
            counts[status] += 1
    counts["total"] = len(items)
    message = (
        f"共 {counts['total']} 条：待下载 {counts['pending']}，"
        f"下载中 {counts['downloading']}，已完成 {counts['done']}，"
        f"已跳过 {counts['skipped']}"
    )
    return ok(counts, message)


# ---------------------------------------------------------------------------
# 工具 4：pipeline_group（mutating，低风险写）
# ---------------------------------------------------------------------------
def pipeline_group(params: dict) -> dict:
    """按平台分组，每个平台每 30 条一组，并把 group 字段写回队列。

    参数：params 必须为 dict（内容忽略）。
    返回：data = {"total": 条目数, "groups": [
          {"platform", "group", "directory", "count", "ids"}, ...]}；
          group / directory 为建议的批次名与目录名。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    items = _load_items()
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        platform = str(item.get("platform") or DEFAULT_PLATFORM)
        buckets.setdefault(platform, []).append(item)

    groups: list[dict[str, Any]] = []
    for platform, bucket in buckets.items():
        for start in range(0, len(bucket), GROUP_SIZE):
            chunk = bucket[start : start + GROUP_SIZE]
            group_name = f"{platform}_{start // GROUP_SIZE + 1:02d}"
            for item in chunk:
                item["group"] = group_name
            groups.append(
                {
                    "platform": platform,
                    "group": group_name,
                    "directory": group_name,
                    "count": len(chunk),
                    "ids": [str(item.get("id") or "") for item in chunk],
                }
            )

    if items:
        _save_items(items)

    message = f"已分为 {len(groups)} 组，共 {len(items)} 条" if items else "队列为空，无需分组"
    return ok({"total": len(items), "groups": groups}, message)


# ---------------------------------------------------------------------------
# 工具 5：pipeline_ledger（只读）
# ---------------------------------------------------------------------------
def pipeline_ledger(params: dict) -> dict:
    """列出最近的台账条目，可按状态过滤（只读）。

    参数：params = {
        "limit": int（可选，默认 20，最大 200）,
        "status": "pending" | "downloading" | "done" | "skipped"（可选）,
    }。
    返回：data = {"count": 返回条数, "total": 过滤后总数,
          "items": [{id, url, video_id, platform, title, status,
                     group, added_at, note}, ...]}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    limit = _coerce_int(checked.get("limit"), DEFAULT_LEDGER_LIMIT)
    if limit <= 0:
        return fail("limit 必须是正整数")
    limit = min(limit, MAX_LEDGER_LIMIT)

    status_filter = checked.get("status")
    if status_filter is not None:
        if not isinstance(status_filter, str) or status_filter.strip() not in STATUSES:
            return fail(f"status 必须是 {' / '.join(STATUSES)} 之一")
        status_filter = status_filter.strip()

    items = _load_items()
    if status_filter is not None:
        items = [
            item
            for item in items
            if str(item.get("status") or DEFAULT_STATUS) == status_filter
        ]

    # 最近添加的在前：先比 added_at，再用 id 数字兜底（同秒批量添加时稳定）。
    ordered = sorted(
        items,
        key=lambda item: (str(item.get("added_at") or ""), _id_number(item)),
        reverse=True,
    )
    selected = [_ledger_item(item) for item in ordered[:limit]]
    message = f"返回最近 {len(selected)} 条台账（过滤后共 {len(items)} 条）"
    return ok({"count": len(selected), "total": len(items), "items": selected}, message)


__all__ = [
    "DEFAULT_PLATFORM",
    "DEFAULT_STATUS",
    "GROUP_SIZE",
    "PIPELINE_FILENAME",
    "STATUSES",
    "extract_video_id",
    "pipeline_add",
    "pipeline_dedup",
    "pipeline_group",
    "pipeline_ledger",
    "pipeline_status",
]
