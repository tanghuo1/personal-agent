"""项目/用户规则文件读取与待确认规则提议（阶段 E · F5）。

- 项目规则：固定文件名、只读约定、限长；桌面端通过 ``/api/project-rules``
  只读展示同一份内容；
- 用户规则：``<DATA_DIR>/user_rules.md``，跨项目个人规则；
- 待确认规则：LLM 提炼出的做法纠正先写入 ``<DATA_DIR>/rule_proposals.json``，
  绝不自动写规则文件；用户确认（桌面端按钮 / ``/rule save <id>``）后才追加
  到项目规则文件或用户规则文件。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger(__name__)

# 只允许这些固定文件名；调用方不能传路径。
PROJECT_RULE_FILES = ("AGENTS.md", "PERSONAL_AGENT.md", "CLAUDE.md")

# 单文件最多读取的字节数；展示与注入都按这个上限截断。
MAX_PROJECT_RULE_BYTES = 64 * 1024

# 用户规则文件（跨项目个人规则）与待确认规则提议的固定文件名。
USER_RULES_FILENAME = "user_rules.md"
RULE_PROPOSALS_FILENAME = "rule_proposals.json"

# 单条规则的长度上限与 scope 白名单。
MAX_RULE_TEXT_LENGTH = 500
RULE_SCOPES = ("project", "user")

_RULE_ID_PATTERN = re.compile(r"^rule_(\d+)$")


def _data_dir() -> Path:
    try:
        settings = config.get_settings()
        raw = getattr(settings, "data_dir", None)
    except Exception:  # noqa: BLE001 - 配置快照缺失时退回默认数据目录
        raw = None
    if not raw:
        raw = config.default_data_dir()
    return Path(raw)


def user_rules_path() -> Path:
    """用户规则文件路径：``<DATA_DIR>/user_rules.md``。"""
    return _data_dir() / USER_RULES_FILENAME


def proposals_path() -> Path:
    """待确认规则提议文件路径：``<DATA_DIR>/rule_proposals.json``。"""
    return _data_dir() / RULE_PROPOSALS_FILENAME


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_text_capped(path: Path) -> str:
    with path.open("rb") as stream:
        data = stream.read(MAX_PROJECT_RULE_BYTES + 1)
    return data[:MAX_PROJECT_RULE_BYTES].decode("utf-8", errors="replace")


def _write_text_atomic(path: Path, text: str) -> None:
    """UTF-8 文本原子写入：先写同目录临时文件，再替换目标。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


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


def load_user_rules() -> list[dict[str, Any]]:
    """读取 ``<DATA_DIR>/user_rules.md``；文件缺失或读取失败返回空列表。"""
    path = user_rules_path()
    try:
        if not path.is_file():
            return []
        resolved = path.resolve()
        if not resolved.is_relative_to(_data_dir().resolve()):
            return []
        return [
            {
                "name": USER_RULES_FILENAME,
                "path": str(path),
                "content": _read_text_capped(path),
            }
        ]
    except (OSError, RuntimeError) as exc:
        logger.warning("读取用户规则失败（按无规则处理）：%s", exc)
        return []


def user_rules_prompt_block(files: list[dict[str, Any]]) -> str:
    """把用户规则拼成 system prompt 段落；空列表返回空串。"""
    if not files:
        return ""
    parts = ["[用户规则]"]
    for item in files:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        parts.append(content)
    return "\n\n".join(parts) if len(parts) > 1 else ""


def all_rules_prompt_block(root: Path | str | None = None) -> str:
    """项目规则 + 用户规则合并后的 system prompt 段落（都为空时返回空串）。"""
    project_files, _ = load_project_rules(root)
    parts = [
        block
        for block in (
            rules_prompt_block(project_files),
            user_rules_prompt_block(load_user_rules()),
        )
        if block
    ]
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# 待确认规则提议与写盘
# ---------------------------------------------------------------------------
def normalize_rule_text(text: Any) -> str:
    """把规则文本压成单行并限长；空文本返回空串。"""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    return raw[:MAX_RULE_TEXT_LENGTH]


def _normalize_scope(scope: Any) -> str:
    raw = str(scope or "").strip().lower()
    return "user" if raw == "user" else "project"


