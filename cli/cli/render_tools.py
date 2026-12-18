"""render.py 的工具行、编辑器、启动页与欢迎面板（从主模块拆出）。

由 :mod:`render` 导入并 re-export；保留对 ``cli.render`` 上可 patch 属性的动态查找。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Sequence

from . import theme
from ._module_ref import delegated
from .render import (
    ASSISTANT_NAME,
    EDITOR_FRAME_LEFT_INSET,
    SPLASH_TAGLINE,
    Style,
    _HEADER_BOX,
    _NARROW_WIDTH,
    _SPLASH_LOGO,
    _pad,
    _text_width,
    _truncate,
    box_enabled,
    use_rich,
)
from .render_messages import working_label

terminal_width = delegated("cli.render", "terminal_width")


# ---------------------------------------------------------------------------
# 工具调用与结果摘要（规格 3.4）
# ---------------------------------------------------------------------------
def _shorten(text: str, limit: int = 60) -> str:
    """把长文本截断到指定长度，超出部分用省略号标注。"""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


def _summarize_summarize_items(data: dict[str, Any]) -> str:
    """summarize_items：展示主题、条目数、待跟进与后续动作等业务字段。"""
    topic = str(data.get("topic") or "").strip()
    count = data.get("count")
    follow_ups = data.get("follow_ups")
    actions = data.get("actions")
    parts = []
    if topic:
        parts.append(f"主题：{_shorten(topic)}")
    if isinstance(count, int):
        parts.append(f"条目数：{count}")
    if isinstance(follow_ups, list) and follow_ups:
        parts.append(f"待跟进：{_shorten(str(follow_ups[0]))}")
    if isinstance(actions, list) and actions:
        parts.append(f"后续动作：{len(actions)} 项")
    return "；".join(parts)


def _summarize_todo_entry(data: dict[str, Any]) -> str:
    """add_todo / complete_todo：展示待办条目关键字段。"""
    parts = []
    todo_id = str(data.get("id") or "").strip()
    text = str(data.get("text") or "").strip()
    status = str(data.get("status") or "").strip()
    if todo_id:
        parts.append(todo_id)
    if text:
        parts.append(_shorten(text))
    if status:
        parts.append(status)
    return " ".join(parts)


def _summarize_list_todos(data: dict[str, Any]) -> str:
    """list_todos：展示待办条数。"""
    todos = data.get("todos")
    count = data.get("count")
    if isinstance(count, int):
        return f"共 {count} 条待办"
    if isinstance(todos, list):
        return f"共 {len(todos)} 条待办"
    return ""


def _summarize_read_text_file(data: dict[str, Any]) -> str:
    """read_text_file：展示路径与字符数。"""
    parts = []
    path = str(data.get("path") or "").strip()
    total = data.get("total_chars")
    if path:
        parts.append(path)
    if isinstance(total, int):
        parts.append(f"{total} 字符")
    if data.get("truncated"):
        parts.append("已截断")
    return "，".join(parts)


# 工具名 → 业务摘要提取函数
_TOOL_SUMMARIZERS = {
    "summarize_items": _summarize_summarize_items,
    "list_todos": _summarize_list_todos,
    "add_todo": _summarize_todo_entry,
    "complete_todo": _summarize_todo_entry,
    "read_text_file": _summarize_read_text_file,
}


def _tool_line(text: str, token: str, bg: str, st: Style, width: int) -> str:
    """工具行公共包装：次要色单行 + 状态底色（v3 6.3）。

    不画气泡、不加标题头；关闭颜色时不输出背景 ANSI。
    """
    body = _pad(_truncate(text, width), width)
    return st.block(body, token, bg)


def tool_call_line(
    name: str,
    style: Style | None = None,
    *,
    width: int | None = None,
) -> str:
    """工具调用前的提示行（v3 6.3）：只显示工具名，不展示参数原文。

    次要色单行，底色 ``tool_pending_bg``；不做对话气泡。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    return _tool_line(f"⏳ 调用工具：{name}", "muted", "tool_pending_bg", st, w)


