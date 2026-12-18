"""记忆、规则、待办与早报命令。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import (
    _CHAT_USAGE,
    _HISTORY_COUNT_LIMIT,
    _MEMORY_USAGE,
    CommandContext,
    CommandOutcome,
    _error_text,
)
from .basic import _fmt_time



def cmd_memory(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/memory：记忆概览，或 add/list/forget 管理事实记忆（P0 #6）。

    子命令：
    - ``/memory``：偏好 + 各类记忆条目计数（旧行为）；
    - ``/memory add <内容>``：新增一条事实；
    - ``/memory list``：列出全部事实（id + 时间 + 正文）；
    - ``/memory forget <id>``：按 id 删除一条事实；
    - ``/memory export [文件路径]``：把全部事实导出为 Markdown 文件。
    """
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "add":
        return _memory_add(rest)
    if sub == "list":
        return _memory_list()
    if sub == "forget":
        return _memory_forget(rest)
    if sub == "export":
        return _memory_export(rest)
    if sub:
        return CommandOutcome(output=_MEMORY_USAGE)

    try:
        preferences = memory.load_preferences()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取偏好失败：{exc}")

    try:
        todos_count = len(memory.load_todos())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        todos_count = -1
    try:
        history_count = len(memory.load_history(_HISTORY_COUNT_LIMIT))
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        history_count = -1
    try:
        facts_count = len(memory.list_facts())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        facts_count = -1

    def _count(value: int) -> str:
        return str(value) if value >= 0 else "读取失败"

    lines = [
        "当前偏好：",
        f"  称呼：{preferences.get('name') or '未设置'}",
        f"  人设：{preferences.get('persona') or '未设置'}",
        f"  语气：{preferences.get('tone') or '未设置'}",
        f"  回复长度：{preferences.get('reply_length') or '未设置'}",
        f"  回复结构：{preferences.get('structure') or '未设置'}",
        "记忆条目计数：",
        f"  偏好：{len(preferences)} 项",
        f"  待办：{_count(todos_count)} 条",
        f"  历史：{_count(history_count)} 条",
        f"  事实：{_count(facts_count)} 条",
        "用 /memory list 查看事实，/memory add <内容> 新增，/memory forget <id> 删除，"
        "/memory export [文件] 导出 Markdown。",
    ]
    return CommandOutcome(output="\n".join(lines))


def rule_proposal_hint_lines() -> list[str]:
    """会话末尾的待确认规则提示行（无待确认项时返回空列表）。"""
    try:
        from agent import project_rules

        proposals = project_rules.list_rule_proposals()
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        return []
    if not proposals:
        return []
    lines = ["要不要把这条记成规则？"]
    for item in proposals:
        rule_id = str(item.get("id") or "")
        scope = "用户规则" if item.get("scope") == "user" else "项目规则"
        lines.append(
            f"- {rule_id} [{scope}] {item.get('rule') or ''}"
            f"（保存：/rule save {rule_id}）"
        )
        quote = str(item.get("quote") or "").strip()
        if quote:
            lines.append(f"  出自你的话：{quote}")
    return lines


