"""ANSI 字符串 → prompt_toolkit 片段（SPEC-L2-v1.3 / REVIEW-L2-v1.3 7.3 R2）。

L2 全屏布局（Header / Chat / Footer / Editor 四段）仍然是"字符串渲染器只留一份"：
``cli.render`` 里的 ``render_header`` / ``render_footer_bar`` / ``render_*_message``
继续给 ``--once``、管道、静态快照与单元测试产出 ANSI 文本；全屏界面用本模块把
这些字符串翻译成 prompt_toolkit 的 ``(style, text)`` 片段，交给
``FormattedTextControl`` 渲染。

这样做的理由（评审 R2）：

- 不在 Chat 里拼 ANSI 字符串，也不往 ``Buffer`` 里塞转义序列；
- 颜色/底色一律来自 ``cli.theme`` 令牌（经 ``render`` 的 ``Style``），转换器只做
  "ANSI → 片段样式"的机械翻译，不引入第二套色值；
- 关闭颜色时（``NO_COLOR`` / 非 TTY）``Style`` 不输出 ANSI，本模块原样返回单片段，
  屏上是纯文本，不需要额外分支。

支持的 SGR（覆盖 ``theme.ansi()`` / ``theme.ansi_block()`` 的全部产出）：

- ``1`` 加粗、``2`` 变暗（dim）、``22`` 取消加粗/变暗；
- ``38;2;r;g;b`` 24 位前景、``48;2;r;g;b`` 24 位背景；
- ``39`` 复位前景、``49`` 复位背景、``0`` 全部复位；
- 其余 SGR（下划线、256 色等）本仓库渲染层不产出，直接忽略而不是猜测。
"""

from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "ANSI_SGR_RE",
    "ansi_lines_to_fragments",
    "ansi_to_fragments",
    "strip_ansi",
]

#: 匹配 SGR 序列（``\x1b[`` + 数字/分号 + ``m``）。
ANSI_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


def strip_ansi(text: str) -> str:
    """去掉 ANSI SGR 转义，只留可见文本（宽度计算 / 断言用）。"""
    return ANSI_SGR_RE.sub("", str(text or ""))


def _hex(red: int, green: int, blue: int) -> str:
    """``(r, g, b)`` → ``#rrggbb``（prompt_toolkit 内联样式接受的写法）。"""
    return f"#{red & 0xFF:02x}{green & 0xFF:02x}{blue & 0xFF:02x}"


class _SgrState:
    """一次转换过程中的 SGR 状态（前景 / 背景 / bold / dim）。"""

    __slots__ = ("bold", "dim", "fg", "bg")

    def __init__(self) -> None:
        self.bold = False
        self.dim = False
        self.fg: str | None = None
        self.bg: str | None = None

    def reset(self) -> None:
        self.bold = False
        self.dim = False
        self.fg = None
        self.bg = None

    def style(self, base: str = "") -> str:
        """当前状态的 prompt_toolkit 内联样式串（``bold fg:#.. bg:#..``）。"""
        parts: list[str] = []
        if base:
            parts.append(base)
        if self.bold:
            parts.append("bold")
        if self.dim:
            parts.append("dim")
        if self.fg:
            parts.append(f"fg:{self.fg}")
        if self.bg:
            parts.append(f"bg:{self.bg}")
        return " ".join(parts)


def _apply_sgr(state: _SgrState, params: list[int]) -> None:
    """把一条 SGR 的参数序列应用到 ``state``（未知参数忽略）。"""
    index = 0
    total = len(params)
    while index < total:
        code = params[index]
        if code == 0:
            state.reset()
        elif code == 1:
            state.bold = True
        elif code == 2:
            state.dim = True
        elif code == 22:
            state.bold = False
            state.dim = False
        elif code == 39:
            state.fg = None
        elif code == 49:
            state.bg = None
        elif code in (38, 48) and index + 1 < total:
            mode = params[index + 1]
            if mode == 2 and index + 4 < total:
                color = _hex(params[index + 2], params[index + 3], params[index + 4])
                if code == 38:
                    state.fg = color
                else:
                    state.bg = color
                index += 4
            elif mode == 5 and index + 2 < total:
                # 256 色：本仓库不用，跳过整条指令（不猜色值）。
                index += 2
        index += 1


def ansi_to_fragments(text: str, base_style: str = "") -> list[tuple[str, str]]:
    """把一段 ANSI 文本转成 prompt_toolkit 片段列表。

    参数：
        text 为 ``cli.render`` 产出的字符串（可含 ``\\x1b[`` SGR）；
        base_style 为每个片段都追加的基础样式（如 ``class:chat.text``）。
    返回：``[(style, text), ...]``；空文本返回空列表，无 ANSI 时只返回一个片段。

    说明：ANSI 状态在**整段文本内**连续生效（与终端行为一致），因此调用方应把
    一整块消息交给本函数；需要逐行隔离时用 :func:`ansi_lines_to_fragments`。
    """
    raw = str(text or "")
    if not raw:
        return []
    state = _SgrState()
    fragments: list[tuple[str, str]] = []
    position = 0
    for match in ANSI_SGR_RE.finditer(raw):
        chunk = raw[position : match.start()]
        if chunk:
            fragments.append((state.style(base_style), chunk))
        params_text = match.group(1)
        params = [int(item) if item else 0 for item in params_text.split(";")] if params_text else [0]
        _apply_sgr(state, params)
        position = match.end()
    tail = raw[position:]
    if tail:
        fragments.append((state.style(base_style), tail))
    return fragments


def ansi_lines_to_fragments(
    lines: Iterable[str],
    base_style: str = "",
) -> list[tuple[str, str]]:
    """把多行 ANSI 文本按行独立转换，再以换行片段连接。

    每行独立解析的原因：调用方可能按行裁剪（Header 只留前 N 行、Footer 定高），
    被裁掉的行里的 ANSI 复位不应影响后续行；逐行解析保证"一行一个完整状态"。
    """
    fragments: list[tuple[str, str]] = []
    for index, line in enumerate(lines):
        if index:
            fragments.append((base_style, "\n"))
        fragments.extend(ansi_to_fragments(line, base_style))
    return fragments
