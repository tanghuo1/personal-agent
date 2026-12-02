"""阶段 2 工具注册表：统一管理工具名、用途、参数 JSON Schema 与执行函数。

内核只通过 get_tool_schemas() / get_handler() 使用本模块，
因此新增工具只需在此登记，无需修改 agent/graph.py 节点代码。
"""
from __future__ import annotations

import copy
import importlib
import inspect
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable

from . import fail, ok
from .example_tool import echo_params
from .file_reader import read_text_file
from .file_tools import edit_file, list_dir, write_file
from .shell_tool import run_shell
from .skill_tool import load_skill
from .summarize import summarize_items
from .todo_tools import add_todo, complete_todo, list_todos

logger = logging.getLogger(__name__)

# 运行时注册（阶段 II）：MCP 工具等外部能力在进程内动态登记/撤销。
# 用锁保护字典读写，避免与主线程的 schema 下发并发时出现不一致。
_REGISTRY_LOCK = threading.RLock()

# 联网搜索 / URL 抓取由同事 C 的 tools/web_tools.py 提供。
# 该文件尚未合并时降级：注册表照常登记工具条目，但调用时返回可读错误，
# 不让注册表导入失败（否则内核会连带不可用）。
# 用 importlib 动态导入，避免模块缺失时静态检查报未解析导入。
def _load_web_tools() -> tuple[Any, Any, str]:
    """尝试加载同事 C 的联网工具模块。

    返回：(web_search 函数, fetch_url 函数, 错误说明)；
          模块缺失或函数缺失时，函数为 None，错误说明非空。
    """
    # 模块名放在变量里：本模块是同包内的可选依赖（同事 C 的分支合并前不存在），
    # 写死字符串常量会被静态检查当成第三方导入。
    module_name = ".web_tools"
    try:
        module = importlib.import_module(module_name, __package__)
    except Exception as exc:
        return None, None, f"tools/web_tools.py 尚未就绪：{exc}"
    search = getattr(module, "web_search", None)
    fetch = getattr(module, "fetch_url", None)
    missing = [
        name
        for name, value in (("web_search", search), ("fetch_url", fetch))
        if not callable(value)
    ]
    error = f"tools/web_tools.py 缺少可调用函数：{', '.join(missing)}" if missing else ""
    return (search if callable(search) else None, fetch if callable(fetch) else None, error)


_web_search, _fetch_url, _WEB_TOOLS_ERROR = _load_web_tools()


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


