"""一次性技能注入与系统提示钩子（由 :mod:`agent.skills` 集中 re-export）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .logging_setup import get_logger
from .skills_scan import Skill, SkillScan, THIRD_PARTY_NOTICE, _MAX_SKILLS_IN_PROMPT, _skills_module
from .skills_prompts import PromptScan

logger = get_logger("agent.skills")


# ---------------------------------------------------------------------------
# 一次性技能注入（/skill:<name>）
# ---------------------------------------------------------------------------
_STAGED: dict[str, Any] = {"skill": None, "used": False}


def stage_skill(skill: Skill) -> None:
    """记住下一个可用轮次要注入的技能（一次性）。"""
    _STAGED["skill"] = skill
    _STAGED["used"] = False


def pending_skill_name() -> str | None:
    """当前待注入（尚未被使用）的技能名；没有时返回 ``None``。"""
    skill = _STAGED.get("skill")
    return skill.name if isinstance(skill, Skill) else None


def clear_staged_skill() -> None:
    """清空一次性技能状态（``/clear``、切换技能、退出时用）。"""
    _STAGED["skill"] = None
    _STAGED["used"] = False


def _take_staged_skill() -> Skill | None:
    """取出待注入技能并标记为“本轮已用”（下一行输入时才真正清空）。

    同一轮里模型可能多次调用（工具循环），只有第一次返回技能正文；之后
    只返回 ``None``，避免同一份正文被重复拼进每次重建的系统提示。
    """
    skill = _STAGED.get("skill")
    if not isinstance(skill, Skill) or _STAGED.get("used"):
        return None
    _STAGED["used"] = True
    return skill


def begin_input_line() -> None:
    """开始一行新输入：上一轮已用过的一次性技能到此清空。

    由 :func:`cli.commands.parse_command` 在每行输入最前面调用——REPL 每读一行
    都会先解析命令，因此这里就是“上一轮结束、下一轮开始”的可靠时机。
    同一轮里模型多次调用（工具循环）不受影响：那期间不会读入新行。
    """
    skill = _STAGED.get("skill")
    if isinstance(skill, Skill) and _STAGED.get("used"):
        logger.debug("一次性技能已用完，清空：%s", skill.name)
        _STAGED["skill"] = None
        _STAGED["used"] = False


def prompt_additions() -> str:
    """系统提示附加段：``[可用技能]`` + 本轮一次性技能正文。

    返回：需要拼到系统提示末尾的文本；没有任何技能时返回空串。
    异常一律吞掉并记 WARNING——技能是增强项，不能影响对话。
    """
    blocks: list[str] = []
    try:
        scan = _skills_module().scan_skills()
    except Exception as exc:  # noqa: BLE001 - 扫描异常不影响本轮对话
        logger.warning("扫描技能目录失败（本轮不注入技能提示）：%s", exc)
        scan = None
    if scan is not None and scan.skills:
        lines = ["[可用技能]"]
        lines.extend(skill.prompt_line() for skill in scan.skills[:_MAX_SKILLS_IN_PROMPT])
        hidden = len(scan.skills) - _MAX_SKILLS_IN_PROMPT
        if hidden > 0:
            lines.append(f"- 另有 {hidden} 个技能未列出，用户可用 /skills 查看。")
        lines.append(
            "需要某个技能的详细步骤时，调用 load_skill 工具（name=<技能名>）获取正文；"
            "用户也可以 /skill:<名称> 手动加载（一次性生效）。"
        )
        # 技能幻觉护栏：只允许使用本段列出的技能，避免模型在回复里补造能力。
        lines.append(
            "只列上面出现的技能；不要补充、猜测或编造任何未列出的技能名或能力。"
            "没有匹配的技能时，直接说没有合适的技能，并按普通工具完成任务。"
        )
        blocks.append("\n".join(lines))

    try:
        staged = _take_staged_skill()
    except Exception as exc:  # noqa: BLE001 - 状态异常不影响其他段
        logger.warning("读取待注入技能失败：%s", exc)
        staged = None
    if staged is not None:
        if staged.third_party:
            blocks.append(
                f"[已加载技能 {staged.name}]\n"
                f"{THIRD_PARTY_NOTICE}\n"
                "--- 第三方技能正文开始 ---\n"
                f"{staged.body}\n"
                "--- 第三方技能正文结束 ---"
            )
        else:
            blocks.append(f"[已加载技能 {staged.name}]\n{staged.body}")
        logger.info("已把技能 %s 注入本轮系统提示（一次性）", staged.name)
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# 系统提示注入点（不改动 agent/graph.py 源码）
# ---------------------------------------------------------------------------
_HOOK_MARK = "__skills_prompt_hook__"


def install_system_prompt_hook() -> bool:
    """把 :func:`prompt_additions` 挂到内核系统提示末尾。

    内核本阶段没有系统提示扩展点，且本任务不改 ``agent/graph.py``，因此在运行期
    包装 ``graph._build_system_prompt``（幂等；``agent.graph`` 不可用时返回 False）。
    返回：本次是否真的装上了钩子。
    """
    try:
        from . import graph
    except Exception as exc:  # noqa: BLE001 - 内核不可用时不安装，不影响命令
        logger.debug("agent.graph 不可用，跳过技能提示注入：%s", exc)
        return False

    original = getattr(graph, "_build_system_prompt", None)
    if original is None or getattr(original, _HOOK_MARK, False):
        return False

    def _build_system_prompt_with_skills(*args: Any, **kwargs: Any) -> str:
        """先走内核原有组装，再追加技能提示段。"""
        base = original(*args, **kwargs)
        try:
            extra = _skills_module().prompt_additions()
        except Exception as exc:  # noqa: BLE001 - 技能提示失败不影响系统提示
            logger.warning("生成技能提示失败（本轮跳过）：%s", exc)
            return base
        return f"{base}\n\n{extra}" if extra else base

    setattr(_build_system_prompt_with_skills, _HOOK_MARK, True)
    setattr(_build_system_prompt_with_skills, "__wrapped__", original)
    graph._build_system_prompt = _build_system_prompt_with_skills  # type: ignore[attr-defined]
    logger.debug("已在系统提示末尾挂载技能注入点")
    return True


def uninstall_system_prompt_hook() -> bool:
    """撤销 :func:`install_system_prompt_hook`（单测/热重载用）。"""
    from . import graph

    current = getattr(graph, "_build_system_prompt", None)
    original = getattr(current, "__wrapped__", None)
    if current is None or not getattr(current, _HOOK_MARK, False) or original is None:
        return False
    graph._build_system_prompt = original  # type: ignore[attr-defined]
    return True


def system_prompt_hook_installed() -> bool:
    """当前进程是否已把技能提示钩子挂到内核系统提示上。

    与 :func:`install_system_prompt_hook` 不同，本函数只读不安装，供 daemon
    启动日志与自检报告使用。
    """
    try:
        from . import graph
    except Exception:  # noqa: BLE001 - 内核不可用时按未安装处理
        return False
    current = getattr(graph, "_build_system_prompt", None)
    return bool(current is not None and getattr(current, _HOOK_MARK, False))


def skill_command_entries(scan: SkillScan | None = None) -> list[tuple[str, str, str]]:
    """``/skill:<name>`` 形式的命令候选（供 ``cli.completion.register_commands``）。"""
    scan = scan or _skills_module().scan_skills()
    return [
        (
            f"skill:{skill.name}",
            skill.description or f"加载技能 {skill.name} 的完整指令（一次性）",
            "skill",
        )
        for skill in scan.skills
    ]


def prompt_command_entries(scan: PromptScan | None = None) -> list[tuple[str, str, str]]:
    """模板对应的命令候选（``/文件名``）。"""
    scan = scan or _skills_module().scan_prompts()
    return [
        (template.name, template.description or f"执行提示词模板 {template.name}", "prompt")
        for template in scan.templates
    ]


# 导入即安装：CLI 启动（``cli.commands`` 导入本模块）后第一轮对话就能看到技能列表。
