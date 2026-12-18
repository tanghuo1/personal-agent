"""工具注册信息的公共数据结构。

``ToolSpec`` 与 ``_object_schema`` 从 registry 抽到此处，供各领域工具定义模块
（tools/specs/*.py）与 registry 共用，避免领域模块反向依赖 registry 造成循环导入。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# 能力标签全集（R1）：所有内置工具必须从该集合取值。
# - read_local：读取本地文件/配置/状态；
# - read_external：读取邮件、网页、远端服务等外部不可信内容；
# - write_workspace：只写工作区内；
# - write_outside：可能写工作区外路径；
# - execute：执行命令/启动进程/操控浏览器产生动作；
# - send_external：对外发送数据；
# - persist：创建/修改会自动运行或长期影响行为的东西（定时任务、监控、记忆、
#   联系人、项目规则、技能等）；
# - delete：删除或不可逆地改动用户数据。
CAPABILITIES: frozenset[str] = frozenset(
    {
        "read_local",
        "read_external",
        "write_workspace",
        "write_outside",
        "execute",
        "send_external",
        "persist",
        "delete",
    }
)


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

    R1 新增能力标签：
    - ``capabilities``：``frozenset[str]``，取值只能来自 :data:`CAPABILITIES`；
      ``mutating=True`` 时必须非空，否则构造即抛错（新工具不标无法注册）；
    - ``capabilities_for``：可选判定函数，按本次调用参数返回实际能力集合
      （写文件类工具按目标路径在工作区内/外返回 write_workspace / write_outside）。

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
    capabilities: frozenset[str] = frozenset()
    capabilities_for: Callable[[dict], frozenset[str]] | None = None

    def __post_init__(self) -> None:
        caps = self.capabilities
        if not isinstance(caps, frozenset):
            caps = frozenset(caps or ())
            object.__setattr__(self, "capabilities", caps)
        unknown = set(caps) - set(CAPABILITIES)
        if unknown:
            raise ValueError(
                f"工具 {self.name} 的 capabilities 含未知标签：{sorted(unknown)}；"
                f"允许值：{sorted(CAPABILITIES)}"
            )
        if self.mutating and not caps:
            raise ValueError(
                f"工具 {self.name} 标记了 mutating=True，但 capabilities 为空："
                "请从 CAPABILITIES 中声明至少一个能力标签"
            )
        if self.capabilities_for is not None and not callable(self.capabilities_for):
            raise TypeError(f"工具 {self.name} 的 capabilities_for 必须可调用")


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


def write_capabilities_for_path(raw_path: object) -> frozenset[str]:
    """按目标路径判定写文件能力：工作区内 write_workspace，否则 write_outside。

    解析复用 :func:`tools.file_tools._resolve_in_root`（含 ``..`` 穿越与
    符号链接/联接点拒绝），再用 :func:`tools.path_safety.canonical` 比较
    目标与 :func:`agent.config.workspace_base`（真实工作目录）。不使用
    ``workspace_root()``：全盘模式下它会放大到盘符根，导致工作区外路径
    全部被误判为工作区内。
    无法解析或异常时保守返回 ``{"write_outside"}``。
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return frozenset({"write_outside"})
    try:
        from agent import config as _config
        from ..file_tools import _resolve_in_root
        from ..path_safety import canonical

        target, error = _resolve_in_root(raw_path)
        if target is None or error:
            return frozenset({"write_outside"})
        root = _config.workspace_base()
        inside = canonical(Path(target)).is_relative_to(canonical(Path(root)))
    except Exception:  # noqa: BLE001 - 判定异常按工作区外保守处理
        return frozenset({"write_outside"})
    return frozenset({"write_workspace"}) if inside else frozenset({"write_outside"})


def write_capabilities_for_param(params: object) -> frozenset[str]:
    """写文件类工具 ``capabilities_for``：取 ``params["path"]`` 判定。"""
    raw_path = params.get("path") if isinstance(params, dict) else None
    return write_capabilities_for_path(raw_path)


def _patch_header_paths(patch: str) -> list[str]:
    """从 unified diff 的 ``---``/``+++`` 头提取目标路径（只做能力判定）。"""
    paths: list[str] = []
    for line in patch.splitlines():
        if not (line.startswith("--- ") or line.startswith("+++ ")):
            continue
        value = line[4:].strip()
        if "\t" in value:
            value = value.split("\t", 1)[0].strip()
        if not value or value == "/dev/null":
            continue
        value = value.replace("\\", "/")
        if value.startswith("a/") or value.startswith("b/"):
            value = value[2:]
        if value.startswith('"') or value.endswith('"'):
            continue
        if value:
            paths.append(value)
    return paths


def patch_capabilities_for_params(params: object) -> frozenset[str]:
    """``apply_patch`` 的 ``capabilities_for``：解析补丁内全部目标路径。"""
    patch = params.get("patch") if isinstance(params, dict) else None
    if not isinstance(patch, str) or not patch.strip():
        return frozenset({"write_outside"})
    paths = _patch_header_paths(patch)
    if not paths:
        return frozenset({"write_outside"})
    result: set[str] = set()
    for raw_path in paths:
        result.update(write_capabilities_for_path(raw_path))
        if "write_outside" in result:
            return frozenset({"write_outside"})
    return frozenset(result)


def download_capabilities_for_params(params: object) -> frozenset[str]:
    """``download_url`` 的 ``capabilities_for``：目标是 artifacts/ 内文件。"""
    filename = params.get("filename") if isinstance(params, dict) else None
    name = filename.strip() if isinstance(filename, str) and filename.strip() else "download.bin"
    return write_capabilities_for_path(f"artifacts/{name}")