def cmd_rule(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/rule：查看、保存或忽略待确认规则（阶段 E · F5）。"""
    from agent import project_rules

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not sub:
        try:
            proposals = project_rules.list_rule_proposals()
        except Exception as exc:  # noqa: BLE001 - 读取异常转可读提示
            return CommandOutcome(output=f"读取待确认规则失败：{_error_text(exc)}")
        if not proposals:
            return CommandOutcome(output="当前没有待确认的规则。")
        lines = ["待确认规则（保存后才会生效）："]
        for item in proposals:
            rule_id = str(item.get("id") or "")
            scope = "用户规则" if item.get("scope") == "user" else "项目规则"
            lines.append(
                f"- {rule_id} [{scope}] {item.get('rule') or ''}"
                f"（保存：/rule save {rule_id}）"
            )
            quote = str(item.get("quote") or "").strip()
            if quote:
                lines.append(f"  出自你的话：{quote}")
        return CommandOutcome(output="\n".join(lines))
    if sub == "save":
        if not rest:
            return CommandOutcome(output="用法：/rule save <id>（id 见 /rule）。")
        saved = project_rules.save_rule_proposal(rest)
        if not saved:
            return CommandOutcome(
                output=f"未找到待确认规则 {rest}（用 /rule 查看现有 id）。"
            )
        scope = "用户规则" if saved.get("scope") == "user" else "项目规则"
        quote = str(saved.get("quote") or "").strip()
        quote_line = f"\n出自你的话：{quote}" if quote else ""
        return CommandOutcome(
            output=(
                f"已保存到{scope}：{saved.get('rule') or ''}"
                f"{quote_line}\n"
                f"文件：{saved.get('path') or ''}"
            )
        )
    if sub in ("dismiss", "ignore", "drop"):
        if not rest:
            return CommandOutcome(output="用法：/rule dismiss <id>（id 见 /rule）。")
        if not project_rules.dismiss_rule_proposal(rest):
            return CommandOutcome(
                output=f"未找到待确认规则 {rest}（用 /rule 查看现有 id）。"
            )
        return CommandOutcome(output=f"已忽略规则 {rest}。")
    return CommandOutcome(
        output="用法：/rule | /rule save <id> | /rule dismiss <id>"
    )


def _memory_add(text: str) -> CommandOutcome:
    """/memory add <内容>：新增一条事实记忆。"""
    from agent import memory

    if not text.strip():
        return CommandOutcome(output="用法：/memory add <内容>（内容不能为空）。")
    try:
        entry = memory.add_fact(text)
    except ValueError as exc:
        return CommandOutcome(output=f"新增事实失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"新增事实失败：{_error_text(exc)}")
    return CommandOutcome(
        output=(
            f"已记住（{entry.get('id')}）：{entry.get('text')}\n"
            f"时间：{_fmt_time(entry.get('created_at'))}"
        )
    )


def _memory_list() -> CommandOutcome:
    """/memory list：列出全部事实条目。"""
    from agent import memory

    try:
        facts = memory.list_facts()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取事实失败：{_error_text(exc)}")
    if not facts:
        return CommandOutcome(
            output="当前没有事实记忆条目。用 /memory add <内容> 新增。"
        )
    lines = [f"事实记忆（{len(facts)} 条）："]
    for item in facts:
        lines.append(
            f"  {item.get('id')}  [{_fmt_time(item.get('created_at'))}]  {item.get('text')}"
        )
    return CommandOutcome(output="\n".join(lines))


def _memory_forget(fact_id: str) -> CommandOutcome:
    """/memory forget <id>：按 id 删除一条事实。"""
    from agent import memory

    target = (fact_id or "").strip()
    if not target:
        return CommandOutcome(output="用法：/memory forget <id>（id 见 /memory list）。")
    try:
        removed = memory.forget_fact(target)
    except Exception as exc:  # noqa: BLE001 - 删除失败转可读提示
        return CommandOutcome(output=f"删除事实失败：{_error_text(exc)}")
    if not removed:
        return CommandOutcome(
            output=f"未找到事实 {target}（用 /memory list 查看现有 id）。"
        )
    return CommandOutcome(output=f"已忘记：{target}")


def _facts_markdown(facts: list[dict[str, Any]], *, exported_at: str) -> str:
    """把事实列表渲染为 Markdown 文本（/memory export 用）。"""
    lines = [
        "# 记忆事实导出",
        "",
        f"- 导出时间：{exported_at}",
        f"- 事实条数：{len(facts)}",
        "",
        "## 事实列表",
        "",
    ]
    if not facts:
        lines.append("（暂无事实记忆）")
        return "\n".join(lines) + "\n"
    for item in facts:
        fact_id = str(item.get("id") or "")
        text = " ".join(str(item.get("text") or "").splitlines()).strip()
        created = _fmt_time(item.get("created_at"))
        source = str(item.get("source") or "user")
        inferred = "是" if item.get("inferred") else "否"
        lines.append(
            f"- **{fact_id}**（{created}，来源：{source}，推断：{inferred}）：{text}"
        )
    return "\n".join(lines) + "\n"


def _memory_export(target: str) -> CommandOutcome:
    """/memory export [文件路径]：把全部事实导出为 Markdown 文件。"""
    from datetime import datetime

    from agent import memory

    try:
        facts = memory.list_facts()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取事实失败：{_error_text(exc)}")

    raw = (target or "").strip().strip('"').strip("'")
    if raw:
        path = Path(raw).expanduser()
    else:
        path = Path(memory.data_dir()) / "memory-export.md"
    if path.exists() and path.is_dir():
        path = path / "memory-export.md"

    exported_at = datetime.now().isoformat(timespec="seconds")
    content = _facts_markdown(facts, exported_at=exported_at)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return CommandOutcome(output=f"导出事实失败：{_error_text(exc)}")
    return CommandOutcome(
        output=f"已导出 {len(facts)} 条事实到：{path}"
    )


def cmd_todos(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/todos：列出待办条目（id、内容、状态）。"""
    from agent import memory

    try:
        todos = memory.load_todos()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取待办失败：{exc}")

    if not todos:
        return CommandOutcome(output="当前没有待办条目。")

    pending = sum(1 for item in todos if item.get("status") == "pending")
    done = len(todos) - pending
    lines = [f"待办（{len(todos)} 条：待完成 {pending}，已完成 {done}）："]
    for item in todos:
        todo_id = str(item.get("id") or "?")
        text = str(item.get("text") or "").strip()
        status = str(item.get("status") or "unknown")
        lines.append(f"  {todo_id}  [{status}]  {text}")
    return CommandOutcome(output="\n".join(lines))


def cmd_briefing(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/briefing：生成早报（纯汇总，不调用模型）。

    参数：args 可选，第一个词为日期 ``YYYY-MM-DD``（默认今天），
          例如 ``/briefing 2026-12-14``。
    输出为纯文本，不含任何 ANSI 控制码，非 TTY 也能直接展示。
    """
    from tools.briefing_tools import daily_briefing

    date_text = (args or "").strip().split(None, 1)[0] if (args or "").strip() else ""
    params: dict[str, Any] = {"date": date_text} if date_text else {}
    try:
        result = daily_briefing(params)
    except Exception as exc:  # noqa: BLE001 - 汇总异常转可读提示
        return CommandOutcome(output=f"生成早报失败：{_error_text(exc)}")

    if not result.get("ok"):
        return CommandOutcome(
            output=f"生成早报失败：{result.get('message') or '未知错误'}"
        )
    data = result.get("data") or {}
    text = data.get("text") or result.get("message") or ""
    return CommandOutcome(output=str(text))


# ---------------------------------------------------------------------------
# D6 审批中心：查看 / 批准 / 拒绝 / 清理
#
# 数据来源优先级：本进程内的 daemon ApprovalRegistry → DATA_DIR/approvals.json
# → 空列表。daemon 模块只在函数内延迟导入，避免 registry/commands 循环导入。
# ---------------------------------------------------------------------------
