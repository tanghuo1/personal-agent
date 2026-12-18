"""render.py 的对话区渲染：Markdown、消息、性能条、Footer/状态栏（从主模块拆出）。

由 :mod:`render` 导入并 re-export；保留对 ``cli.render.terminal_width`` 的动态查找。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._module_ref import delegated
from .render import (
    ASSISTANT_NAME,
    CONTEXT_ERROR_RATIO,
    CONTEXT_WARN_RATIO,
    SPINNER_FRAMES,
    STACK_WIDTH,
    Style,
    THINKING_SUMMARY_LABEL,
    _FOOTER_TRUNCATE_MARKER,
    _format_cost_usd,
    _format_count,
    _pad,
    _positive,
    _progress_bar,
    _text_width,
    _truncate,
    _wrap_text,
    detect_git_branch,
    shorten_path,
)
from .render_panels import display_cwd

terminal_width = delegated("cli.render", "terminal_width")


# ---------------------------------------------------------------------------
# 对话区（7.3 #13–#16 / 7.7）
# ---------------------------------------------------------------------------
COPY_LABEL = "[Copy]"

#: Markdown 行内标记（行内代码 / 链接）；只上色，不删字符（v3 3.3 / 6.2）。
_MD_INLINE_RE = re.compile(r"`([^`]+)`|\[([^\]]+)\]\(([^)]*)\)")
_MD_HEADING_RE = re.compile(r"^(#{1,6})(\s+)(.*)$")
_MD_BULLET_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])(\s+)(.*)$")
_MD_QUOTE_RE = re.compile(r"^(\s*>+\s?)(.*)$")
_MD_HR_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")


#: Markdown 围栏行（``` / ~~~ 开头，可带语言名）。
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([^\s`~]*)\s*$")


@dataclass
class MarkdownBlock:
    """助手消息切出来的一个块（L3 代码块框线 / Copy 用）。

    属性：
        kind: ``text``（普通 Markdown 行）或 ``code``（围栏代码块）；
        lines: 块内原始行（``code`` 不含围栏行）；
        lang: 围栏的语言名（空串 = 无语言）。
    """

    kind: str = "text"
    lines: list[str] = field(default_factory=list)
    lang: str = ""

    @property
    def body(self) -> str:
        """块的纯文本内容（代码块即复制原文，不含围栏）。"""
        return "\n".join(self.lines)


def split_markdown_blocks(text: str) -> list[MarkdownBlock]:
    """把助手 Markdown 原文切成普通文本块与代码块（不重排、不改内容）。

    围栏未闭合时把剩余行整体当代码块（不丢用户/模型内容）；
    相邻普通行合并成一个 ``text`` 块，便于上层按块渲染。
    """
    blocks: list[MarkdownBlock] = []
    pending: list[str] = []
    in_code = False
    fence = ""
    code_lines: list[str] = []
    lang = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not in_code and (stripped.startswith("```") or stripped.startswith("~~~")):
            match = _MD_FENCE_RE.match(line)
            if pending:
                blocks.append(MarkdownBlock(kind="text", lines=pending))
                pending = []
            in_code = True
            fence = (match.group(1)[0] if match else "`")
            lang = (match.group(2) if match else "") or ""
            code_lines = []
            continue
        if in_code:
            if stripped.startswith(fence * 3):
                blocks.append(MarkdownBlock(kind="code", lines=code_lines, lang=lang))
                in_code = False
                code_lines = []
                continue
            code_lines.append(line)
            continue
        pending.append(line)
    if in_code:
        blocks.append(MarkdownBlock(kind="code", lines=code_lines, lang=lang))
    elif pending:
        blocks.append(MarkdownBlock(kind="text", lines=pending))
    return blocks


def code_block_head(
    lang: str = "",
    *,
    width: int,
    style: Style | None = None,
    label: str = COPY_LABEL,
) -> str:
    """代码块标题栏（v3 6.4 / L3）：``╭─ ts ───── [Copy] ╮``。

    边框走 ``md_code_block_border``；语言名 ``md_code_block``；``[Copy]`` 默认 dim。
    窄屏（<70 列）优先保留 ``[Copy]``：先丢语言名，再按**显示宽度**截断，
    中文/emoji 不会被切开（:func:`_truncate` 按字符宽度收口）。
    """
    st = style or Style()
    w = max(6, int(width))
    label_text = f" {label} ╮"

    def _lead(lang_value: str) -> str:
        """标题栏左侧骨架：``╭─ lang ``（无语言名时只有 ``╭─ ``）。"""
        return f"╭─ {lang_value} " if lang_value else "╭─ "

    lang_text = str(lang or "")
    lead = _lead(lang_text)
    if w - _text_width(lead) - _text_width(label_text) < 1:
        # 放不下语言名：只留 ``╭─ [Copy] ╮`` 骨架。
        lang_text = ""
        lead = _lead("")
    fill = w - _text_width(lead) - _text_width(label_text)
    if fill < 1:
        # 极窄：先退成``╭[Copy]╮``，再不行只留 ``[Copy]``（按显示宽度截断）。
        compact = f"╭{label}╮"
        if _text_width(compact) > w:
            compact = label
        return st.code_block_border(_truncate(compact, w))
    styled_lead = st.code_block_border("╭─ ")
    if lang_text:
        styled_lead += st.code_block_body(lang_text) + " "
    return (
        styled_lead
        + st.code_block_border("─" * fill)
        + " "
        + st.faint(label)
        + st.code_block_border(" ╮")
    )


def code_block_foot(*, width: int, style: Style | None = None) -> str:
    """代码块底边框 ``╰──╯``（宽度与标题栏一致）。"""
    st = style or Style()
    w = max(2, int(width))
    return st.code_block_border("╰" + "─" * max(0, w - 2) + "╯")


def render_code_block(
    lang: str,
    code: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """完整代码块（标题栏 + 代码行 + 底边框）；L1 无框路径的纯文本降级见下。"""
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    lines = [code_block_head(lang, width=w, style=st)]
    for line in str(code or "").splitlines() or [""]:
        lines.append(st.code_block_body(_truncate(line, w)))
    lines.append(code_block_foot(width=w, style=st))
    return "\n".join(lines)


def render_thinking(
    text: str,
    level: str | None = None,
    *,
    width: int | None = None,
    style: Style | None = None,
    hidden: bool = False,
) -> str:
    """Thinking 行（v3 3.5 / L3）：置灰斜体 + 级别色。

    - ``hidden=True``（``thinking_off`` 或 debug 关闭）时只留一行
      ``…thinking…`` 摘要，不输出原文；
    - 否则按显示宽度折行，每行都是级别色的斜体；
    - 关闭颜色时是纯文本（非 TTY 零 ANSI）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if hidden or not body:
        return st.thinking(THINKING_SUMMARY_LABEL, level)
    return "\n".join(
        st.thinking(_truncate(line, w), level) for line in _wrap_text(body, w)
    )


