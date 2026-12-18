"""技能与提示词模板命令（含一次性技能/模板分发）。"""

from __future__ import annotations

import sys
from typing import Any

from . import base as _base
from .base import (
    SKILLS_UNAVAILABLE_MESSAGE,
    SKILL_COMMAND_PREFIX,
    CommandContext,
    CommandOutcome,
    _error_text,
    logger,
    skills,
)


def _sync_completion_entries() -> list[str]:
    """调用包级 ``sync_completion_entries``，兼容对其的测试 patch。"""
    pkg = sys.modules.get("cli.commands")
    fn = getattr(pkg, "sync_completion_entries", None) if pkg is not None else None
    if fn is None:
        fn = _base.sync_completion_entries
    return fn()


def _call_run_kernel_turn(ctx: CommandContext, text: str) -> tuple[str, bool]:
    """调用包级 ``_run_kernel_turn``，兼容测试对其的 patch。"""
    pkg = sys.modules.get("cli.commands")
    fn = getattr(pkg, "_run_kernel_turn", None) if pkg is not None else None
    if fn is None:
        fn = _base._run_kernel_turn
    return fn(ctx, text)


def cmd_skills(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/skills：列出可用技能（项目 skills/ 优先，其次用户目录）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_skills()
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描技能失败：{_error_text(exc)}")

    _sync_completion_entries()

    if not scan.skills:
        lines = [
            "当前没有可用技能。",
            f"放置方式：{skills.project_skills_dir()}\\<名称>\\SKILL.md"
            f"（用户目录：{skills.user_skills_dir()}）",
            "安装：/skill install <本地文件夹 | https://github.com/owner/repo[/tree/ref/path]>",
        ]
    else:
        lines = [f"可用技能（{len(scan.skills)} 个）："]
        width = max(len(skill.name) for skill in scan.skills)
        for skill in scan.skills:
            lines.append(
                f"  {skill.name:<{width}}  [{skill.source_label}]"
                f"{f'  来源：{skill.origin_label}' if skill.origin_label else ''}  "
                f"{skill.description or '（无描述）'}"
            )
        lines.append("用 /skill:<名称> 载入该技能完整指令（一次性，本轮生效）。")
        lines.append("安装/移除：/skill install <本地文件夹|GitHub链接> | /skill remove <名称>")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


_SKILL_USAGE = (
    "用法：/skill install <本地文件夹 | https://github.com/owner/repo[/tree/ref/path]>"
    " | /skill install --confirm <token> | /skill remove <名称>"
)


def cmd_skill(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """F4 ``/skill``：安装（本地/GitHub）与移除技能；安装必须先预览并确认。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    text = str(args or "").strip()
    if not text:
        return CommandOutcome(output=_SKILL_USAGE)
    parts = text.split(None, 1)
    sub = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub in {"list", "ls"}:
        return cmd_skills(ctx, "")
    if sub in {"install", "add"}:
        return _skill_install(ctx, rest)
    if sub in {"remove", "uninstall", "rm", "delete"}:
        if not rest:
            return CommandOutcome(output="用法：/skill remove <名称>")
        name = rest.split()[0]
        try:
            result = skills.remove_installed_skill(name)
        except getattr(skills, "SkillInstallError", ValueError) as exc:
            return CommandOutcome(output=f"移除失败：{getattr(exc, 'message', str(exc))}")
        except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
            return CommandOutcome(output=f"移除失败：{_error_text(exc)}")
        _sync_completion_entries()
        return CommandOutcome(output=f"已移除技能 {result['removed']}（{result['path']}）。")
    return CommandOutcome(output=_SKILL_USAGE)


def _skill_install(ctx: CommandContext, rest: str) -> CommandOutcome:
    """``/skill install``：预览 → 用户确认（任何权限模式都要确认）→ 原子落盘。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    tokens = rest.split()
    if len(tokens) >= 2 and tokens[0].lower() in {"--confirm", "-c", "confirm"}:
        return _skill_install_confirm(tokens[1])
    source = rest.strip().strip("\"'")
    if not source:
        return CommandOutcome(output=_SKILL_USAGE)
    try:
        plan = skills.prepare_skill_install(source)
    except getattr(skills, "SkillInstallError", ValueError) as exc:
        return CommandOutcome(output=f"安装被拒绝：{getattr(exc, 'message', str(exc))}")
    except Exception as exc:  # noqa: BLE001 - 读取/下载异常转可读提示
        return CommandOutcome(output=f"安装预览失败：{_error_text(exc)}")
    preview = skills.format_skill_install_preview(plan)
    confirm_hint = f"/skill install --confirm {plan.token}"
    if getattr(ctx, "surface", "cli") != "cli":
        return CommandOutcome(
            output=f"{preview}\n确认安装请执行：{confirm_hint}（桌面端可用技能页确认按钮）。"
        )
    try:
        # 交互终端下先展示完整预览再询问；非 TTY 由返回的输出统一展示。
        import sys

        if getattr(sys.stdin, "isatty", lambda: False)():
            print(preview)
        answer = input("确认安装该技能？[y/N] ")
    except (EOFError, OSError, RuntimeError):
        return CommandOutcome(
            output=f"{preview}\n未确认，未写入任何文件。确认安装请执行：{confirm_hint}"
        )
    if answer.strip().lower() in {"y", "yes", "是", "确认", "确定"}:
        outcome = _skill_install_confirm(plan.token)
        return CommandOutcome(output=f"{preview}\n{outcome.output}")
    try:
        skills.cancel_skill_install(plan.token)
    except Exception:  # noqa: BLE001 - 取消失败不影响提示
        pass
    return CommandOutcome(output=f"{preview}\n已取消，未安装。")


def _skill_install_confirm(token: str) -> CommandOutcome:
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        result = skills.confirm_skill_install(token)
    except getattr(skills, "SkillInstallError", ValueError) as exc:
        return CommandOutcome(output=f"安装失败：{getattr(exc, 'message', str(exc))}")
    except Exception as exc:  # noqa: BLE001 - 写入异常转可读提示
        return CommandOutcome(output=f"安装失败：{_error_text(exc)}")
    _sync_completion_entries()
    lines = [
        f"已安装技能 {result['name']} 到 {result['path']}。",
        f"来源与校验信息已写入 {result['path']}\\.source.json。",
    ]
    if result.get("overwritten"):
        lines.insert(0, f"已覆盖同名技能 {result['name']}。")
    return CommandOutcome(output="\n".join(lines))


def _builtin_command_names() -> set[str]:
    """返回内置命令名集合。

    必须运行时求值：``_HANDLERS`` 定义在本文件下方，模块导入时还不存在。
    """
    from . import _HANDLERS

    return set(_HANDLERS)


def cmd_prompts(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/prompts：列出提示词模板（``prompts/*.md`` → ``/文件名``）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_prompts(reserved_names=_builtin_command_names())
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描提示词模板失败：{_error_text(exc)}")

    _sync_completion_entries()

    if not scan.templates:
        lines = [
            "当前没有提示词模板。",
            f"放置方式：{skills.project_prompts_dir()}\\<名称>.md"
            f"（用户目录：{skills.user_prompts_dir()}）",
        ]
    else:
        lines = [f"提示词模板（{len(scan.templates)} 个）："]
        width = max(len(template.name) for template in scan.templates)
        for template in scan.templates:
            description = template.description or "（无描述）"
            if template.conflicts_with_builtin:
                lines.append(
                    f"  /{template.name:<{width}}  [{template.source_label}]  "
                    f"✗ 与内置命令同名，不会生效  {description}"
                )
            else:
                lines.append(
                    f"  /{template.name:<{width}}  [{template.source_label}]  "
                    f"{description}"
                )
        lines.append("用法：/<模板名> <参数>（模板中的 $ARGUMENTS 替换为参数；无占位符时追加到末尾）。")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


# ---------------------------------------------------------------------------
# MCP 面板与 MCP prompt 命令（MASTER-PLAN 4.3 / 6.3）
# ---------------------------------------------------------------------------


def _dispatch_skill(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """``/skill:<名称>``：把该技能正文安排到下一轮系统提示（一次性）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    skill_name = name[len(SKILL_COMMAND_PREFIX) :].strip()
    if not skill_name:
        return CommandOutcome(output="用法：/skill:<名称>（名称见 /skills）")
    try:
        skill = skills.find_skill(skill_name)
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"读取技能失败：{_error_text(exc)}")
    if skill is None:
        return CommandOutcome(
            output=f"未找到技能 {skill_name}。用 /skills 查看已有技能。"
        )
    try:
        skills.stage_skill(skill)
    except Exception as exc:  # noqa: BLE001 - 注入异常转可读提示
        return CommandOutcome(output=f"加载技能失败：{_error_text(exc)}")
    _sync_completion_entries()
    logger.info("已安排技能注入：%s（%s）", skill.name, skill.path)
    lines = [
        f"已加载技能 {skill.name}（{skill.source_label}：{skill.path}）。",
        "该技能正文会附在本轮系统提示末尾，本轮结束后自动清空。",
    ]
    if skill.description:
        lines.insert(1, f"描述：{skill.description}")
    if getattr(skill, "origin_label", ""):
        lines.insert(1, f"来源：{skill.origin_label}")
    return CommandOutcome(output="\n".join(lines))


def _dispatch_prompt(template: Any, args: str, ctx: CommandContext) -> CommandOutcome:
    """模板命令（``/<文件名>``）：渲染模板并作为本轮用户输入送内核。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        text = skills.render_prompt(template, args)
    except Exception as exc:  # noqa: BLE001 - 渲染异常转可读提示
        return CommandOutcome(output=f"渲染模板 {template.name} 失败：{_error_text(exc)}")
    if not text.strip():
        return CommandOutcome(
            output=f"模板 {template.name} 渲染后为空，未发送。用法：/{template.name} <参数>"
        )

    _sync_completion_entries()
    reply, ok = _call_run_kernel_turn(ctx, text)
    if not ok:
        return CommandOutcome(output=reply)
    return CommandOutcome(output=reply)
