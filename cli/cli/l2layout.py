"""L2 四段全屏布局的纯计算层（SPEC-L2-v1.3 3.2 / 4.1，REVIEW-L2-v1.3 7.3 R7）。

本模块只管"几何与内容来源"，不 import prompt_toolkit、不画屏：

- :class:`LayoutPlan` / :func:`plan_layout`：给定终端宽度与高度，算出
  Header / Chat / Footer / Editor 各自的精确行数（含短终端降级分支）；
- :class:`ScreenContent` / :class:`StaticScreenContent`：四段文本的只读来源
  （Header / Footer 返回 ANSI 字符串，Chat 返回逐行 ANSI 字符串），
  由 :func:`cli.completion.build_prompt_application` 转成 prompt_toolkit 片段。

为什么单独一段纯函数：高度降级必须是**代码分支**而不是文档描述（R7），
而且布局行数要在 headless 单测里逐档断言（120/90/60 列 × 12/20/40 行）。

宽度只算一次（SPEC 4.2）：``plan_layout`` 的宽度由调用方传入，
四段共享同一个 ``LayoutPlan.width``，渲染函数不得自己再调 ``terminal_width()``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "DEGRADED_HEIGHT",
    "EDITOR_FRAME_ROWS",
    "FOOTER_HEIGHT",
    "HEADER_HEIGHT",
    "HIDDEN_HEADER_HEIGHT",
    "MIN_CHAT_HEIGHT",
    "NARROW_HEADER_WIDTH",
    "LayoutPlan",
    "ScreenContent",
    "StaticScreenContent",
    "clip_lines",
    "plan_layout",
]

#: 正常 Header 行数（v3 4：顶边框 + 内容 10 + 底边框）。
HEADER_HEIGHT = 12
#: 正常 Footer 行数（v3 7.2：状态 / 模型 / 环境）。
FOOTER_HEIGHT = 3
#: Editor 圆角框固定占用的边框行数（上下各 1）。
EDITOR_FRAME_ROWS = 2
#: Chat 区最少保留行数：低于它就开始压缩 Footer / Editor / Header（4.1）。
MIN_CHAT_HEIGHT = 3
#: 高度 < 此值时 Footer 压到 1 行、Editor 单行（SPEC 4.1）。
DEGRADED_HEIGHT = 20
#: 高度 < 此值时隐藏 Header，只留 Chat + Editor（SPEC 4.1）。
HIDDEN_HEADER_HEIGHT = 14
#: 宽度 < 此值时 Header 退化为单行（SPEC 4.1：W < 30）。
NARROW_HEADER_WIDTH = 30


@dataclass(frozen=True)
class LayoutPlan:
    """四段布局的行数分配（全部为整行，总和恒等于 ``height``）。

    属性：
        width: 终端列数（四段共享，顶层只算一次）；
        height: 终端行数；
        header_height: Header 行数（0 = 隐藏）；
        chat_height: Chat 行数（>= 1，永不为负）；
        footer_height: Footer 行数（正常 3 / 降级 1）；
        editor_lines: 输入行数（本轮恒为 1：L2.1 仍是单行 Buffer）；
        editor_frame: Editor 是否画圆角框（框：>=2 行；裸：1 行）；
        editor_frame_bottom: 是否画下边框（H=20 时用紧凑框 = 上边框 + 输入行）；
        degraded: 实际生效的降级标记（便于排查与证据输出）。
    """

    width: int
    height: int
    header_height: int
    chat_height: int
    footer_height: int
    editor_lines: int
    editor_frame: bool
    editor_frame_bottom: bool = True
    degraded: tuple[str, ...] = ()

    @property
    def editor_height(self) -> int:
        """Editor 段占用的总行数（完整框 +2、紧凑框 +1、裸输入 0）。"""
        return _editor_rows(self.editor_lines, self.editor_frame, self.editor_frame_bottom)

    @property
    def total_height(self) -> int:
        """四段行数之和（必须等于 ``height``，单测按此断言）。"""
        return (
            self.header_height
            + self.chat_height
            + self.footer_height
            + self.editor_height
        )

    def segments(self) -> list[tuple[str, int]]:
        """``[(段名, 行数), ...]``：证据输出与断言用的稳定顺序。"""
        return [
            ("header", self.header_height),
            ("chat", self.chat_height),
            ("footer", self.footer_height),
            ("editor", self.editor_height),
        ]

    def describe(self) -> str:
        """一行可读的布局证据（``120x40 header=12 chat=21 footer=3 editor=4``）。"""
        body = " ".join(f"{name}={rows}" for name, rows in self.segments())
        suffix = f" degraded={','.join(self.degraded)}" if self.degraded else ""
        return f"{self.width}x{self.height} {body}{suffix}"


def _editor_rows(editor_lines: int, editor_frame: bool, editor_frame_bottom: bool) -> int:
    """Editor 段总行数：完整圆角框 ``+2``、紧凑框（无下边框）``+1``、裸输入 ``+0``。"""
    if not editor_frame:
        return max(1, editor_lines)
    return editor_lines + (EDITOR_FRAME_ROWS if editor_frame_bottom else 1)


def plan_layout(width: int, height: int) -> LayoutPlan:
    """按终端尺寸算出四段行数（**R7 优先保 Chat 可读**，再套 4.1 的阈值）。

    参数：
        width 为终端列数（< 20 按 20 处理，保证 Header/Footer 可读）；
        height 为终端行数（< 4 按 4 处理）。
    返回：:class:`LayoutPlan`；``total_height`` 恒等于归一化后的高度，
    各段均不为负（``max(0, ...)`` 收口）。

    阈值（协调流程最终裁决：SPEC 4.1 的「Header 恒 12」与 REVIEW R7 的
    「优先保 Chat 可读（>= 3 行）」冲突时，**R7 优先**）：

    - ``H >= 20``：Header 12、Footer 3、Editor >= 2、Chat = 剩余（>= 3）；
    - ``14 <= H < 20``：Footer 1、Editor 1、Chat 3、Header = ``min(12, H-5)``
      （H=14→9、15→10、16→11、17→12，再往上封顶 12；Header 封顶后
      多出来的行仍归 Chat，保证四段之和恒等于 H）；
    - ``H < 14``：Header 0、Footer 1、Editor 1、Chat = ``max(0, H-2)``。

    ``H = 20`` 时完整圆角框（3 行）会把 Chat 压到 2 行（< 3），因此改用
    「上边框 + 输入行」的紧凑框（2 行），既满足 Editor >= 2 又保住 Chat = 3。

    宽度侧按 4.1：``W < 30`` 时 Header 退化为单行纯文本（剩余行归 Chat）。
    """
    plan_width = max(20, int(width))
    plan_height = max(4, int(height))
    degraded: list[str] = []

    if plan_height >= DEGRADED_HEIGHT:  # H >= 20：正常规格
        header = HEADER_HEIGHT
        footer = FOOTER_HEIGHT
        editor_lines = 1
        editor_frame = True
        full_editor_rows = editor_lines + EDITOR_FRAME_ROWS
        editor_frame_bottom = (
            plan_height - header - footer - full_editor_rows >= MIN_CHAT_HEIGHT
        )
        if not editor_frame_bottom:
            degraded.append("editor=compact")
    elif plan_height >= HIDDEN_HEADER_HEIGHT:
        # 14 <= H < 20：R7 优先保 Chat = 3 -> Footer 1、Editor 1，
        # Header 吃剩余（H-5）并封顶 12；封顶后多出的行仍归 Chat（下面统一算）。
        footer = 1
        editor_lines = 1
        editor_frame = False
        editor_frame_bottom = False
        header = min(
            HEADER_HEIGHT,
            plan_height - footer - editor_lines - MIN_CHAT_HEIGHT,
        )
        degraded.extend(["footer=1", "editor=bare", "header=residual"])
    else:  # H < 14：隐藏 Header
        header = 0
        footer = 1
        editor_lines = 1
        editor_frame = False
        editor_frame_bottom = False
        degraded.extend(["header=hidden", "footer=1", "editor=bare"])

    if plan_width < NARROW_HEADER_WIDTH and header > 1:
        # SPEC 4.1：W < 30 时 Header 退化为单行纯文本。
        header = 1
        degraded.append("header=single")

    editor_rows = _editor_rows(editor_lines, editor_frame, editor_frame_bottom)
    chat = max(0, plan_height - header - footer - editor_rows)
    return LayoutPlan(
        width=plan_width,
        height=plan_height,
        header_height=header,
        chat_height=chat,
        footer_height=footer,
        editor_lines=editor_lines,
        editor_frame=editor_frame,
        editor_frame_bottom=editor_frame_bottom,
        degraded=tuple(dict.fromkeys(degraded)),
    )


def clip_lines(lines: Sequence[str], height: int, *, pad: str = "", align: str = "top") -> list[str]:
    """把多行文本裁剪/补齐到精确 ``height`` 行（Header / Footer 定高用）。

    参数：
        lines 为原始行（可含 ANSI）；
        height 为目标行数（<= 0 返回空列表）；
        pad 为不足时的填充行内容（默认空行）；
        align 为 ``top``（保留前 N 行）或 ``bottom``（保留后 N 行）。
    返回：长度恰为 ``max(0, height)`` 的行列表。
    """
    limit = max(0, int(height))
    if limit == 0:
        return []
    rows = [str(line) for line in lines]
    if len(rows) > limit:
        rows = rows[:limit] if align == "top" else rows[-limit:]
    else:
        filler = [pad] * (limit - len(rows))
        rows = rows + filler if align == "top" else filler + rows
    return rows


class ScreenContent:
    """四段内容的只读来源（每次重绘读一次快照）。

    Header / Footer 返回 ANSI 字符串（复用 ``cli.render``，R2 片段契约），
    Chat 返回逐行 ANSI 字符串；:mod:`cli.completion` 负责转片段并裁剪行数。

    实现方（L2.2 起）应为线程安全的只读快照：渲染在主线程，写入在别处。
    """

    def header(self, width: int) -> str:  # pragma: no cover - 接口默认实现
        """Header 文本（可多行，ANSI）。"""
        return ""

    def footer(self, width: int) -> str:  # pragma: no cover - 接口默认实现
        """Footer 文本（可多行，ANSI）。"""
        return ""

    def chat_lines(self, width: int) -> list[str]:  # pragma: no cover - 接口默认实现
        """Chat 逐行文本（可含 ANSI，宽度已由调用方给出）。"""
        return []


class StaticScreenContent(ScreenContent):
    """静态内容（L2.1 用）：Header / Footer / Chat 都是固定字符串。

    参数：
        header / footer 为 ANSI 字符串（空串 = 该段留白）；
        chat 为聊天区静态文本（例如欢迎语），按行拆分。
    """

    def __init__(self, header: str = "", footer: str = "", chat: str = "") -> None:
        self._header = str(header or "")
        self._footer = str(footer or "")
        self._chat = str(chat or "")

    def header(self, width: int) -> str:
        del width  # 静态内容不随宽度变化
        return self._header

    def footer(self, width: int) -> str:
        del width
        return self._footer

    def chat_lines(self, width: int) -> list[str]:
        del width
        if not self._chat:
            return []
        return self._chat.splitlines()