#: 助手消息行的类型（L3：代码块头部/底部需要挂 Copy 鼠标区域）。
ASSISTANT_ROW_TEXT = "text"
ASSISTANT_ROW_CODE_HEAD = "code_head"
ASSISTANT_ROW_CODE_BODY = "code_body"
ASSISTANT_ROW_CODE_FOOT = "code_foot"


def render_assistant_rows(
    text: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> list[tuple[str, str]]:
    """助手消息逐行渲染，带行类型（``[(kind, ansi_line), ...]``）。

    L3 起围栏代码块渲染成 ``╭─ lang ── [Copy] ╮`` + 代码行 + ``╰──╯``；
    上层（:mod:`cli.messages`）据 ``code_head`` 行挂鼠标 Copy 区域，
    复制文本从 :func:`split_markdown_blocks` 拿到（不含围栏）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return []
    rows: list[tuple[str, str]] = []
    for block in split_markdown_blocks(body):
        if block.kind == "code":
            rows.append(
                (ASSISTANT_ROW_CODE_HEAD, code_block_head(block.lang, width=w, style=st))
            )
            for line in block.lines:
                rows.append(
                    (ASSISTANT_ROW_CODE_BODY, st.code_block_body(_truncate(line, w)))
                )
            rows.append((ASSISTANT_ROW_CODE_FOOT, code_block_foot(width=w, style=st)))
            continue
        for line in _wrap_text(block.body, w):
            rows.append((ASSISTANT_ROW_TEXT, _style_md_line(st, line)))
    return rows


def spinner_char(index: int = 0) -> str:
    """Spinner 第 ``index`` 帧字符（模 10 循环）。"""
    return SPINNER_FRAMES[int(index) % len(SPINNER_FRAMES)]


def working_label(index: int = 0) -> str:
    """Editor 顶边框的工作态文案 ``⠙ working``（L3 spinner 帧）。"""
    return f"{spinner_char(index)} working"


def render_user_message(
    text: str,
    copy_label: bool = True,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """用户消息块（v3 6.1）。

    整行 ``user_message_bg`` 底色、左右各 1 空格 padding，文字 ``user_message_text``；
    ``[Copy]`` 在块下方右对齐、默认 dim。关闭颜色时不输出任何背景 ANSI，
    只保留布局空格。

    ``[Copy]`` 只是视觉标签；真正的复制由 ``/copy-last`` 承担，不做可点击控件。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return ""
    inner = max(4, w - 2)
    lines = [
        st.block(
            " " + _pad(_truncate(line, inner), inner) + " ",
            "user_message_text",
            "user_message_bg",
        )
        for line in _wrap_text(body, inner)
    ]
    if copy_label:
        lines.append(st.faint(_pad(COPY_LABEL, w, "right")))
    return "\n".join(lines)


def _style_md_line(st: Style, line: str) -> str:
    """单行 Markdown 上色（v3 3.3）；关闭颜色时原样返回。"""
    if not st.enabled or not line:
        return line
    if _MD_HR_RE.match(line):
        return st.block(line, "md_hr")
    heading = _MD_HEADING_RE.match(line)
    if heading is not None:
        marks, gap, rest = heading.groups()
        return st.block(marks, "md_heading", bold=True) + gap + st.block(rest, "md_heading")
    quote = _MD_QUOTE_RE.match(line)
    if quote is not None:
        prefix, rest = quote.groups()
        return st.block(prefix, "md_quote") + _style_md_inline(st, rest, fallback="md_quote")
    bullet = _MD_BULLET_RE.match(line)
    if bullet is not None:
        indent, mark, gap, rest = bullet.groups()
        return (
            indent
            + st.block(mark, "md_list_bullet")
            + gap
            + _style_md_inline(st, rest, fallback="text")
        )
    return _style_md_inline(st, line, fallback="text")


def _style_md_inline(st: Style, text: str, *, fallback: str = "text") -> str:
    """行内代码 / 链接上色；其余文字用 ``fallback`` 令牌。"""
    if not st.enabled or not text:
        return text
    out: list[str] = []
    last = 0
    for match in _MD_INLINE_RE.finditer(text):
        out.append(st.block(text[last : match.start()], fallback))
        if match.group(1) is not None:
            out.append(st.block(match.group(0), "md_code"))
        else:
            label, url = match.group(2), match.group(3) or ""
            out.append(st.block(label, "md_link"))
            out.append(st.block("(", "md_link_url") + st.block(url, "md_link_url") + st.block(")", "md_link_url"))
        last = match.end()
    out.append(st.block(text[last:], fallback))
    return "".join(out)


def render_assistant_message(
    text: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """助手消息块（v3 6.2）：无底色、无头像、无标题头、不整体 bold。

    正文常规字重；Markdown 按 v3 3.3 令牌上色：标题 warning、行内代码 accent、
    代码块绿 + muted 边框、列表符号 accent、链接 link。关闭颜色时输出纯文本。
    L3 起围栏代码块走标题栏 + ``[Copy]``（见 :func:`render_assistant_rows`）。
    """
    return "\n".join(
        line for _kind, line in render_assistant_rows(text, width=width, style=style)
    )


def _usage_number(usage: Any, *names: str) -> float | None:
    """从 usage 快照里取第一个可用数值；缺失返回 ``None``（不显示 0）。"""
    if not isinstance(usage, dict):
        return None
    for name in names:
        if name not in usage:
            continue
        value = usage[name]
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return None


def render_perf_strip(
    usage: Any,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """回复下的性能条（v3 9.4）：字段顺序固定，缺数据字段省略（不显示 0）。

    顺序：``↻ TPS … | ⚡ TTFT … | ✓ 耗时 …s | ⬆ 输入 | ⬇ 输出``。
    - ``usage`` 平铺字段或嵌套在 ``usage`` / ``metrics`` 子字典里都能读到；
    - TPS 缺失时按 ``n 9.2`` 用输出 token / 耗时计算，两者任一缺失则省略；
    - TTFT 缺失时省略（不伪造）；小于 1s 时以毫秒显示。
    没有任何可用字段时返回空串（整行不打印）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    source = usage
    if isinstance(usage, dict):
        nested = usage.get("metrics") or usage.get("usage")
        if isinstance(nested, dict):
            source = {**nested, **{k: v for k, v in usage.items() if k not in ("metrics", "usage")}}
    parts: list[str] = []
    duration = _usage_number(source, "duration_s", "elapsed_s", "seconds")
    output_tokens = _usage_number(source, "output", "output_tokens", "completion_tokens")
    tps = _usage_number(source, "tps", "tokens_per_second")
    if tps is None and output_tokens is not None and duration is not None:
        tps = output_tokens / duration
    if tps is not None:
        parts.append(f"↻ TPS {tps:.1f} tok/s")
    ttft = _usage_number(source, "ttft_s", "ttft", "first_token_s")
    if ttft is None:
        ttft_ms = _usage_number(source, "ttft_ms")
        if ttft_ms is not None:
            ttft = ttft_ms / 1000.0
            if ttft < 1.0:
                parts.append(f"⚡ TTFT {ttft_ms:.0f}ms")
                ttft = None
    if ttft is not None:
        parts.append(f"⚡ TTFT {ttft:.1f}s")
    if duration is not None:
        parts.append(f"✓ {duration:.1f}s")
    input_tokens = _usage_number(source, "input", "input_tokens", "prompt_tokens")
    if input_tokens is not None:
        parts.append(f"⬆ {_format_count(int(input_tokens))}")
    if output_tokens is not None:
        parts.append(f"⬇ {_format_count(int(output_tokens))}")
    if not parts:
        return ""
    return st.muted(_truncate("(" + " | ".join(parts) + ")", w))


# ---------------------------------------------------------------------------
# 底部三列状态栏（7.2 / 7.3 #18–#22 / 7.7 render_footer_bar）
# ---------------------------------------------------------------------------
def _state_text(state: str | None, elapsed_s: float | None) -> str:
    """状态 + 本轮耗时（``✓ done 5s``）；两者都缺省返回空串。"""
    parts: list[str] = []
    if state:
        parts.append(str(state))
    if elapsed_s is not None:
        try:
            seconds = max(0.0, float(elapsed_s))
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None:
            parts.append(f"{seconds:.0f}s")
    return " ".join(parts)


def render_footer_bar(
    model: str = "",
    cwd: Path | str = ".",
    pending_todos: int = 0,
    style: Style | None = None,
    *,
    breadcrumb: str | None = None,
    branch: str | None = None,
    state: str | None = None,
    elapsed_s: float | None = None,
    used_tokens: int | None = None,
    limit_tokens: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    model_line: str | None = None,
    env_line: str | None = None,
    version: str | None = None,
    provider: str | None = None,
    skills: int | None = None,
    prompts: int | None = None,
    mcp_online: int | None = None,
    gateway_online: bool | None = None,
    permission: str | None = None,
    packaged: str | bool | None = None,
    width: int | None = None,
) -> str:
    """底部三列状态栏 + cwd 行 + 模型行 + 最底环境行（v3 7.1 / 7.3）。

    字段顺序固定：左列面包屑（可带版本）/分支/待办/状态耗时 → 中列菜单标记 +
    进度块 + 百分比 + ``已用/上限``（上限未知只显示已用）→ 右列出/入 token + 费用。

    参数：
        ``model`` 仅在未传 ``model_line`` 时作为兜底模型行；
        ``branch`` 为 ``None`` 时自动探测 git 分支，传空串可显式关闭；
        ``breadcrumb`` 缺省用助理名；
        ``env_line``、``model_line`` 在窄屏（``< STACK_WIDTH``）隐藏；
        v3 新增（全部为可选项，缺省不输出、不改变旧调用点行为）：
        ``version`` 版本号、``provider`` 供模型段拼接 ``provider/model``、
        ``skills`` / ``prompts`` 计数、``mcp_online`` MCP 在线数、
        ``gateway_online`` 网关状态、``permission`` 权限模式、``packaged`` 打包态。

    上下文占用 >70% 用 warning、>90% 用 error（v3 7.3）；宽度超限先截右并 ``...``。
    返回：多行文本（状态栏、cwd、模型行、环境行）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    done_branch = detect_git_branch(cwd) if branch is None else str(branch or "")
    pending = max(0, int(pending_todos))
    crumb = breadcrumb or ASSISTANT_NAME
    if model_line is None:
        model_line = f"⌁ {model}" if model else ""
    if provider and model and "/" not in str(model) and not str(model_line or "").startswith(
        f"{provider}/"
    ):
        # provider/model 拼接（v3 7.2 扩展模型段）；不重复已经带前缀的字符串。
        model_line = f"⌁ {provider}/{model}"

    def _left(include_pending: bool, include_elapsed: bool) -> str:
        parts = [f"🤖 {crumb}"]
        if version:
            parts[0] += st.faint(f" v{version}")
        if done_branch:
            parts.append(done_branch)
        if include_pending and pending:
            parts.append(f"待办 {pending}")
        state_text = _state_text(state, elapsed_s if include_elapsed else None)
        if state_text:
            parts.append(state_text)
        return "  ".join(parts)

    def _mid(compact: bool) -> str:
        used = _positive(used_tokens)
        if used is None:
            return ""
        limit = _positive(limit_tokens)
        if compact:
            # 窄屏不画进度块：只保留已用/上限（无上限只显示已用）。
            if limit:
                return f"≡ {_format_count(used)}/{_format_count(limit)}"
            return f"≡ {_format_count(used)}"
        if limit:
            ratio = min(1.0, used / limit)
            body = (
                f"≡ {_progress_bar(ratio)} {ratio * 100:.1f}%"
                f" · {_format_count(used)}/{_format_count(limit)}"
            )
            if ratio > CONTEXT_ERROR_RATIO:
                return st.red(body)
            if ratio > CONTEXT_WARN_RATIO:
                return st.yellow(body)
            return body
        return f"≡ {_format_count(used)}"

    def _right(include_cost: bool) -> str:
        parts: list[str] = []
        take_in = _positive(input_tokens)
        if take_in is not None:
            parts.append(f"⬆{_format_count(take_in)}")
        take_out = _positive(output_tokens)
        if take_out is not None:
            parts.append(f"⬇{_format_count(take_out)}")
        if include_cost and cost_usd is not None:
            # 价格缺失时整段省略（不写 $0.00）；有真实金额才显示。
            cost_text = _format_cost_usd(cost_usd)
            if cost_text:
                parts.append(cost_text)
        return "  ".join(parts)

    def _columns(left: str, mid: str, right: str) -> str:
        """宽屏三列：左靠左、中居中留有空白、右靠右。"""
        if not mid and not right:
            return left
        if not mid:
            gap = w - _text_width(left) - _text_width(right)
            return left + " " * max(2, gap) + right
        if not right:
            return left + "  " + mid
        gap = w - _text_width(left) - _text_width(mid) - _text_width(right) - 2
        return left + "  " + mid + " " * max(2, gap) + right

    # 裁剪优先级（7.8）：先砍费用，再砍待办，再砍耗时，最后砍 token 列。
    plans = (
        (True, True, True, True),
        (False, True, True, True),
        (False, False, True, True),
        (False, False, False, True),
        (False, False, False, False),
    )
    compact = w < STACK_WIDTH
    first_line = ""
    for index, (include_cost, include_pending, include_elapsed, include_tokens) in enumerate(plans):
        left = _left(include_pending, include_elapsed)
        mid = _mid(compact)
        right = _right(include_cost) if include_tokens else ""
        last = index == len(plans) - 1
        if compact:
            candidate = "  ".join(part for part in (left, mid, right) if part)
        else:
            candidate = _columns(left, mid, right)
        if _text_width(candidate) <= w or last:
            first_line = _truncate(candidate, w, marker=_FOOTER_TRUNCATE_MARKER)
            break

    lines = [first_line]
    cwd_text = display_cwd(cwd)
    if cwd_text:
        if w < STACK_WIDTH:
            cwd_text = shorten_path(cwd_text, 2)
        lines.append(st.faint(_truncate(cwd_text, w, marker=_FOOTER_TRUNCATE_MARKER)))
    if w >= STACK_WIDTH:
        if model_line:
            lines.append(st.muted(_truncate(model_line, w, marker=_FOOTER_TRUNCATE_MARKER)))
        status_line = _footer_status_line(
            st,
            skills=skills,
            prompts=prompts,
            mcp_online=mcp_online,
            gateway_online=gateway_online,
            permission=permission,
            packaged=packaged,
        )
        env_text = " ".join(part for part in (str(env_line or "").strip(),) if part)
        if env_text and status_line:
            combined = st.faint(env_text) + st.faint(" · ") + status_line
        elif env_text:
            combined = st.faint(env_text)
        else:
            combined = status_line
        if combined:
            lines.append(_truncate(combined, w, marker=_FOOTER_TRUNCATE_MARKER))
    return "\n".join(line for line in lines if line)


def _footer_status_line(
    st: Style,
    *,
    skills: int | None = None,
    prompts: int | None = None,
    mcp_online: int | None = None,
    gateway_online: bool | None = None,
    permission: str | None = None,
    packaged: str | bool | None = None,
) -> str:
    """Footer 环境段的 v3 新增字段拼接（v3 7.2/7.3）；全部缺省时返回空串。"""
    parts: list[str] = []
    counts: list[str] = []
    if skills is not None:
        counts.append(f"skills {max(0, int(skills))}")
    if prompts is not None:
        counts.append(f"prompts {max(0, int(prompts))}")
    if counts:
        parts.append(st.muted(" · ".join(counts)))
    if mcp_online is not None:
        count = max(0, int(mcp_online))
        parts.append(st.muted(f"MCP {count} online"))
    if gateway_online is True:
        parts.append(st.green("网关 online"))
    elif gateway_online is False:
        parts.append(st.red("网关 offline"))
    if permission:
        parts.append(st.muted(f"权限 {permission}"))
    if packaged:
        label = packaged if isinstance(packaged, str) else "打包态"
        if str(label).strip():
            parts.append(st.muted(str(label).strip()))
    return st.faint(" · ").join(parts)


# ---------------------------------------------------------------------------
# 状态栏（规格 3.2，旧版单行接口，保留兼容）
# ---------------------------------------------------------------------------
def render_status_bar(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    style: Style | None = None,
    *,
    git_branch: str | None = None,
    tokens: int | None = None,
    session_tokens: int | None = None,
) -> str:
    """生成每轮对话前的一行底部状态栏（Spec v3 4.4，兼容保留）。

    字段顺序：助理标识 → 当前模型 → 工作目录（可附 git 分支）→
    待办 pending 数 → token（网关返回 usage 后才显示，否则省略）。

    参数：
        model 为当前模型名；cwd 为当前工作目录；pending_todos 为待办数；
        git_branch 为已知分支名（``None`` 时自动探测，不可用则省略）；
        tokens 为本轮 token 数；``None`` 时不展示该字段；
        session_tokens 为会话累计 token，仅在与本轮不同时附加展示。
    返回：形如
        ``🤖 私人助理 | 模型: gpt-4o-mini | 目录: /path (main) | 待办: 3 | tokens: 128``。

    说明：v4 阶段的 REPL 已改用 :func:`render_footer_bar`（三列 + cwd/模型/环境行）；
    本函数保留给旧脚本与回归用例，签名与输出顺序不变。
    """
    st = style or Style()
    model_text = model or "未配置"
    cwd_text = str(cwd)
    branch = git_branch if git_branch is not None else detect_git_branch(cwd)
    if branch:
        cwd_text = f"{cwd_text} ({branch})"

    parts = [
        f"🤖 {ASSISTANT_NAME}",
        f"模型: {model_text}",
        f"目录: {cwd_text}",
        f"待办: {max(0, int(pending_todos))}",
    ]
    if tokens is not None:
        token_text = f"tokens: {max(0, int(tokens))}"
        if session_tokens is not None and max(0, int(session_tokens)) != max(0, int(tokens)):
            token_text += f"（会话 {max(0, int(session_tokens))}）"
        parts.append(token_text)
    return st.dim(" | ".join(parts))


# 兼容旧名：status_bar 与 render_status_bar 等价。
status_bar = render_status_bar

