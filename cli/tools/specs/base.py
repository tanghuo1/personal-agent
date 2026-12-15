"""工具注册信息的公共数据结构。

``ToolSpec`` 与 ``_object_schema`` 从 registry 抽到此处，供各领域工具定义模块
（tools/specs/*.py）与 registry 共用，避免领域模块反向依赖 registry 造成循环导入。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的注册信息。

    字段：name 为工具名，description 为供模型选择工具的用途说明，
    parameters 为参数 JSON Schema，handler 为 func(params: dict) -> dict 执行函数，
    hidden 为 True 时不应下发给模型（P3-12：仅保留注册与直接调用能力）。

    阶段 III（P1 #12）新增权限分级标注（默认保守：未显式声明的工具按会改动处理）：
    - ``mutating``：True 表示会改动工作区或执行命令（write_file / edit_file /
      run_shell / add_todo / complete_todo，以及所有 MCP 工具）。
      ``readonly`` 权限与计划模式一律拒绝；只读工具必须显式标 False；
    - ``confirm_required``：True 表示 ``ask`` 权限下必须先获得用户/UI 的审批
      （写文件、shell、MCP 工具）；待办类低风险写显式标 False，不打断对话；
    - ``readonly_call``：可选判定函数，返回 True 表示「这一次调用等价于只读」
      （run_shell 复用它豁免 ask 模式下白名单内的只读命令确认）。

    ``returns_untrusted``：True 表示工具结果包含外部不可信内容（邮件正文、
    网页、搜索结果、下载内容、浏览器页面、MCP 远端返回等）。``get_handler``
    统一在返回前用 :func:`tools.untrusted.wrap_untrusted` 标注并包裹正文。

    注意：``params["confirm"]`` 不是授权来源。模型可以自行编造该字段，
    因此权限判定只认 ``check_tool_permission(approved=True)``（由真实用户
    审批回调驱动）或 ``readonly_call``。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict], dict]
    hidden: bool = False
    mutating: bool = True
    confirm_required: bool = True
    readonly_call: Callable[[dict], bool] | None = None
    returns_untrusted: bool = False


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
