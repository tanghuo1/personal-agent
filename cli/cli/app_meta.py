"""CLI 元信息：命令/技能/提示词/MCP 扫描、警告与工作区/会话标签（从 app 拆出）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agent import config
from agent.logging_setup import get_logger

from . import commands as command_module
from . import render as render_module
from . import sessions as sessions_module
from ._module_ref import delegated
from .render import ASSISTANT_NAME, Section

logger = get_logger("cli")


def _builtin_command_names() -> set[str]:
    """内置斜杠命令名集合（同名提示词模板不覆盖内置命令，规格 5.2）。"""
    names: set[str] = set()
    try:
        for name, _description in command_module.COMMAND_HELP:
            names.add(str(name).strip().lower())
    except Exception:  # noqa: BLE001 - 命令表不可用时按空集处理
        pass
    handlers = getattr(command_module, "_HANDLERS", {})
    try:
        names |= {str(key).strip().lower() for key in handlers}
    except Exception:  # noqa: BLE001 - 内部结构变化时忽略
        pass
    return names


def _scan_skills() -> tuple[list[str], list[str]]:
    """扫描技能：返回 ``(技能名列表, 警告列表)``（规格 5.2 / 5.3）。

    数据源：``agent.skills.scan_skills()``；技能名取 ``name``，冲突与坏文件
    等提示取 ``warnings``。扫描失败时返回空列表（整区隐藏），不打断启动。
    """
    try:
        from agent import skills

        scan = skills.scan_skills()
    except Exception as exc:  # noqa: BLE001 - 技能目录不可用不影响启动
        logger.warning("扫描技能目录失败（分区留空）：%s", exc)
        return [], []
    names: list[str] = []
    warnings: list[str] = []
    for skill in getattr(scan, "skills", []) or []:
        name = str(getattr(skill, "name", "") or "").strip()
        if name:
            names.append(name)
    for warning in getattr(scan, "warnings", []) or []:
        text = str(warning or "").strip()
        if text:
            warnings.append(text)
    return names, warnings


def _scan_prompts() -> tuple[list[str], list[str]]:
    """扫描提示词模板：返回 ``(/模板名列表, 警告列表)``（规格 5.2）。

    模板名映射为 ``/<name>``；与内置命令同名的模板不展示（内置命令优先）。
    """
    try:
        from agent import skills

        scan = skills.scan_prompts()
    except Exception as exc:  # noqa: BLE001 - 模板目录不可用不影响启动
        logger.warning("扫描提示词模板失败（分区留空）：%s", exc)
        return [], []
    builtin = _builtin_command_names()
    names: list[str] = []
    warnings: list[str] = []
    for template in getattr(scan, "templates", []) or []:
        name = str(getattr(template, "name", "") or "").strip()
        if not name or name.lower() in builtin:
            continue
        names.append(f"/{name}")
    for warning in getattr(scan, "warnings", []) or []:
        text = str(warning or "").strip()
        if text:
            warnings.append(text)
    return names, warnings


def _mcp_extensions() -> list[str]:
    """MCP 扩展分区数据：``name (online|offline)``（规格 5.2）。

    数据源：``agent.mcp_bridge.list_mcp_servers()``；没有启用的 server 时返回
    空列表（渲染层整区隐藏）。
    """
    try:
        from agent import mcp_bridge

        servers = mcp_bridge.list_mcp_servers()
    except Exception as exc:  # noqa: BLE001 - MCP 不可用不影响启动
        logger.warning("读取 MCP server 列表失败（分区留空）：%s", exc)
        return []
    items: list[str] = []
    for server in servers or []:
        if not isinstance(server, dict):
            continue
        name = str(server.get("name") or "").strip()
        if not name:
            continue
        status = str(server.get("status") or "").strip().lower()
        if not status:
            status = "offline" if server.get("error") else "online"
        items.append(f"{name} ({status})")
    return items


def _meta_sections() -> list[Section]:
    """元信息分区数据源（规格 5.2）。

    - Skills ← ``agent.skills.scan_skills()``（技能名）
    - Prompts ← ``agent.skills.scan_prompts()``（``/<模板名>``）
    - Extensions ← ``agent.mcp_bridge.list_mcp_servers()``（name + 在线状态）

    空注册表由 :func:`cli.render.render_sections` 整区隐藏，这里不做隐藏逻辑。
    """
    skill_names, _skill_warnings = _scan_skills()
    prompt_names, _prompt_warnings = _scan_prompts()
    return [
        Section("Skills", skill_names),
        Section("Prompts", prompt_names),
        Section("Extensions", _mcp_extensions()),
    ]


# 同名技能 / 模板冲突的 warning 文本（来自 agent/skills.py）：
#   "技能 <name> 在<来源>目录与<来源>目录均存在；按项目优先使用 <path>，已忽略 <path>"
_CONFLICT_PATTERN = re.compile(
    r"^(?:技能|提示词模板)\s+(?P<name>\S+)\s+"
    r"在(?P<src_a>[^，,]+?)目录与(?P<src_b>[^，,]+?)目录均存在；"
    r"按项目优先使用\s+(?P<keep>.+?)，已忽略\s+(?P<drop>.+)$"
)


def _warning_entry(message: str) -> dict[str, Any]:
    """把一条扫描 warning 转成渲染层可消费的结构化条目。

    结构：``{"name", "entries": [{"path", "selected", "note"}], "message"}``；
    ``message`` 保留原始文本，便于渲染层直接展示汇总行。
    """
    text = str(message or "").strip()
    conflict = _CONFLICT_PATTERN.match(text)
    if conflict:
        return {
            "name": conflict.group("name"),
            "entries": [
                {
                    "path": conflict.group("keep").strip(),
                    "selected": True,
                    "note": f"{conflict.group('src_a').strip()}目录",
                },
                {
                    "path": conflict.group("drop").strip(),
                    "selected": False,
                    "note": f"{conflict.group('src_b').strip()}目录",
                },
            ],
            "message": text,
        }
    label, _, rest = text.partition("：")
    path = rest.split("（")[0].strip() if rest else ""
    return {
        "name": label.strip() or "warnings",
        "entries": (
            [{"path": path, "selected": False, "note": "skipped"}] if path else []
        ),
        "message": text,
    }


def _skill_warnings() -> list[dict[str, Any]]:
    """同名技能 / 模板冲突树数据源（规格 5.3 / 5.4）。

    数据来自 ``scan_skills()`` 与 ``scan_prompts()`` 的 ``warnings``；无冲突时
    返回空列表（渲染层整区隐藏）。
    """
    _skill_names, skill_warnings = _scan_skills()
    _prompt_names, prompt_warnings = _scan_prompts()
    return [_warning_entry(text) for text in (*skill_warnings, *prompt_warnings)]


def _workspace_root() -> Path:
    """显示/探测用的工作区根（REVIEW R6）。

    ``agent.config.workspace_root()`` 开发态固定为仓库根、打包态按
    ``AGENT_WORKSPACE`` → 当前目录 → 安装目录兜底；禁止再用 ``Path.cwd()``
    作为显示目录（从 ``.venv/Scripts`` 启动时会把 Scripts 画进 Header/Footer）。
    任何异常都回退 ``Path.cwd()``，保证界面不断。
    """
    try:
        root = config.workspace_base()
        return root if isinstance(root, Path) else Path(root)
    except Exception:  # noqa: BLE001 - 配置不可用时只影响显示目录
        return Path.cwd()


def _git_branch() -> str:
    """工作区根的 git 分支名；探测不到时返回空串（不报错）。"""
    try:
        return render_module.detect_git_branch(_workspace_root()) or ""
    except Exception:  # noqa: BLE001 - git 不可用时按无分支处理
        return ""


def _session_breadcrumb() -> str:
    """Footer 面包屑：非默认会话追加会话名（W4 阶段 V）。

    默认会话不加后缀，因此未切换多会话时 Footer 逐字不变。
    """
    label = _session_label()
    return f"{ASSISTANT_NAME} · {label}" if label else ASSISTANT_NAME


def _session_label() -> str:
    """当前会话名（默认会话/读取失败返回空串）。"""
    try:
        return sessions_module.current_label()
    except Exception as exc:  # noqa: BLE001 - 会话模块不可用时不标注
        logger.debug("读取当前会话名失败：%s", exc)
        return ""


def _session_chat(manager: Any, session: Any) -> Any:
    """CLI 会话对象对应的 :class:`cli.sessions.ChatSession`。

    会话对象没有 ``session_id``（旧用例/裸构造）或 id 找不到时回退默认会话，
    因此未使用多会话时行为与之前完全一致。
    """
    session_id = str(
        getattr(session, "session_id", "") or sessions_module.DEFAULT_SESSION_ID
    )
    chat = manager.get(session_id)
    if chat is not None:
        return chat
    return sessions_module.ChatSession(root=manager.root)

_scan_skills_impl = _scan_skills
_scan_prompts_impl = _scan_prompts
_mcp_extensions_impl = _mcp_extensions
_scan_skills = delegated("cli.app", "_scan_skills")
_scan_prompts = delegated("cli.app", "_scan_prompts")
_mcp_extensions = delegated("cli.app", "_mcp_extensions")
