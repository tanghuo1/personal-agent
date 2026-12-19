"""工具注册信息的公共数据结构。

``ToolSpec`` 与 ``_object_schema`` 从 registry 抽到此处，供各领域工具定义模块
（tools/specs/*.py）与 registry 共用，避免领域模块反向依赖 registry 造成循环导入。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent.project_rules import PROJECT_RULE_FILES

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


def _normalize_sensitive_part(part: str) -> str:
    """比较敏感文件名/目录名前归一化单段路径：小写并去掉末尾空格和点。

    Windows 会把 ``.git.``、``AGENTS.md `` 当作 ``.git``、``AGENTS.md``，
    比较前统一去掉尾随空格和点（A1）。
    """
    return part.lower().rstrip(" .")


# A2：写入后会改变 agent 行为或凭据/自动化配置的敏感路径清单。
# A1：路径最后一段是 .git 的文件（gitfile，内容 gitdir: <目录>）也要拦，
# 切断「写 .git 指向任意目录，再写 core.fsmonitor」的绕过链。
# A2（第四轮）：补 .gitmodules、.envrc（direnv 进入目录时执行）、.env.* 前缀，
# 目录清单 .github/ 覆盖 workflows 之外的其他目录，并加 .vscode/tasks.json
# （打开文件夹时可自动运行）这一路径规则。
# 命中时：工作区内返回 {"write_workspace", "persist"}，工作区外返回
# {"write_outside", "persist"}（tainted 守卫下需要用户确认）：
# - 文件名（任意层级、不区分大小写）：项目规则文件（PROJECT_RULE_FILES，
#   因为用户下次可能从子目录启动，子目录就成了工作区根）、.env / .env.*、
#   .git、.gitmodules、.envrc；
# - 目录（其下任意文件）：.git/ 与 .github/；
# - 路径（相邻两段）：.vscode/tasks.json。
SENSITIVE_WRITE_FILENAMES: frozenset[str] = frozenset(
    {*PROJECT_RULE_FILES, ".env", ".git", ".gitmodules", ".envrc"}
)
SENSITIVE_WRITE_DIRECTORIES: tuple[tuple[str, ...], ...] = (
    (".git",),
    (".github",),
)
SENSITIVE_WRITE_PATHS: tuple[tuple[str, ...], ...] = (
    (".vscode", "tasks.json"),
)
# `.env.*`（如 .env.local）按文件名前缀匹配。
SENSITIVE_ENV_FILE_PREFIX = ".env."
_SENSITIVE_FILENAME_KEYS: frozenset[str] = frozenset(
    _normalize_sensitive_part(name) for name in SENSITIVE_WRITE_FILENAMES
)
_SENSITIVE_DIRECTORY_KEYS: tuple[tuple[str, ...], ...] = tuple(
    tuple(_normalize_sensitive_part(part) for part in prefix)
    for prefix in SENSITIVE_WRITE_DIRECTORIES
)
_SENSITIVE_PATH_KEYS: tuple[tuple[str, ...], ...] = tuple(
    tuple(_normalize_sensitive_part(part) for part in path)
    for path in SENSITIVE_WRITE_PATHS
)


def _resolve_write_target(raw_path: object) -> tuple[Path, Path] | None:
    """解析写目标并确认在真实工作区内，返回 ``(canonical 目标, canonical 工作区)``。

    无法解析、越界或异常时返回 None（调用方按保守策略处理）。
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        from agent import config as _config
        from ..file_tools import _resolve_in_root
        from ..path_safety import canonical

        target, error = _resolve_in_root(raw_path)
        if target is None or error:
            return None
        root = canonical(Path(_config.workspace_base()))
        resolved = canonical(Path(target))
        if not resolved.is_relative_to(root):
            return None
        return resolved, root
    except Exception:  # noqa: BLE001 - 判定异常按工作区外保守处理
        return None


def _safe_canonical(path: object) -> Path | None:
    """规范化路径用于比较；无法解析时返回 None。"""
    if path is None:
        return None
    try:
        from ..path_safety import canonical

        return canonical(Path(path))
    except Exception:  # noqa: BLE001 - 解析异常按不可用处理
        return None


def _safe_workspace_base() -> Path | None:
    """真实工作目录（canonical）；不可用时返回 None。"""
    try:
        from agent import config as _config

        return _safe_canonical(_config.workspace_base())
    except Exception:  # noqa: BLE001 - 配置不可用按无豁免处理
        return None


