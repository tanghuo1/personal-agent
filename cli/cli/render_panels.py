"""render.py 的面板渲染：标题行、Hero、Header、分区、警告树与横幅（从主模块拆出）。

由 :mod:`render` 导入并 re-export；保留对 ``cli.render.terminal_width`` 等
可 patch 属性的动态查找。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from itertools import zip_longest
from math import ceil
from pathlib import Path
from typing import Any, Iterable, Sequence

from ._module_ref import delegated
from .render import (
    ASSISTANT_NAME,
    COLUMN_GAP,
    HEADER_CONTENT_ROWS,
    HEADER_LOGO,
    HEADER_MAX_COMMANDS,
    HEADER_TAGLINE,
    HERO_LOGO,
    MAX_TIPS_WIDTH,
    MIN_LEFT_WIDTH,
    MIN_TIPS_WIDTH,
    SPLASH_TAGLINE,
    STACK_WIDTH,
    WIDE_WIDTH,
    Style,
    _BOX,
    _HEADER_BOX,
    _pad,
    _text_width,
    _truncate,
    _wrap_items,
    _wrap_text,
    box_enabled,
    read_version,
    shorten_path,
)

terminal_width = delegated("cli.render", "terminal_width")


# ---------------------------------------------------------------------------
# 标题行（7.3 #1 / 7.7 render_title_row）
# ---------------------------------------------------------------------------
def render_title_row(
    version: str = "",
    online: bool | None = None,
    mode: str = "",
    *,
    name: str | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """左上品牌 + 右侧在线状态与模式（7.2 顶部标题行）。

    参数：
        version 为版本号（``read_version()``，自 pyproject）；空串时省略；
        online 为 ``True``（● online）/ ``False``（○ offline）/ ``None``（不臆断，省略）；
        mode 为权限/运行模式标签（如「普通」「确认」）；
        width 默认取 :func:`terminal_width`。
    返回：单行文本；窄于 ``STACK_WIDTH`` 时只显示名称（7.8）。

    兼容保留：v3 起 Header 改用 :func:`render_header`（12 行双列）；本函数只服务旧调用点。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    brand = name or ASSISTANT_NAME

    if w < STACK_WIDTH:
        return st.bold(brand)

    left = st.bold(brand) + (st.dim(f" v{version}") if version else "")
    right_parts: list[str] = []
    if online is True:
        right_parts.append(st.green("● online"))
    elif online is False:
        right_parts.append(st.red("○ offline"))
    if mode:
        right_parts.append(st.dim(mode))
    if not right_parts:
        return left

    right = " │ ".join(right_parts)
    left_w = _text_width(left)
    right_w = _text_width(right)
    if box_enabled() and left_w + right_w + 4 <= w:
        fill = max(1, w - left_w - right_w - 2)
        return left + " " + st.border(_BOX["h"] * fill) + " " + right
    gap = w - left_w - right_w
    if gap >= 2:
        return left + " " * gap + right
    return left + " " + right


# ---------------------------------------------------------------------------
# Hero 面板（7.2 / 7.3 / 7.4 / 7.7 render_hero）
# ---------------------------------------------------------------------------
def _box(lines: Sequence[str], width: int, st: Style, *, title: str = "") -> list[str]:
    """把若干行包进单线边框；每行强制按显示宽度补齐。"""
    width = max(6, int(width))
    inner = width - 2
    content = max(1, inner - 2)
    if title:
        head = f"{_BOX['h']} {title} "
        top_body = head + _BOX["h"] * max(0, inner - _text_width(head))
    else:
        top_body = _BOX["h"] * inner
    out = [st.border(_BOX["tl"] + top_body + _BOX["tr"])]
    for line in lines:
        out.append(
            st.border(_BOX["v"])
            + " "
            + _pad(_truncate(line, content), content)
            + " "
            + st.border(_BOX["v"])
        )
    out.append(st.border(_BOX["bl"] + _BOX["h"] * inner + _BOX["br"]))
    return out