# ---------------------------------------------------------------------------
# 联网工具适配层（同事 C 的 tools/web_tools.py 尚未合并时可降级）
# ---------------------------------------------------------------------------
def _invoke_web_tool(func: Callable[..., Any], params: dict) -> Any:
    """调用同事 C 的联网工具，兼容「收 dict」与「收具名参数」两种签名。

    参数：func 为目标函数，params 为注册表收到的参数字典。
    返回：目标函数的返回值。
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return func(params)
    parameters = signature.parameters
    accepts_kwargs = any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    positional = [
        item
        for item in parameters.values()
        if item.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) == 1 and not accepts_kwargs:
        if positional[0].name in {"params", "arguments", "args", "payload"}:
            return func(params)
        filtered = {key: value for key, value in params.items() if key in parameters}
        return func(**filtered)
    if accepts_kwargs:
        return func(**params)
    filtered = {key: value for key, value in params.items() if key in parameters}
    return func(**filtered)


def _adapt_web_tool(func: Callable[..., Any] | None, tool_name: str) -> Callable[[dict], dict]:
    """把同事 C 的联网工具包装成注册表约定的 func(params) -> dict。

    参数：func 为原始工具函数（可为 None，表示尚未就绪），tool_name 为工具名。
    返回：注册表可直接使用的 handler；未就绪时返回可读错误而非抛异常。
    """

    def handler(params: dict) -> dict:
        if func is None:
            reason = _WEB_TOOLS_ERROR or "联网工具模块尚未就绪"
            return fail(f"{tool_name} 暂不可用：{reason}")
        if not isinstance(params, dict):
            return fail("params 必须是 dict 类型")
        try:
            result = _invoke_web_tool(func, params)
        except TypeError as exc:
            return fail(f"{tool_name} 参数不匹配：{exc}")
        except Exception as exc:
            return fail(f"{tool_name} 执行失败：{exc}")
        if isinstance(result, dict):
            return result
        return ok({"result": result}, f"{tool_name} 执行完成")

    return handler


_WEB_SEARCH_HANDLER = _adapt_web_tool(_web_search, "web_search")
_FETCH_URL_HANDLER = _adapt_web_tool(_fetch_url, "fetch_url")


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
    "write_file": ToolSpec(
        name="write_file",
        description=(
            "在项目工作目录内新建或覆盖 UTF-8 文本文件（路径不得超出项目根）。"
            "写操作受权限模式约束：readonly 一律拒绝；ask（默认）需用户同意后带 "
            "confirm=true 重试，否则返回 needs_confirmation；auto 无需确认。"
            "目标已存在且未指定 overwrite=true 时拒绝写入，需改用 edit_file 或显式要求覆盖。"
            "当用户要求创建文件、写入内容、覆盖保存文档时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "项目根目录内的文件路径（相对路径或根内绝对路径），不允许 ../ 越界",
                },
                "content": {
                    "type": "string",
                    "description": "要写入文件的 UTF-8 文本内容",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "可选：目标已存在时是否允许覆盖，默认 false",
                },
                "confirm": {
                    "type": "boolean",
                    "description": (
                        "可选：ask 模式下需用户同意后置 true 才能执行；auto 模式无需设置"
                    ),
                },
            },
            ["path", "content"],
        ),
        handler=write_file,
    ),
    "edit_file": ToolSpec(
        name="edit_file",
        description=(
            "对项目工作目录内的文本文件做精确字符串替换：old 必须唯一命中，"
            "命中 0 次或多次都直接报错（多次命中时需补充更长且唯一的上下文，不会猜测）。"
            "写操作受权限模式约束：readonly 一律拒绝；ask（默认）需用户同意后带 "
            "confirm=true 重试，否则返回 needs_confirmation；auto 无需确认。"
            "当用户要求修改文件中的某段内容、替换关键词时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "项目根目录内的文件路径（相对路径或根内绝对路径），不允许 ../ 越界",
                },
                "old": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要替换的原文本（必须与文件内容完全一致且只出现一次）",
                },
                "new": {
                    "type": "string",
                    "description": "替换后的新文本",
                },
                "confirm": {
                    "type": "boolean",
                    "description": (
                        "可选：ask 模式下需用户同意后置 true 才能执行；auto 模式无需设置"
                    ),
                },
            },
            ["path", "old", "new"],
        ),
        handler=edit_file,
    ),
    "list_dir": ToolSpec(
        name="list_dir",
        description=(
            "列出项目工作目录内的目录树，包含每个条目的类型、字节大小与文本行数"
            "（二进制文件行数显示为 -），最多递归 3 层，并排除 .git/.venv/__pycache__。"
            "当用户需要查看有哪些文件、目录结构长什么样时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "description": "可选：要列出的目录（默认为项目根 \".\"），不允许 ../ 越界",
                },
                "depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "description": "可选：展开深度，1 表示只列一层，最大 3，默认 1",
                },
            },
            [],
        ),
        handler=list_dir,
    ),
    "run_shell": ToolSpec(
        name="run_shell",
        description=(
            "在受控权限模式下执行一条命令。权限模式 readonly 一律拒绝；"
            "ask 仅放行只读白名单命令（dir/ls/cat/type/head/tail/git status/git log/"
            "git diff/python --version/where/which/echo）；auto 放行任意命令。"
            "命令不经 shell 解释器执行（不支持管道与重定向），默认超时 30 秒、"
            "输出超过 8000 字符自动截断。当用户要求执行命令、运行脚本、查看 git 状态时使用。"
        ),
        parameters=_object_schema(
            {
                "command": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要执行的命令及其参数，例如 \"git status\"",
                },
                "timeout": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 600,
                    "description": "可选：超时秒数，默认取配置 SHELL_TIMEOUT（30 秒）",
                },
            },
            ["command"],
        ),
        handler=run_shell,
    ),
    "web_search": ToolSpec(
        name="web_search",
        description=(
            "联网搜索：按查询词返回若干条结果的标题、链接、摘要与时间，可选限定时间范围。"
            "当用户询问需要联网的信息、要求核实最新动态或事实时使用。"
        ),
        parameters=_object_schema(
            {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "搜索关键词或问题",
                },
                "time_range": {
                    "type": "string",
                    "description": "可选：时间范围限定，例如 \"day\"、\"week\"、\"month\"、\"year\"",
                },
            },
            ["query"],
        ),
        handler=_WEB_SEARCH_HANDLER,
    ),
    "fetch_url": ToolSpec(
        name="fetch_url",
        description=(
            "抓取指定 URL 的正文内容（去除导航与广告，PDF 提取文本），返回标题与可读文本。"
            "当用户给出具体网址并要求阅读、总结该页面内容时使用。"
        ),
        parameters=_object_schema(
            {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要抓取的 http/https 网址",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：返回正文的最大字符数，默认由工具内部决定",
                },
            },
            ["url"],
        ),
        handler=_FETCH_URL_HANDLER,
    ),
    "load_skill": ToolSpec(
        name="load_skill",
        description=(
            "按名称载入一个技能的完整说明（步骤、约束、输出格式）。"
            "当系统提示的 [可用技能] 段里某个技能的描述与当前任务匹配时调用它，"
            "取回正文后按正文继续处理；同一轮内可自行调用，无需用户手动加载。"
            "名称必须是 [可用技能] 中列出的技能名。"
        ),
        parameters=_object_schema(
            {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要载入的技能名，例如 example",
                }
            },
            ["name"],
        ),
        handler=load_skill,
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


# ---------------------------------------------------------------------------
# 运行时注册（阶段 II）：MCP 工具等外部能力在进程内动态登记/撤销
# ---------------------------------------------------------------------------
def register_tool(spec: ToolSpec, *, overwrite: bool = False) -> bool:
    """运行时把一个工具登记进注册表。

    与模块级的 ``TOOL_REGISTRY`` 静态登记等价，但可在进程运行期调用：
    MCP 客户端在 ``init_mcp()`` 里用它把远端工具挂进同一条分发链路，
    因此内核（``get_tool_schemas`` / ``get_handler``）无需任何改动。

    参数：
        spec 为待登记的 :class:`ToolSpec`（name 不得为空）。
        overwrite 为 True 时允许覆盖同名既有工具；默认 False，重名即拒绝。
    返回：登记成功返回 True；因重名被拒返回 False。
    异常：spec 不是 ToolSpec 或工具名为空时抛 TypeError / ValueError。
    """
    if not isinstance(spec, ToolSpec):
        raise TypeError("spec 必须是 ToolSpec 实例")
    name = str(spec.name or "").strip()
    if not name:
        raise ValueError("工具名不能为空")
    with _REGISTRY_LOCK:
        if name in TOOL_REGISTRY and not overwrite:
            logger.warning("工具已存在，跳过运行时注册：%s", name)
            return False
        TOOL_REGISTRY[name] = spec
    logger.info("已运行时注册工具：%s", name)
    return True


def unregister_tool(name: str) -> bool:
    """运行时撤销一个已登记的工具。

    参数：name 为工具名。
    返回：确实移除时返回 True；本来就不存在时返回 False。
    """
    if not isinstance(name, str) or not name:
        return False
    with _REGISTRY_LOCK:
        removed = TOOL_REGISTRY.pop(name, None) is not None
    if removed:
        logger.info("已撤销运行时注册工具：%s", name)
    return removed


__all__ = [
    "ToolSpec",
    "TOOL_REGISTRY",
    "validate_params",
    "get_tool_schemas",
    "get_handler",
    "register_tool",
    "unregister_tool",
]