def _resolve_loose_target(raw_path: object) -> Path | None:
    """不要求落在工作区内的规范化目标解析（供 agent 配置面判定用）。

    与 :func:`tools.file_tools._resolve_in_root` 的路径词法一致（相对路径
    拼在 :func:`agent.config.workspace_root` 上，拒绝 ``..`` 穿越），但不因
    「工作区外」返回失败；拒绝符号链接/联接点的检查仍由写工具 handler 负责。
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    raw = raw_path.strip()
    try:
        from agent import config as _config
        from ..path_safety import canonical

        if ".." in Path(raw).parts:
            return None
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = Path(_config.workspace_root()) / raw
        return canonical(candidate)
    except Exception:  # noqa: BLE001 - 解析异常按不可判定处理
        return None


def _is_in_exempt_workspace(
    target: Path, data_dirs: tuple[Path | None, ...]
) -> bool:
    """备用工作区豁免：workspace_base() 是数据目录或 app_data_dir 的严格子目录。

    桌面端备用工作区为 ``<DATA_DIR>/workspace``。当工作区本身是数据目录或
    应用数据目录的**严格子目录**（不等于它本身）时，工作区子树内的目标不因
    「位于数据目录内」这一条算敏感。
    """
    base = _safe_workspace_base()
    if base is None:
        return False
    strict_subdir = any(
        directory is not None
        and base != directory
        and base.is_relative_to(directory)
        for directory in data_dirs
    )
    if not strict_subdir:
        return False
    return target.is_relative_to(base)


def _is_agent_config_surface(target: Path) -> bool:
    """规范化目标路径是否位于 agent 配置面（不看工作区内外）。

    目录用真实函数获取：项目/用户技能目录（``agent.skills_scan``）、项目/
    用户提示词目录、当前数据目录（``agent.memory.paths.data_dir()``，与
    ``user_rules_path()`` 同一来源）、``app_data_dir()``；另加
    ``env_file_path()`` 这个文件本身。当工作区是数据目录/应用数据目录的
    严格子目录时，工作区子树内的目标只豁免「位于数据目录内」这一条；
    技能目录、提示词目录与 ``env_file_path()`` 照常判定。
    """
    try:
        from agent import config as _config
        from agent import skills_scan as _skills
        from agent.memory import paths as _memory_paths
    except Exception:  # noqa: BLE001 - 导入失败按未命中处理
        return False

    try:
        env_path = _safe_canonical(_config.env_file_path())
        if env_path is not None and target == env_path:
            return True
    except Exception:  # noqa: BLE001 - 判定异常跳过该条
        pass

    for factory in (
        _skills.project_skills_dir,
        _skills.user_skills_dir,
        _skills.project_prompts_dir,
        _skills.user_prompts_dir,
    ):
        try:
            directory = _safe_canonical(factory())
        except Exception:  # noqa: BLE001 - 单个目录不可用不影响其他规则
            directory = None
        if directory is not None and target.is_relative_to(directory):
            return True

    data_dirs: list[Path | None] = []
    try:
        data_dirs.append(_safe_canonical(_memory_paths.data_dir()))
    except Exception:  # noqa: BLE001 - 数据目录不可用跳过
        data_dirs.append(None)
    try:
        data_dirs.append(_safe_canonical(_config.app_data_dir()))
    except Exception:  # noqa: BLE001 - 应用数据目录不可用跳过
        data_dirs.append(None)

    if _is_in_exempt_workspace(target, tuple(data_dirs)):
        return False
    return any(
        directory is not None and target.is_relative_to(directory)
        for directory in data_dirs
    )


def _is_sensitive_parts(parts: tuple[str, ...]) -> bool:
    """路径分段是否命中敏感清单（每段先归一化尾随空格/点并小写）。"""
    if not parts:
        return False
    normalized = tuple(_normalize_sensitive_part(part) for part in parts)
    last = normalized[-1]
    if last in _SENSITIVE_FILENAME_KEYS or last.startswith(
        SENSITIVE_ENV_FILE_PREFIX.lower()
    ):
        return True
    for prefix in _SENSITIVE_DIRECTORY_KEYS:
        size = len(prefix)
        # 目录下的文件：路径必须比前缀多至少一段（文件本身在目录内）。
        for index in range(0, len(normalized) - size):
            if normalized[index : index + size] == prefix:
                return True
    for pattern in _SENSITIVE_PATH_KEYS:
        size = len(pattern)
        if len(normalized) >= size and normalized[-size:] == pattern:
            return True
    return False


def _sensitivity_target(raw_path: object) -> tuple[Path, bool] | None:
    """解析敏感判定目标，返回 ``(canonical 目标, 是否在工作区内)``。

    工作区内目标复用 :func:`_resolve_write_target`；解析失败但可规范化时
    按工作区外继续判定「agent 配置面」（数据目录、用户技能目录等可能在
    工作区外）。无法解析返回 None。
    """
    resolved = _resolve_write_target(raw_path)
    if resolved is not None:
        target, _root = resolved
        return target, True
    loose = _resolve_loose_target(raw_path)
    if loose is None:
        return None
    base = _safe_workspace_base()
    inside = base is not None and loose.is_relative_to(base)
    return loose, inside


def _is_sensitive_target(target: Path, inside_workspace: bool) -> bool:
    """规范化目标是否命中敏感写入判定（名单或 agent 配置面）。"""
    if inside_workspace:
        base = _safe_workspace_base()
        if base is not None:
            try:
                rel = target.relative_to(base)
            except ValueError:
                rel = None
            if rel is not None:
                parts = tuple(part for part in rel.parts if part not in ("", "."))
                if _is_sensitive_parts(parts):
                    return True
    return _is_agent_config_surface(target)


def is_sensitive_write_path(raw_path: object) -> bool:
    """目标路径是否命中敏感写入判定（含工作区外的 agent 配置面）。

    解析与工作区判定复用 :func:`write_capabilities_for_path`（真实
    :func:`agent.config.workspace_base`）；供 ``mail_save_attachment`` 等
    工具复用同一份敏感文件判定（A3）。
    """
    resolved = _sensitivity_target(raw_path)
    if resolved is None:
        return False
    target, inside = resolved
    return _is_sensitive_target(target, inside)


def sensitive_write_capabilities_for_path(raw_path: object) -> frozenset[str]:
    """敏感写路径的能力标签：命中返回写目标所在位置 + ``persist``，否则空集。

    工作区内命中返回 ``{"write_workspace", "persist"}``，工作区外命中返回
    ``{"write_outside", "persist"}``。供 A3 ``mail_save_attachment`` 等
    ``capabilities_for`` 直接复用。
    """
    resolved = _sensitivity_target(raw_path)
    if resolved is None:
        return frozenset()
    target, inside = resolved
    if not _is_sensitive_target(target, inside):
        return frozenset()
    kind = "write_workspace" if inside else "write_outside"
    return frozenset({kind, "persist"})


def write_capabilities_for_path(raw_path: object) -> frozenset[str]:
    """按目标路径判定写文件能力。

    工作区内默认 ``write_workspace``；命中敏感写入清单（项目规则文件、
    .env / .env.*、.envrc、.git、.gitmodules、.git/、.github/、
    .vscode/tasks.json）或 agent 配置面（技能/提示词目录、数据目录、
    应用数据目录、.env 文件本身）时额外带 ``persist``，返回
    ``{"write_workspace", "persist"}``；工作区外返回 ``{"write_outside"}``，
    命中 agent 配置面时返回 ``{"write_outside", "persist"}``。

    解析复用 :func:`tools.file_tools._resolve_in_root`（含 ``..`` 穿越与
    符号链接/联接点拒绝），再用 :func:`tools.path_safety.canonical` 比较
    目标与 :func:`agent.config.workspace_base`（真实工作目录）。不使用
    ``workspace_root()``：全盘模式下它会放大到盘符根，导致工作区外路径
    全部被误判为工作区内。
    无法解析或异常时保守返回 ``{"write_outside"}``。
    """
    resolved = _resolve_write_target(raw_path)
    if resolved is not None:
        target, root = resolved
        try:
            rel = target.relative_to(root)
        except ValueError:
            return frozenset({"write_outside"})
        parts = tuple(part for part in rel.parts if part not in ("", "."))
        if _is_sensitive_parts(parts) or _is_agent_config_surface(target):
            return frozenset({"write_workspace", "persist"})
        return frozenset({"write_workspace"})
    loose = _resolve_loose_target(raw_path)
    if loose is not None and _is_agent_config_surface(loose):
        return frozenset({"write_outside", "persist"})
    return frozenset({"write_outside"})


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
