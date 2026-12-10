"""项目规则文件读取：固定文件名、只读、限长。

后端把它注入 system prompt，桌面端通过 `/api/project-rules` 只读展示同一份内容。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config

# 只允许这些固定文件名；调用方不能传路径。
PROJECT_RULE_FILES = ("AGENTS.md", "PERSONAL_AGENT.md", "CLAUDE.md")

# 单文件最多读取的字节数；展示与注入都按这个上限截断。
MAX_PROJECT_RULE_BYTES = 64 * 1024


def load_project_rules(
    root: Path | str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """读取工作区根目录的固定规则文件。

    参数：root 为工作区根；省略时用 :func:`agent.config.workspace_base`。
    返回：``(files, warnings)``；files 项为 ``{name,path,content}``。
    安全：只打开白名单文件名；符号链接解析到工作区外时跳过。

    这里用 ``workspace_base`` 而不是 ``workspace_root``：全盘模式下 root 会
    放大到盘符根，规则文件仍应从真实工作目录读取。
    """
    base_raw = root if root is not None else config.workspace_base()
    try:
        base = Path(base_raw).resolve()
    except (OSError, RuntimeError) as exc:
        return [], [f"workspace root is not resolvable: {exc}"]

    files: list[dict[str, Any]] = []
    warnings: list[str] = []
    for name in PROJECT_RULE_FILES:
        path = base / name
        try:
            if not path.is_file():
                continue
            resolved = path.resolve()
            if resolved != base and not resolved.is_relative_to(base):
                warnings.append(f"{name}: ignored (resolves outside the workspace)")
                continue
            with path.open("rb") as stream:
                data = stream.read(MAX_PROJECT_RULE_BYTES + 1)
        except (OSError, RuntimeError) as exc:
            warnings.append(f"{name}: {exc}")
            continue
        if len(data) > MAX_PROJECT_RULE_BYTES:
            # 历史接口契约：超长文件静默截断，不新增 warning。
            pass
        files.append(
            {
                "name": name,
                "path": str(path),
                "content": data[:MAX_PROJECT_RULE_BYTES].decode("utf-8", errors="replace"),
            }
        )
    return files, warnings


def rules_prompt_block(files: list[dict[str, Any]]) -> str:
    """把规则文件拼成 system prompt 段落；空列表返回空串。"""
    if not files:
        return ""
    parts = ["[项目规则]"]
    for item in files:
        name = str(item.get("name") or "")
        content = str(item.get("content") or "").strip()
        if not name or not content:
            continue
        parts.append(f"## {name}\n{content}")
    return "\n\n".join(parts) if len(parts) > 1 else ""
