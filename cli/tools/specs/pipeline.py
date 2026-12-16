"""TikTok 素材流水线工具定义。"""
from __future__ import annotations

from ..tiktok_pipeline_tools import (
    pipeline_add,
    pipeline_dedup,
    pipeline_group,
    pipeline_ledger,
    pipeline_status,
)
from .base import ToolSpec, _object_schema


def build_specs() -> dict[str, ToolSpec]:
    return {
    "pipeline_add": ToolSpec(
    name="pipeline_add",
    capabilities=frozenset({"persist"}),
    description=(
        "把一批 TikTok 等平台的视频链接登记进素材队列：解析 video_id，"
        "已存在的按 video_id 跳过，返回新增数 added、重复数 skipped 与新增条目。"
        "只登记 URL，不下载视频、不抓取标题；标题等字段保持为空，绝不编造。"
        "属于低风险写（只改 DATA_DIR/tiktok_pipeline.json）：readonly 拒绝；"
        "ask（默认）与 auto 直接执行，不打断对话。"
        "当用户说「加几个视频」「把这些链接记下来」时使用。"
    ),
    parameters=_object_schema(
        {
            "urls": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "minLength": 1},
                "description": "要登记的视频链接数组，例如 tiktok.com/@user/video/123456",
            }
        },
        ["urls"],
    ),
    handler=pipeline_add,
    mutating=True,
    confirm_required=False,
    ),
    "pipeline_dedup": ToolSpec(
    name="pipeline_dedup",
    capabilities=frozenset({"read_local"}),
    description=(
        "按 video_id 检查素材队列里的重复条目（只读）：返回重复组，"
        "每组包含 video_id、条目数、id 列表与 URL 列表。"
        "只读，不改动队列。当用户说「去重」「有没有重复的」时使用。"
    ),
    parameters=_object_schema({}, []),
    handler=pipeline_dedup,
    mutating=False,
    confirm_required=False,
    ),
    "pipeline_status": ToolSpec(
    name="pipeline_status",
    capabilities=frozenset({"read_local"}),
    description=(
        "统计素材队列状态（只读）：返回 pending（待下载）、downloading（下载中）、"
        "done（已完成）、skipped（已跳过）与总数 total。"
        "当用户问「下载了吗」「还差多少」「队列里还有多少」时使用。"
    ),
    parameters=_object_schema({}, []),
    handler=pipeline_status,
    mutating=False,
    confirm_required=False,
    ),
    "pipeline_group": ToolSpec(
    name="pipeline_group",
    capabilities=frozenset({"persist"}),
    description=(
        "按平台给素材队列分组，每个平台每 30 条一批，把 group 字段写回队列，"
        "并返回建议的批次名与目录名 directory。只改 DATA_DIR/tiktok_pipeline.json，"
        "不移动或下载任何文件。属于低风险写：readonly 拒绝；ask（默认）与 auto "
        "直接执行，不打断对话。当用户说「归组」「按批次整理」时使用。"
    ),
    parameters=_object_schema({}, []),
    handler=pipeline_group,
    mutating=True,
    confirm_required=False,
    ),
    "pipeline_ledger": ToolSpec(
    name="pipeline_ledger",
    capabilities=frozenset({"read_local"}),
    description=(
        "查看素材流水线台账（只读）：按添加时间倒序列出最近条目，"
        "可用 status 过滤 pending / downloading / done / skipped，用 limit 控制条数。"
        "当用户说「台账」「查一下历史」「下完的都有哪些」时使用。"
    ),
    parameters=_object_schema(
        {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "可选：返回条数，默认 20，最大 200",
            },
            "status": {
                "type": "string",
                "enum": ["pending", "downloading", "done", "skipped"],
                "description": "可选：只返回该状态的条目",
            },
        },
        [],
    ),
    handler=pipeline_ledger,
    mutating=False,
    confirm_required=False,
    ),
    }