def tool_result_line(
    name: str,
    result: dict[str, Any],
    style: Style | None = None,
    *,
    width: int | None = None,
) -> str:
    """工具完成后的业务摘要行（v3 6.3；默认不暴露原始 JSON）。

    成功行 ``tool_success_bg``、失败行 ``tool_error_bg``；均为次要色单行。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    ok = bool(result.get("ok"))
    message = str(result.get("message") or "").strip()
    data = result.get("data")
    data = data if isinstance(data, dict) else {}

    summary = ""
    summarizer = _TOOL_SUMMARIZERS.get(name)
    if summarizer is not None:
        summary = summarizer(data).strip()
    if not summary:
        # 未知工具：只回退到 message，不整体倾倒 data。
        summary = message

    if not ok:
        detail = message or "执行失败"
        return _tool_line(f"✗ 工具 {name} 失败：{detail}", "error", "tool_error_bg", st, w)
    text = f"✓ 工具 {name}{'：' + summary if summary else ''}"
    return _tool_line(text, "muted", "tool_success_bg", st, w)


def render_editor(
    placeholder: str = "",
    working: bool = False,
    *,
    width: int | None = None,
    style: Style | None = None,
    frame: int = 0,
) -> str:
    """输入框静态圆角边框（v3 8.1）：返回整块字符串，由调用方打印。

    结构::

        ╭─ ⠋ working ────────────╮
        │ > placeholder          │
        ╰───────────────────────╯

    - 圆角框字符 ``╭ ╮ ╰ ╯ ─``，边框 accent；
    - 左缩进 ``EDITOR_FRAME_LEFT_INSET``（2 列）；
    - 提示符 ``> `` accent；空输入显示 ``placeholder``（dim）；
    - ``working=True`` 时上边框标题位显示 spinner 文案。

    非 TTY / 不允许画边框时退化为裸 ``> placeholder`` 文本（不画框）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(12, int(width))
    warm = " " * EDITOR_FRAME_LEFT_INSET
    hint = _truncate(str(placeholder or ""), max(4, w - len(warm) - 4))
    if not box_enabled():
        return f"{warm}> {hint}" if hint else f"{warm}> "

    box = _HEADER_BOX
    outer = max(16, w - EDITOR_FRAME_LEFT_INSET)
    inner = outer - 2
    title = working_label(frame) if working else ""
    if title:
        head = f"{box['h']} {title} "
        top = (
            st.accent(box["tl"] + head)
            + st.accent(box["h"] * max(0, inner - _text_width(head)) + box["tr"])
        )
    else:
        top = st.accent(box["tl"] + box["h"] * inner + box["tr"])

    content_width = max(1, inner - 4)
    prompt = st.accent("> ")
    body = st.faint(_pad(_truncate(hint, content_width), content_width))
    middle = st.accent(box["v"] + " ") + prompt + body + st.accent(" " + box["v"])
    bottom = st.accent(box["bl"] + box["h"] * inner + box["br"])
    return "\n".join(warm + line for line in (top, middle, bottom))


def tool_debug_json(result: dict[str, Any]) -> str:
    """调试开关开启时输出工具原始 JSON。"""
    try:
        return json.dumps(result, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):  # 极端情况：结果不可序列化
        return repr(result)


# ---------------------------------------------------------------------------
# 回复文本
# ---------------------------------------------------------------------------
def reply_line(text: str, style: Style | None = None) -> str:
    """格式化助理回复（一次性模式）：去掉首尾空白并统一前缀。"""
    st = style or Style()
    body = str(text or "").strip()
    if not body:
        return ""
    return st.bold(f"助理：{body}")


def error_line(text: str, style: Style | None = None) -> str:
    """格式化错误提示行。"""
    st = style or Style()
    return st.red(str(text or "").strip())