def _rule_key(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _normalize_proposal(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    proposal_id = str(item.get("id") or "").strip()
    rule = normalize_rule_text(item.get("rule") or item.get("text"))
    if not proposal_id or not rule:
        return None
    return {
        "id": proposal_id,
        "rule": rule,
        "scope": _normalize_scope(item.get("scope")),
        "quote": normalize_rule_text(item.get("quote")),
        "created_at": str(item.get("created_at") or ""),
    }


def _read_proposals() -> list[dict[str, Any]]:
    path = proposals_path()
    try:
        if not path.is_file():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("读取待确认规则失败（按空处理）：%s", exc)
        return []
    items = raw.get("proposals") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    proposals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        entry = _normalize_proposal(item)
        if entry is None or entry["id"] in seen:
            continue
        seen.add(entry["id"])
        proposals.append(entry)
    return proposals


def _write_proposals(proposals: list[dict[str, Any]]) -> None:
    path = proposals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"proposals": proposals}, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def list_rule_proposals() -> list[dict[str, Any]]:
    """列出全部待确认规则提议（已保存/忽略的不会出现）。"""
    return _read_proposals()


def add_rule_proposal(
    rule: Any, scope: Any = "project", *, quote: Any = ""
) -> dict[str, Any] | None:
    """登记一条待确认规则；只写提议文件，不写任何规则文件。

    ``quote`` 为该规则出自的用户原话片段，随待确认卡片一起展示，
    让用户确认规则确实来自自己的消息。
    相同规则文本（忽略空白/大小写）已处于待确认状态时返回已有条目，
    不重复生成。
    """
    text = normalize_rule_text(rule)
    if not text:
        return None
    quote_text = normalize_rule_text(quote)
    proposals = _read_proposals()
    key = _rule_key(text)
    for item in proposals:
        if _rule_key(item.get("rule")) == key:
            return item
    max_index = 0
    for item in proposals:
        match = _RULE_ID_PATTERN.match(str(item.get("id") or ""))
        if match:
            max_index = max(max_index, int(match.group(1)))
    entry = {
        "id": f"rule_{max_index + 1:03d}",
        "rule": text,
        "scope": _normalize_scope(scope),
        "quote": quote_text,
        "created_at": _now_iso(),
    }
    proposals.append(entry)
    _write_proposals(proposals)
    return entry


def _append_rule_file(
    path: Path, rule: str, *, base: Path | None = None
) -> bool:
    """把规则作为 Markdown 列表项追加到规则文件；已存在时返回 False。"""
    if path.exists() and path.is_dir():
        raise ValueError(f"规则路径是目录：{path}")
    if base is not None:
        base_resolved = base.resolve()
        resolved = path.resolve() if path.exists() else (base_resolved / path.name).resolve()
        if resolved != base_resolved and not resolved.is_relative_to(base_resolved):
            raise ValueError(f"规则文件解析到工作区外：{path}")
    existing = ""
    if path.is_file():
        existing = path.read_text(encoding="utf-8", errors="replace")
    target_key = _rule_key(rule)
    for line in existing.splitlines():
        candidate = line.strip()
        if candidate.startswith(("-", "*")):
            candidate = candidate[1:].strip()
        if _rule_key(candidate) == target_key:
            return False
    new_text = existing
    if new_text and not new_text.endswith("\n"):
        new_text += "\n"
    new_text += f"- {rule}\n"
    _write_text_atomic(path, new_text)
    return True


def _project_rule_target(base: Path) -> Path:
    """项目规则写入目标：已有白名单文件优先，否则新建 AGENTS.md。"""
    for name in PROJECT_RULE_FILES:
        candidate = base / name
        if candidate.is_file():
            return candidate
    return base / PROJECT_RULE_FILES[0]


def save_rule(
    rule: Any, scope: Any = "project", *, root: Path | str | None = None
) -> dict[str, Any]:
    """把一条规则写入项目规则文件或用户规则文件。"""
    text = normalize_rule_text(rule)
    if not text:
        raise ValueError("规则内容不能为空")
    resolved_scope = _normalize_scope(scope)
    if resolved_scope == "user":
        path = user_rules_path()
        created = _append_rule_file(path, text)
    else:
        base_raw = root if root is not None else config.workspace_base()
        base = Path(base_raw).resolve()
        path = _project_rule_target(base)
        created = _append_rule_file(path, text, base=base)
    return {
        "rule": text,
        "scope": resolved_scope,
        "path": str(path),
        "created": created,
    }


def _find_proposal(
    proposals: list[dict[str, Any]], proposal_id: Any
) -> dict[str, Any] | None:
    target = str(proposal_id or "").strip().lower()
    if not target:
        return None
    for item in proposals:
        if str(item.get("id") or "").lower() == target:
            return item
    return None


def save_rule_proposal(
    proposal_id: Any, *, root: Path | str | None = None
) -> dict[str, Any] | None:
    """保存一条待确认规则：写入规则文件并从待确认列表移除。

    返回合并后的条目（含 ``path``）；找不到或写入失败返回 ``None``。
    """
    proposals = _read_proposals()
    target = _find_proposal(proposals, proposal_id)
    if target is None:
        return None
    try:
        saved = save_rule(target["rule"], target["scope"], root=root)
    except Exception as exc:  # noqa: BLE001 - 保存失败保留待确认项
        logger.warning("保存规则失败（保留待确认项）：%s", exc)
        return None
    remaining = [item for item in proposals if item is not target]
    _write_proposals(remaining)
    return {**target, "path": saved["path"], "created": saved["created"]}


def dismiss_rule_proposal(proposal_id: Any) -> bool:
    """忽略一条待确认规则，返回是否确实移除了条目。"""
    proposals = _read_proposals()
    target = _find_proposal(proposals, proposal_id)
    if target is None:
        return False
    _write_proposals([item for item in proposals if item is not target])
    return True
