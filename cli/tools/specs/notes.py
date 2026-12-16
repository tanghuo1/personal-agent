"""汇总与待办类工具定义。"""
from __future__ import annotations

from ..summarize import summarize_items
from ..todo_tools import add_todo, complete_todo, list_todos
from .base import ToolSpec, _object_schema


def build_specs() -> dict[str, ToolSpec]:
    return {
    "summarize_items": ToolSpec(
        name="summarize_items",
        capabilities=frozenset({"read_local"}),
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
        # 只读：不修改工作区。
        mutating=False,
    ),
    "add_todo": ToolSpec(
        name="add_todo",
        capabilities=frozenset({"write_workspace"}),
        description="新增一条待办事项并持久化。当用户要求添加待办、记住要做的事时使用。",
        parameters=_object_schema(
            {"text": {"type": "string", "minLength": 1, "description": "待办内容，不能为空"}},
            ["text"],
        ),
        handler=add_todo,
        # 低风险写：readonly 拒绝，ask 不要求确认。
        mutating=True,
        confirm_required=False,
    ),
    "list_todos": ToolSpec(
        name="list_todos",
        capabilities=frozenset({"read_local"}),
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
        mutating=False,
    ),
    "complete_todo": ToolSpec(
        name="complete_todo",
        capabilities=frozenset({"write_workspace"}),
        description="将指定 id 的待办标记为已完成。当用户要求完成或勾销某条待办时使用。",
        parameters=_object_schema(
            {"id": {"type": "string", "minLength": 1, "description": "待办 id，例如 todo_001"}},
            ["id"],
        ),
        handler=complete_todo,
        # 低风险写：readonly 拒绝，ask 不要求确认。
        mutating=True,
        confirm_required=False,
    ),
    }
