"""本机排障诊断类工具定义。"""
from __future__ import annotations

from ..triage_tools import (
    triage_disk,
    triage_port,
    triage_process,
    triage_proxy,
    triage_windows,
)
from .base import ToolSpec, _object_schema


def build_specs() -> dict[str, ToolSpec]:
    return {
    "triage_windows": ToolSpec(
    name="triage_windows",
    capabilities=frozenset({"read_local"}),
    description=(
        "诊断黑框闪烁（只读）：列出最近创建的控制台进程（cmd / powershell / "
        "conhost 等）及其 PID 与创建时间，按时间倒序，用于判断是谁在弹窗口。"
    ),
    parameters=_object_schema(
        {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "可选：最多返回几个进程，默认 10",
            },
        },
        [],
    ),
    handler=triage_windows,
    mutating=False,
    confirm_required=False,
    ),
    "triage_port": ToolSpec(
    name="triage_port",
    capabilities=frozenset({"read_local"}),
    description=(
        "诊断端口占用（只读）：查询指定端口的监听地址、PID 与进程名。"
        "当用户说端口被占、地址已被使用、服务起不来时使用。"
    ),
    parameters=_object_schema(
        {
            "port": {
                "type": "integer",
                "minimum": 1,
                "maximum": 65535,
                "description": "要查询的端口号（1-65535）",
            },
        },
        ["port"],
    ),
    handler=triage_port,
    mutating=False,
    confirm_required=False,
    ),
    "triage_process": ToolSpec(
    name="triage_process",
    capabilities=frozenset({"read_local"}),
    description=(
        "诊断进程状态（只读）：按名称列出进程的 PID、累计 CPU 秒数、工作集内存"
        "与创建时间，用于判断程序卡死、僵死或占用异常。不传 name 时按内存倒序。"
    ),
    parameters=_object_schema(
        {
            "name": {
                "type": "string",
                "minLength": 1,
                "description": "可选：进程名或名称片段，不区分大小写",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "可选：最多返回几条，默认 20",
            },
        },
        [],
    ),
    handler=triage_process,
    mutating=False,
    confirm_required=False,
    ),
    "triage_proxy": ToolSpec(
    name="triage_proxy",
    capabilities=frozenset({"read_local", "read_external"}),
    description=(
        "诊断代理连通性（只读）：试连本机 7890/7892/7897，读取系统代理设置，"
        "并测试直连作为对照，给出可读建议。当用户说网络不通、代理没生效时使用。"
    ),
    parameters=_object_schema({}, []),
    handler=triage_proxy,
    mutating=False,
    confirm_required=False,
    ),
    "triage_disk": ToolSpec(
    name="triage_disk",
    capabilities=frozenset({"read_local"}),
    description=(
        "诊断磁盘空间（只读）：返回各盘总容量、剩余空间与百分比，"
        "剩余低于 10% 会标记 low_space；并列出 DATA_DIR 下最大的 5 个文件。"
    ),
    parameters=_object_schema({}, []),
    handler=triage_disk,
    mutating=False,
    confirm_required=False,
    ),
    }
