"""阶段 2 工具注册表：统一管理工具名、用途、参数 JSON Schema 与执行函数。

内核只通过 get_tool_schemas() / get_handler() 使用本模块，
因此新增工具只需在此登记，无需修改 agent/graph.py 节点代码。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Callable

from .example_tool import echo_params
from .file_reader import read_text_file
from .notes import save_note
from .summarize import summarize_items
from .todo_tools import add_todo, complete_todo, list_todos


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的注册信息。

    字段：name 为工具名，description 为供模型选择工具的用途说明，
    parameters 为参数 JSON Schema，handler 为 func(params: dict) -> dict 执行函数。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict], dict]


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """构造标准的 object 类型 JSON Schema，默认禁止额外字段。

    参数：properties 为属性 schema 字典，required 为必填属性名列表。
    返回：type 为 object 的 JSON Schema 字典。
    """
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


# 全部工具在此集中登记；新增工具只需追加一个 ToolSpec
TOOL_REGISTRY: dict[str, ToolSpec] = {
    "summarize_items": ToolSpec(
        name="summarize_items",
        description=(
            "汇总多条文本要点，输出主题、关键结论、待跟进项与条目数量。"
            "当用户要求总结、归纳、汇总一组信息时使用。"
        ),
        parameters=_object_schema(
            {
                "items": {
                    "type": "array",
                    "description": "需要汇总的文本条目列表，至少一条非空字符串",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                }
            },
            ["items"],
        ),
        handler=summarize_items,
    ),
    "save_note": ToolSpec(
        name="save_note",
        description=(
            "把一段笔记保存为待办条目并持久化到本地记忆。"
            "当用户说记一下、保存笔记、记个备忘时使用。"
        ),
        parameters=_object_schema(
            {"text": {"type": "string", "minLength": 1, "description": "要保存的笔记正文，不能为空"}},
            ["text"],
        ),
        handler=save_note,
    ),
    "add_todo": ToolSpec(
        name="add_todo",
        description="新增一条待办事项并持久化。当用户要求添加待办、记住要做的事时使用。",
        parameters=_object_schema(
            {"text": {"type": "string", "minLength": 1, "description": "待办内容，不能为空"}},
            ["text"],
        ),
        handler=add_todo,
    ),
    "list_todos": ToolSpec(
        name="list_todos",
        description="列出待办事项，可按状态过滤。当用户询问有哪些待办、任务进度时使用。",
        parameters=_object_schema(
            {
                "status": {
                    "type": "string",
                    "enum": ["pending", "done"],
                    "description": "可选：pending 或 done；省略则列出全部待办",
                }
            },
            [],
        ),
        handler=list_todos,
    ),
    "complete_todo": ToolSpec(
        name="complete_todo",
        description="将指定 id 的待办标记为已完成。当用户要求完成或勾销某条待办时使用。",
        parameters=_object_schema(
            {"id": {"type": "string", "minLength": 1, "description": "待办 id，例如 todo_001"}},
            ["id"],
        ),
        handler=complete_todo,
    ),
    "read_text_file": ToolSpec(
        name="read_text_file",
        description=(
            "读取项目工作目录内的 UTF-8 文本文件，拒绝 ../ 越界，超长内容自动截断。"
            "当用户要求查看本地文件内容时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "项目根目录内的文件路径（相对路径或根内绝对路径），不允许 ../ 越界",
                }
            },
            ["path"],
        ),
        handler=read_text_file,
    ),
    "echo_params": ToolSpec(
        name="echo_params",
        description=(
            "示例工具：原样回显传入参数，用于验证工具注册表插拔是否生效，无业务副作用。"
            "仅在需要演示或测试工具注册时使用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "可选：要回显的文本"}
            },
            "additionalProperties": True,
        },
        handler=echo_params,
    ),
}


def get_tool_schemas() -> list[dict[str, Any]]:
    """输出 OpenAI chat.completions 所需的 tools 参数。

    参数：无。
    返回：列表，每项为 {"type": "function", "function": {"name",
          "description", "parameters"}}；每次深拷贝，避免调用方污染注册表。
    """
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": copy.deepcopy(spec.parameters),
            },
        }
        for spec in TOOL_REGISTRY.values()
    ]


def get_handler(name: str) -> Callable[[dict], dict] | None:
    """按工具名取执行函数。

    参数：name 为注册表中的工具名。
    返回：对应的 func(params: dict) -> dict 执行函数；未知工具名返回 None。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    return spec.handler if spec is not None else None


__all__ = ["ToolSpec", "TOOL_REGISTRY", "get_tool_schemas", "get_handler"]
