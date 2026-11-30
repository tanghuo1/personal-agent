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
from .summarize import summarize_items
from .todo_tools import add_todo, complete_todo, list_todos


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的注册信息。

    字段：name 为工具名，description 为供模型选择工具的用途说明，
    parameters 为参数 JSON Schema，handler 为 func(params: dict) -> dict 执行函数，
    hidden 为 True 时不应下发给模型（P3-12：仅保留注册与直接调用能力）。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict], dict]
    hidden: bool = False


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
            "汇总多条文本/链接要点，输出主题、关键结论、待跟进项、后续动作、"
            "链接与条目数量。当用户要求总结、归纳、汇总一组信息时使用。"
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
        # P3-12：示例工具不下发给模型，但保留注册表与 get_handler 直接调用。
        hidden=True,
    ),
}


# 基础 JSON Schema 类型检查器；bool 是 int 的子类，需显式排除。
_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}
_TYPE_LABELS = {
    "string": "字符串",
    "number": "数字",
    "integer": "整数",
    "boolean": "布尔值",
    "array": "数组",
    "object": "对象",
}


def _validate_value(key: str, value: Any, prop: dict[str, Any]) -> list[str]:
    """按单个属性的 JSON Schema 校验取值，返回结构化错误列表。"""
    errors: list[str] = []
    expected = prop.get("type")
    checker = _TYPE_CHECKS.get(expected) if isinstance(expected, str) else None
    if checker is not None and not checker(value):
        label = (
            _TYPE_LABELS.get(expected, expected)
            if isinstance(expected, str)
            else str(expected)
        )
        return [f"参数 {key} 类型错误：应为{label}"]

    if "enum" in prop and value not in prop["enum"]:
        errors.append(f"参数 {key} 取值不合法：{value!r} 不在允许范围内")

    if isinstance(value, str):
        if "minLength" in prop and len(value) < prop["minLength"]:
            errors.append(f"参数 {key} 长度不足：至少 {prop['minLength']} 个字符")
        if "maxLength" in prop and len(value) > prop["maxLength"]:
            errors.append(f"参数 {key} 长度超限：最多 {prop['maxLength']} 个字符")

    if isinstance(value, list):
        if "minItems" in prop and len(value) < prop["minItems"]:
            errors.append(f"参数 {key} 条目数不足：至少 {prop['minItems']} 项")
        if "maxItems" in prop and len(value) > prop["maxItems"]:
            errors.append(f"参数 {key} 条目数超限：最多 {prop['maxItems']} 项")
        item_schema = prop.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_validate_value(f"{key}[{index}]", item, item_schema))

    if isinstance(value, dict) and isinstance(prop.get("properties"), dict):
        for sub_key, sub_value in value.items():
            sub_schema = prop["properties"].get(sub_key)
            if isinstance(sub_schema, dict):
                errors.extend(_validate_value(f"{key}.{sub_key}", sub_value, sub_schema))

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in prop and value < prop["minimum"]:
            errors.append(f"参数 {key} 小于最小值 {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            errors.append(f"参数 {key} 大于最大值 {prop['maximum']}")
    return errors


def validate_params(name: str, params: Any) -> list[str]:
    """分发前按注册表 schema 校验工具参数。

    参数：name 为工具名，params 为待校验的参数对象。
    返回：错误说明字符串列表；空列表表示校验通过，不调用任何 handler。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    if spec is None:
        return [f"未知工具：{name}"]
    if not isinstance(params, dict):
        return ["工具参数必须是对象"]

    schema = spec.parameters
    properties = schema.get("properties", {})
    errors: list[str] = []

    for key in schema.get("required", []):
        if key not in params:
            errors.append(f"缺少必填参数：{key}")

    if schema.get("additionalProperties", True) is False:
        for key in params:
            if key not in properties:
                errors.append(f"不允许的额外参数：{key}")

    for key, value in params.items():
        prop = properties.get(key)
        if isinstance(prop, dict):
            errors.extend(_validate_value(key, value, prop))
    return errors


def get_tool_schemas() -> list[dict[str, Any]]:
    """输出 OpenAI chat.completions 所需的 tools 参数。

    参数：无。
    返回：列表，每项为 {"type": "function", "function": {"name",
          "description", "parameters"}}；每次深拷贝，避免调用方污染注册表。
          ``hidden`` 工具（如 echo_params）不下发。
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
        if not spec.hidden
    ]


def get_handler(name: str) -> Callable[[dict], dict] | None:
    """按工具名取执行函数。

    参数：name 为注册表中的工具名。
    返回：对应的 func(params: dict) -> dict 执行函数；未知工具名返回 None。
    """
    spec = TOOL_REGISTRY.get(name) if isinstance(name, str) else None
    return spec.handler if spec is not None else None


__all__ = [
    "ToolSpec",
    "TOOL_REGISTRY",
    "validate_params",
    "get_tool_schemas",
    "get_handler",
]