# ---------------------------------------------------------------------------
# F2 启动品牌页（splash，旧版接口，保留兼容）
# ---------------------------------------------------------------------------
def render_splash(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    command_names: list[str] | tuple[str, ...] | None = None,
    style: Style | None = None,
) -> str:
    """生成交互模式启动页（Spec v3 4.2，兼容保留）。

    内容：ASCII logo、标语、关键信息行（模型/目录/待办）、命令速览；
    终端过窄时精简为两行。不包含任何 Key 或网关鉴权信息。

    v4 阶段 IV-UI 起 REPL 首屏改用 :func:`render_title_row` + :func:`render_hero`，
    本函数保留给旧脚本与回归用例。
    """
    st = style or Style()
    model_text = model or "未配置"
    pending = max(0, int(pending_todos))
    names = list(command_names or [])
    width = terminal_width()

    if width < _NARROW_WIDTH:
        # 过窄终端：精简为两行，避免折行错乱。
        line1 = st.bold(f"🤖 {ASSISTANT_NAME}") + st.dim(
            f" · 模型: {model_text} · 待办: {pending}"
        )
        hint = "/help 查看命令" if names else "输入内容开始对话"
        line2 = st.dim(f"{SPLASH_TAGLINE} · {hint}")
        return f"{line1}\n{line2}"

    lines = [st.accent(line) for line in _SPLASH_LOGO]
    lines.append(st.bold(f"  {ASSISTANT_NAME}"))
    lines.append(st.dim(f"  {SPLASH_TAGLINE}"))
    lines.append(st.dim(f"  模型: {model_text} · 目录: {cwd} · 待办: {pending}"))
    if names:
        quick = "  ".join(f"/{name}" for name in names)
        lines.append(st.dim(f"  命令速览: {quick}"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# F3 欢迎与命令面板（旧版接口，保留兼容）
# ---------------------------------------------------------------------------
def _welcome_plain(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: Sequence[tuple[str, str]],
    notice: str | None,
    style: Style,
) -> str:
    """纯文本欢迎面板（Rich 不可用 / NO_COLOR / 非 TTY 时使用）。"""
    sep = "-" * 40
    lines = [style.bold("会话状态"), style.dim(sep)]
    lines.append(f"  模型：{model or '未配置'}")
    lines.append(f"  目录：{cwd}")
    lines.append(f"  待办：{max(0, int(pending_todos))} 项待完成")
    lines.append(f"  轮次：{max(0, int(turns))}")
    if notice:
        lines.append(style.yellow(f"  提示：{notice}"))
    lines.append(style.bold("命令（输入 /help 查看全部）"))
    lines.append(style.dim(sep))
    for name, description in commands:
        lines.append(f"  /{name:<7} {description}")
    return "\n".join(lines)


def _welcome_rich(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: Sequence[tuple[str, str]],
    notice: str | None,
) -> str:
    """Rich 面板：会话状态表 + 命令表，统一包在一个 Panel 内。"""
    # 局部导入：仅在实际启用 Rich 时加载，避免模块级未绑定符号。
    from rich.console import Console, Group  # pyright: ignore[reportMissingImports]
    from rich.panel import Panel  # pyright: ignore[reportMissingImports]
    from rich.table import Table  # pyright: ignore[reportMissingImports]
    from rich.text import Text  # pyright: ignore[reportMissingImports]

    status = Table.grid(padding=(0, 2))
    status.add_column(style=theme.rich_style("muted"), no_wrap=True)
    status.add_column(style=theme.rich_style("text"))
    status.add_row("模型", model or "未配置")
    status.add_row("目录", str(cwd))
    status.add_row("待办", f"{max(0, int(pending_todos))} 项待完成")
    status.add_row("轮次", str(max(0, int(turns))))

    table = Table(title="命令（/help 查看全部）", title_justify="left", show_edge=False, box=None)
    table.add_column("命令", style=theme.rich_style("accent"), no_wrap=True)
    table.add_column("用途", style=theme.rich_style("text"))
    for name, description in commands:
        table.add_row(f"/{name}", description)

    body: list[Any] = [
        Text("会话状态", style=theme.rich_style("text", bold=True)),
        status,
    ]
    if notice:
        body.append(Text(f"提示：{notice}", style=theme.rich_style("warning")))
    body.append(Text(""))
    body.append(table)

    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=True,
        width=terminal_width(),
        highlight=False,
    )
    console.print(
        Panel(
            Group(*body),
            title=ASSISTANT_NAME,
            border_style=theme.rich_style("border"),
        )
    )
    return buffer.getvalue().rstrip("\n")


def render_welcome_panel(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: Sequence[tuple[str, str]],
    notice: str | None = None,
    style: Style | None = None,
) -> str:
    """生成欢迎/命令面板（Spec v3 4.3，兼容保留）。

    优先使用 Rich ``Panel`` + ``Table``；Rich 不可用、``NO_COLOR`` 或非 TTY
    时降级为纯文本。``commands`` 直接传入 ``cli.commands.COMMAND_HELP``，
    保证命令表与 ``/help`` 同源。网关/模型异常以 ``notice`` 形式可读展示，
    本函数不抛异常。

    v4 阶段 IV-UI 起 REPL 首屏改用 :func:`render_hero`（左区 + Welcome 卡片合并），
    本函数保留给旧脚本与回归用例。
    """
    st = style or Style()
    if use_rich():
        try:
            return _welcome_rich(model, cwd, pending_todos, turns, commands, notice)
        except Exception:  # noqa: BLE001 - Rich 渲染失败时纯文本兜底
            pass
    return _welcome_plain(model, cwd, pending_todos, turns, commands, notice, st)
