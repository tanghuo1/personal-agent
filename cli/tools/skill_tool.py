"""``load_skill`` 工具：按名载入一个技能（``skills/<name>/SKILL.md``）的完整说明。

语义（W1 自动加载）：技能列表已在系统提示的 ``[可用技能]`` 段里给出（名称 +
一行描述）；当任务匹配某个技能的描述时，模型自行调用本工具取回该技能的完整
正文，工具结果以 ``role: "tool"`` 消息回传给模型，模型据此继续本轮回答。
因此不需要 CLI 侧把技能一次性注入到系统提示里。

返回统一结构：``{"ok": bool, "data": {...}, "message": str}``。
- 成功：``data`` 含 ``name`` / ``description`` / ``source`` / ``body``；
- 失败：``message`` 说明原因，并列出当前可用技能名，便于模型改选或放弃。

本模块不做终端 I/O，技能扫描全部委托给 :mod:`agent.skills`。
"""
from __future__ import annotations

from typing import Any

from agent.skills import get_skill, scan_skills

from . import fail, ok

__all__ = ["load_skill", "available_skill_names"]


def available_skill_names() -> list[str]:
    """当前可用技能名列表（扫描失败时返回空列表，不抛异常）。"""
    try:
        return scan_skills().names()
    except Exception:  # noqa: BLE001 - 技能是增强项，扫描异常不影响工具返回
        return []


def _available_hint() -> str:
    """失败时提示可用技能名。"""
    names = available_skill_names()
    if not names:
        return "当前没有可用技能（skills/<名称>/SKILL.md 未配置）。"
    return f"可用技能：{', '.join(names)}。"


def load_skill(params: dict) -> dict[str, Any]:
    """载入一个技能的完整正文。

    参数：params 为 ``{"name": str}``。
    返回：成功 ``ok({"name", "description", "source", "body"}, message)``；
          技能不存在或名字不合法时 ``fail(...)``，message 里列出可用技能名。
    """
    if not isinstance(params, dict):
        return fail("params 必须是 dict 类型")

    raw = params.get("name")
    if not isinstance(raw, str) or not raw.strip():
        return fail(f"缺少技能名参数 name（字符串）。{_available_hint()}")

    name = raw.strip()
    try:
        skill = get_skill(name)
    except Exception as exc:  # noqa: BLE001 - 工具层不抛异常给内核
        return fail(f"载入技能 {name} 失败：{exc}")

    if skill is None:
        return fail(f"技能 {name} 不存在。{_available_hint()}")

    body = str(skill.get("body") or "")
    if not body.strip():
        return fail(f"技能 {name} 的正文为空，无法载入。{_available_hint()}")

    return ok(
        {
            "name": skill.get("name", name),
            "description": skill.get("description", ""),
            "source": skill.get("source", ""),
            "body": body,
        },
        f"已载入技能 {skill.get('name', name)}，请按正文中的步骤继续。",
    )