def _hero_left_lines(
    tagline: str,
    model_line: str,
    cwd_text: str,
    session_text: str,
    logo: Sequence[str],
    width: int,
    st: Style,
    *,
    centered: bool,
) -> list[str]:
    """Hero 左区：Logo + 标语 + 模型行 + 目录行 + 会话状态行（7.2 左半）。"""
    align = "center" if centered else "left"
    lines: list[str] = []
    for row in logo:
        lines.append(st.accent(_pad(row, width, align)))
    if tagline:
        lines.append("")
        lines.append(st.bold(_pad(tagline, width, align)))
    if model_line:
        lines.append(st.dim(_pad(model_line, width, align)))
    if cwd_text:
        lines.append(st.dim(_pad(cwd_text, width, align)))
    if session_text:
        lines.append(st.dim(_pad(session_text, width, align)))
    return lines


def _card_rows(
    commands: Sequence[tuple[str, str]],
    width: int,
    st: Style,
    *,
    detailed: bool,
) -> list[str]:
    """Welcome 卡片行：标题 / 提示 / 分隔线 / Commands / 命令表（7.3 #7）。"""
    rows = [
        st.bold("Welcome"),
        st.dim(f"Ask {ASSISTANT_NAME} anything …"),
        st.border(_BOX["h"] * max(1, int(width))),
        st.bold("Commands"),
    ]
    if not commands:
        return rows
    if detailed:
        name_column = min(12, max(_text_width(f"/{name}") for name, _ in commands))
        for name, description in commands:
            head = f"/{name}"
            gap = " " * max(1, name_column - _text_width(head))
            head_width = _text_width(head) + _text_width(gap)
            desc = _truncate(str(description), max(1, width - head_width))
            rows.append(st.muted(head) + st.muted(gap) + st.dim(desc))
        return rows
    items = [f"/{name}" for name, _ in commands]
    wrapped, leftover = _wrap_items(items, width, width, max_lines=2)
    if not wrapped:
        wrapped = [""]
    if leftover:
        wrapped[-1] = f"{wrapped[-1]} +{leftover}"
    rows.extend(st.dim(_truncate(line, width)) for line in wrapped)
    return rows


def _hero_stacked_rows(
    tagline: str,
    model_line: str,
    cwd_text: str,
    session_text: str,
    logo_rows: Sequence[str],
    commands: Sequence[tuple[str, str]],
    content_width: int,
    st: Style,
) -> list[str]:
    """堆叠布局的行序列（70–99 列）：左区在上、Welcome 卡片在下。"""
    rows = _hero_left_lines(
        tagline, model_line, cwd_text, session_text, logo_rows, content_width, st, centered=True
    )
    if commands:
        rows.append(st.border(_BOX["h"] * content_width))
        rows.extend(_card_rows(commands, content_width, st, detailed=False))
    return rows


def render_hero(
    logo: Sequence[str] | None = None,
    tagline: str = SPLASH_TAGLINE,
    model_line: str = "",
    cwd: Path | str = ".",
    welcome_commands: Sequence[tuple[str, str]] | None = None,
    *,
    session_line: str = "",
    notice: str | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Hero 面板：合并旧 splash 与欢迎面板（7.4 / 7.7 render_hero）。

    左区：自有方块 Logo、标语、模型行、目录行、会话状态行；
    右区：Welcome 卡片（Welcome / Ask / Commands，命令与 ``COMMAND_HELP`` 同源）。

    降级（7.8）：``>=100`` 双列 → ``70–99`` 上下堆叠 → ``<70`` 纯文本行序列；
    非 TTY 或 ``PERSONAL_AGENT_UI=plain`` 时不画边框。

    兼容保留：v3 起首屏改用 :func:`render_header`（12 行圆角框 + 7 行 Logo +
    命令卡片）；本函数只服务旧调用点与回归用例。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    logo_rows = list(logo if logo is not None else HERO_LOGO)
    commands = [(str(name), str(desc)) for name, desc in (welcome_commands or ())]
    cwd_text = str(cwd or "")
    if w < WIDE_WIDTH and cwd_text:
        cwd_text = shorten_path(cwd_text, 2)
    session_text = f"会话状态 {session_line}" if session_line else ""

    if not box_enabled() or w < STACK_WIDTH:
        lines: list[str] = [st.accent(row) for row in logo_rows]
        if tagline:
            lines.append(st.bold(tagline))
        if model_line:
            lines.append(st.dim(_truncate(model_line, w)))
        if cwd_text:
            lines.append(st.dim(_truncate(cwd_text, w)))
        if session_text:
            lines.append(st.dim(_truncate(session_text, w)))
        if notice:
            lines.append(st.yellow(_truncate(f"提示：{notice}", w)))
        if commands:
            lines.extend(_card_rows(commands, w, st, detailed=w >= STACK_WIDTH))
        return "\n".join(lines)

    outer = max(30, w - 1)
    content_width = max(10, outer - 4)
    right_width = 0
    if w >= WIDE_WIDTH:
        right_width = max(34, min(52, int(content_width * 0.42)))
        right_width = min(right_width, content_width - 24)
    left_width = content_width - right_width - 2

    if w < WIDE_WIDTH or left_width < 20:
        rows = _hero_stacked_rows(
            tagline, model_line, cwd_text, session_text, logo_rows, commands, content_width, st
        )
        if notice:
            rows.append("")
            rows.append(st.yellow(_pad(f"提示：{notice}", content_width, "center")))
        return "\n".join(_box(rows, outer, st))

    left_rows = _hero_left_lines(
        tagline, model_line, cwd_text, session_text, logo_rows, left_width, st, centered=True
    )
    card_rows = _card_rows(commands, right_width - 4, st, detailed=True)
    card_box = _box(card_rows, right_width, st) if commands else []
    merged: list[str] = []
    for left, right in zip_longest(left_rows, card_box, fillvalue=""):
        merged.append(_pad(left, left_width) + "  " + _pad(right, right_width))
    if notice:
        merged.append(_pad(st.yellow(_truncate(f"提示：{notice}", content_width)), content_width))
    return "\n".join(_box(merged, outer, st))


# ---------------------------------------------------------------------------
# Header（v3 第 4 节：12 行双列，``render_header``）
# ---------------------------------------------------------------------------
def header_columns(inner_width: int) -> tuple[int, int, bool]:
    """v3 4.3 列宽算法（常量与分支逐行照抄，不自行调整）。

    返回 ``(left, right, use_tips)``；``use_tips`` 为 ``False`` 时右列不出现。
    参考值：``W=100 → inner=98 → right=27, left=68``。
    """
    width = int(inner_width)
    if width <= 0:
        return 0, 0, False
    if width < MIN_LEFT_WIDTH + COLUMN_GAP + MIN_TIPS_WIDTH:
        return width, 0, False
    right = min(MAX_TIPS_WIDTH, max(MIN_TIPS_WIDTH, round(width * 0.28)))
    left = width - COLUMN_GAP - right
    if left < MIN_LEFT_WIDTH:
        left = MIN_LEFT_WIDTH
        right = width - COLUMN_GAP - left
    if left <= right:
        left = ceil((width - COLUMN_GAP) * 0.65)
        right = width - COLUMN_GAP - left
    if right < MIN_TIPS_WIDTH or left < MIN_LEFT_WIDTH:
        return width, 0, False
    return left, right, True


def display_cwd(cwd: Path | str) -> str:
    """当前目录的展示形式：home 目录前缀替为 ``~``（v3 4.4 第 10 行）。"""
    text = str(cwd or "")
    if not text:
        return ""
    try:
        home = str(Path.home())
    except Exception:  # noqa: BLE001 - 取不到 home 时原样展示
        return text
    if not home:
        return text
    for separator in (os.sep, "/"):
        prefix = home.rstrip("\\/") + separator
        if text.startswith(prefix):
            return "~" + separator + text[len(prefix) :]
    if text.rstrip("\\/") == home.rstrip("\\/"):
        return "~"
    return text


def _header_logo_rows(logo: Sequence[str], width: int, st: Style) -> list[str]:
    """Logo 7 行：每行补齐到 12 列，再 center 到左列宽并 padRight（v3 4.6）。"""
    rows: list[str] = []
    for raw in logo:
        text = str(raw)
        if _text_width(text) > width:
            text = _truncate(text, width)
        rows.append(st.accent(_pad(text, max(1, int(width)), "center")))
    return rows


def _header_left_rows(
    tagline: str,
    model_line: str,
    cwd_text: str,
    logo: Sequence[str],
    width: int,
    st: Style,
) -> list[str]:
    """左列 10 行：Logo 7 行 + 标语 + 模型行 + 目录行，整块居中（v3 4.4）。"""
    width = max(1, int(width))
    rows = _header_logo_rows(logo, width, st)
    rows.append(st.bold(_pad(_truncate(tagline, width), width, "center")) if tagline else "")
    rows.append(st.muted(_pad(_truncate(model_line, width), width, "center")) if model_line else "")
    rows.append(st.faint(_pad(_truncate(cwd_text, width), width, "center")) if cwd_text else "")
    return rows


def _header_right_rows(
    brand: str,
    commands: Sequence[str],
    width: int,
    st: Style,
) -> list[str]:
    """右列 10 行：Welcome 卡片，命令只列名称（v3 4.5）。"""
    width = max(1, int(width))
    rule = _HEADER_BOX["h"] * max(8, min(width, 22))
    rows: list[str] = [
        "",
        st.block("Welcome", "accent", bold=True),
        st.muted(_truncate(f"Ask {brand} anything", width)),
        st.accent(_truncate(rule, width)),
        st.block("Commands", "accent", bold=True),
    ]
    for name in list(commands)[:HEADER_MAX_COMMANDS]:
        rows.append(st.muted(_truncate(f"/{name}", width)))
    while len(rows) < HEADER_CONTENT_ROWS - 1:
        rows.append("")
    rows.append("")
    return rows[:HEADER_CONTENT_ROWS]


def _header_top_border(width: int, brand: str, version: str, st: Style) -> str:
    """顶边框：标题位 ``╭─── <品牌名> v<版本号> ─────╮``（v3 4.2）。"""
    box = _HEADER_BOX
    inner = max(0, int(width) - 2)
    lead = f"{box['h']}{box['h']}{box['h']} "
    title_plain = f"{brand} v{version}" if version else brand
    tail = " "
    used = _text_width(lead) + _text_width(title_plain) + _text_width(tail)
    fill = inner - used
    if width < 8 or not brand or fill < 0:
        return st.accent(box["tl"] + box["h"] * inner + box["tr"])
    head = st.accent(box["tl"] + lead) + st.block(brand, "accent", bold=True)
    if version:
        head += st.accent(" ") + st.text(f"v{version}")
    head += st.accent(" " + box["h"] * fill + box["tr"])
    return head


def render_header(
    version: str | None = None,
    *,
    name: str | None = None,
    tagline: str = HEADER_TAGLINE,
    model_line: str = "",
    cwd: Path | str = ".",
    welcome_commands: Sequence[Any] | None = None,
    logo: Sequence[str] | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Header：圆角框，三档宽度分级（SPEC-UI-replica-v3 第 4 节 + 10.2）。

    - ``W >= 100``：按 4.3 算法双列（``顶边框 1 + 内容 10 + 底边框 1 = 12`` 行）；
      参考值 ``W=100 → right=27, left=68``。
    - ``70 <= W < 100``：堆叠（10.2）——左列（Logo 7 行 + 标语 + 模型行 + 目录行）
      整块在上，中间空 1 行，Welcome 卡片在下，不预留空白行。
    - ``W < 70``：纯文本行序列，不画边框。

    左列文字整块居中；右列为 Welcome 卡片（命令只列名称，最多 4 条）。

    参数：
        version 缺省取 :func:`read_version`；传空串则标题位不显示版本；
        welcome_commands 接受 ``(命令名, 描述)`` 或纯命令名，描述不进入卡片；
        cwd 会做 home → ``~`` 替换（v3 4.4）。

    非 TTY / 不允许画边框时退化为纯文本行序列（无边框、无圆圈字符）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(8, int(width))
    brand = name or ASSISTANT_NAME
    resolved_version = read_version() if version is None else str(version)
    logo_rows = list(logo if logo is not None else HEADER_LOGO)
    command_names = [
        str(item[0] if isinstance(item, (tuple, list)) and item else item).lstrip("/")
        for item in (welcome_commands or ())
    ]
    command_names = [name for name in command_names if name][:HEADER_MAX_COMMANDS]
    cwd_text = display_cwd(cwd)

    if not box_enabled() or w < STACK_WIDTH:
        # v3 10.2：`<70` 列（或非 TTY / NO_COLOR 管道）退化为纯文本行序列，不画边框。
        # Logo 点阵宽 12 列，``w < 12`` 时无法成形，直接略去（避免折行错位）。
        lines = [st.accent(row.rstrip()) for row in logo_rows if row.strip() and w >= 12]
        if tagline:
            lines.append(st.bold(_truncate(tagline, w)))
        if model_line:
            lines.append(st.muted(_truncate(model_line, w)))
        if cwd_text:
            lines.append(st.faint(_truncate(cwd_text, w)))
        if command_names:
            lines.append(st.block("Welcome", "accent", bold=True))
            lines.append(st.muted(_truncate(f"Ask {brand} anything", w)))
            lines.append(st.accent(_HEADER_BOX["h"] * max(8, min(w, 22))))
            lines.append(st.block("Commands", "accent", bold=True))
            lines.append(st.muted(_truncate(", ".join(f"/{n}" for n in command_names), w)))
        return "\n".join(lines)

    inner = max(0, w - 2)
    box = _HEADER_BOX
    body: list[str] = []
    if w >= WIDE_WIDTH:
        # >=100：“4.3 列宽算法”双列（参考值 W=100 → right=27, left=68）。
        left_width, right_width, use_tips = header_columns(inner)
        if not use_tips or right_width <= 0:
            left_width, right_width, use_tips = inner, 0, False
        left_rows = _header_left_rows(tagline, model_line, cwd_text, logo_rows, left_width, st)
        right_rows = (
            _header_right_rows(brand, command_names, right_width, st) if use_tips else []
        )
        gap = st.accent(" " + box["v"] + " ") if use_tips else ""
        for index in range(HEADER_CONTENT_ROWS):
            left = _pad(left_rows[index] if index < len(left_rows) else "", left_width)
            if use_tips:
                right = _pad(right_rows[index] if index < len(right_rows) else "", right_width)
                body.append(left + gap + right)
            else:
                body.append(left)
    else:
        # 70–99：“10.2 堆叠”：左列整块在上，中间空 1 行，Welcome 卡片在下。
        left_rows = _header_left_rows(tagline, model_line, cwd_text, logo_rows, inner, st)
        body.extend(_pad(row, inner) for row in left_rows)
        card_rows = list(_header_right_rows(brand, command_names, inner, st)) if command_names else []
        while card_rows and not card_rows[0].strip():
            card_rows.pop(0)
        while card_rows and not card_rows[-1].strip():
            card_rows.pop()
        if card_rows:
            body.append(_pad("", inner))
            body.extend(_pad(row, inner) for row in card_rows)
    return "\n".join(
        [
            _header_top_border(w, brand, resolved_version, st),
            *[st.accent(box["v"]) + row + st.accent(box["v"]) for row in body],
            st.accent(box["bl"] + box["h"] * inner + box["br"]),
        ]
    )


# ---------------------------------------------------------------------------
# 元信息分区（7.3 #8–#10 / 7.4 / 7.7 render_sections）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Section:
    """一个元信息分区：``[标签] 条目, 条目 …``（7.4）。

    ``items`` 保持 ``list[str]`` 形状不变：技能 / 模板 / MCP 列表由注册表提供，
    渲染层不负责加载（第一批只接空注册表）。
    """

    label: str
    items: Sequence[str] = field(default_factory=tuple)


def _coerce_section(section: Any) -> tuple[str, list[str]]:
    """接受 ``Section`` / ``(label, items)`` / ``dict`` 三种入参形态。"""
    if isinstance(section, Section):
        return section.label, [str(item) for item in section.items]
    if isinstance(section, dict):
        return str(section.get("label") or ""), [str(i) for i in (section.get("items") or [])]
    if isinstance(section, (tuple, list)) and len(section) == 2:
        label, items = section
        return str(label), [str(item) for item in (items or [])]
    return str(section), []


def _wrap_item_rows(
    items: Sequence[str], first_width: int, cont_width: int, max_lines: int = 2
) -> tuple[list[list[str]], int]:
    """把条目按显示宽度分到最多 ``max_lines`` 行（返回每行条目与剩余数）。

    与 :func:`_wrap_items` 的区别：不在此处拼接颜色，只返回纯文本行内条目，
    让调用方逐条上色（名称 accent、路径/注记 dim，v3 5.1）。
    """
    rows: list[list[str]] = []
    consumed = 0
    limit = max(1, int(first_width))
    while consumed < len(items) and len(rows) < max_lines:
        row: list[str] = []
        used = 0
        while consumed < len(items):
            item = str(items[consumed])
            separator = 2 if row else 0
            need = separator + _text_width(item)
            if row and used + need > limit:
                break
            if not row and _text_width(item) > limit:
                item = _truncate(item, limit)
                need = _text_width(item)
            row.append(item)
            used += need
            consumed += 1
        rows.append(row)
        limit = max(1, int(cont_width))
    return rows, len(items) - consumed


def _paint_section_item(st: Style, item: str) -> str:
    """分区条目上色：资源名 accent，文件路径与 ``(注记)`` 用 dim（v3 5.1）。"""
    text = str(item)
    if not text:
        return text
    if "/" in text or "\\" in text:
        return st.faint(text)
    head, note = text, ""
    if text.rstrip().endswith(")") and "(" in text:
        index = text.rindex("(")
        # 只有尾部括号注记才拆色；名称里的括号保持原样。
        if index > 0:
            head, note = text[:index], text[index:]
    painted = st.accent(head)
    return painted + st.faint(note) if note else painted


def render_sections(
    sections: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """元信息分区：``[Skills]`` / ``[Prompts]`` / ``[Extensions]`` 一行式（v3 5.1）。

    规则：标签 dim、资源名 accent、路径与注记 dim；分区之间空 1 行；
    超宽自动换行，最多两行，超出部分以 ``+N`` 提示；空注册表整区隐藏。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    blocks: list[str] = []
    for raw_section in sections:
        label, items = _coerce_section(raw_section)
        cleaned = [item for item in items if item.strip()]
        if not label or not cleaned:
            continue
        prefix = f"[{label}]"
        first_width = max(8, w - _text_width(prefix) - 1)
        rows, leftover = _wrap_item_rows(cleaned, first_width, max(8, w - 2), max_lines=2)
        lines: list[str] = []
        for index, row in enumerate(rows):
            body = ", ".join(_paint_section_item(st, item) for item in row)
            if index == 0:
                lines.append(st.faint(prefix) + " " + body)
            else:
                lines.append("  " + body)
            if index == len(rows) - 1 and leftover:
                lines[-1] += st.faint(f" +{leftover}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_warning_tree(
    warnings: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Skill 冲突警告树（v3 5.3）。

    入参每项形如 ``{"name": "swarm", "entries": [{"path": "...",
    "selected": True, "skipped": False, "note": "auto (user)"}]}``；
    也容忍逐条平铺的 ``{"name", "path", "skipped"}`` 与纯字符串。

    样式：``[Skill warnings]`` 标签 dim；汇总行 ``⚠ N skill warning:`` 用 warning；
    明细行缩进 2 空格、``×`` 开头，名称 text、路径与 ``(skipped)`` dim。
    无冲突时返回空串（整区隐藏）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    details: list[tuple[str, str, bool, str]] = []
    for raw in warnings:
        if isinstance(raw, dict):
            name = str(raw.get("name") or "")
            entries = list(raw.get("entries") or [])
            if not entries:
                details.append(
                    (
                        name,
                        str(raw.get("path") or ""),
                        bool(raw.get("skipped")) or not bool(raw.get("selected", True)),
                        str(raw.get("note") or "").strip(),
                    )
                )
                continue
        else:
            name, entries = str(raw), []
        if not entries and name and not isinstance(raw, dict):
            details.append((name, "", False, ""))
        for entry in entries:
            if isinstance(entry, dict):
                details.append(
                    (
                        name,
                        str(entry.get("path") or ""),
                        bool(entry.get("skipped")) or not bool(entry.get("selected", True)),
                        str(entry.get("note") or "").strip(),
                    )
                )
            else:
                details.append((name, str(entry), False, ""))
    details = [item for item in details if any(part for part in item)]
    if not details:
        return ""
    out: list[str] = [
        st.faint("[Skill warnings]"),
        st.yellow(_truncate(f"⚠ {len(details)} skill warning:", w)),
    ]
    for name, path, skipped, note in details:
        tail = st.faint(" (skipped)") if skipped else ""
        note_text = st.faint(f" {note}") if note else ""
        head = "  " + st.accent("×") + " " + st.text(_truncate(name, max(1, w - 4)))
        room = max(1, w - _text_width(head) - _text_width(tail) - _text_width(note_text) - 2)
        body = head
        if path:
            body += "  " + st.faint(_truncate(path, room))
        out.append(body + note_text + tail)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 横幅（7.3 #12 / 7.7 render_banner）
# ---------------------------------------------------------------------------
_BANNER_TOKENS = {"info": "border", "warning": "warning", "error": "error"}


def render_banner(
    level: str = "info",
    text: str = "",
    link: str | None = None,
    *,
    title: str = "",
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """单行卡片横幅：更新提示 / 网关离线 / 配置警告（7.4）。

    ``level`` 取 ``info`` / ``warning`` / ``error``，决定细线颜色；
    ``link`` 为纯文本链接（跟在 ``Changelog:`` 之后，不做可点击控件）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    token = _BANNER_TOKENS.get(str(level).lower(), "border")
    paint = {"border": st.border, "warning": st.yellow, "error": st.red}[token]
    body = str(text or "").strip()
    lines: list[str] = []
    header = str(title or "").strip()
    if box_enabled() and w >= STACK_WIDTH:
        if header:
            head = f"{_BOX['h']} {header} "
            rule = head + _BOX["h"] * max(0, w - _text_width(head) - 1)
        else:
            rule = _BOX["h"] * max(1, w - 1)
        lines.append(paint(rule))
    elif header:
        lines.append(paint(header))
    if body:
        lines.extend(_wrap_text(body, w))
    if link:
        lines.append(st.muted("Changelog: ") + st.link(link))
    return "\n".join(lines)

