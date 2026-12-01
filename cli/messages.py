"""L2 消息模型与 Chat 渲染（SPEC-L2-v1.3 3.4 / 5.2，REVIEW-L2-v1.3 7.3 R4）。

职责：

- :class:`Message`：一轮对话里的最小可渲染单元。字段按评审 R4 补齐
  （``id`` / ``tool_calls`` / ``model`` / ``provider`` / ``copy_text`` /
  ``finish_reason`` / ``error`` / ``streaming``），暂未使用的字段留默认值；
- :class:`Transcript`：消息列表的**唯一写入点**。L2.3 起内部加锁，渲染线程只拿
  ``snapshot()`` 出来的副本，工作线程不碰 prompt_toolkit 控件；
- :func:`chat_lines` / :func:`message_lines`：从模型渲染出逐行 ANSI 文本，
  再由 :mod:`cli.fragments` 转成 prompt_toolkit 片段——Chat 里不拼 ANSI 字符串，
  也不写 Buffer（只读 ``FormattedTextControl``）；
- :class:`MessageScreen`：把 Header / Footer / Chat 三段内容接到
  :class:`cli.l2layout.ScreenContent` 协议，供 ``build_prompt_application`` 渲染。

渲染口径（v3 第 6 节）：

- 用户消息：整行 ``user_message_bg`` 底色 + 左右 1 空格 + 右下 ``[Copy]``；
- 助手消息：Markdown 令牌上色、无标题头、不整体加粗；
- 工具：单行摘要，不插成对话气泡；
- 消息之间空 1 行；追加后滚到底由布局层的 ``get_vertical_scroll`` 负责。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Sequence

from . import l2layout, render

__all__ = [
    "Message",
    "Transcript",
    "MessageScreen",
    "chat_lines",
    "message_lines",
    "tool_summary",
    "welcome_messages",
]

#: 消息角色（与 v3 第 6 节一致；``system`` 用于首屏欢迎与命令输出）。
VALID_ROLES = ("user", "assistant", "tool", "system")


def _new_id() -> str:
    """消息 id（追加/去重/滚动定位用；进程内唯一即可）。"""
    return uuid.uuid4().hex


@dataclass
class Message:
    """一条可渲染消息（REVIEW R4 全字段，全部有默认值，便于逐字段增量填充）。

    属性：
        id: 唯一标识（默认自动生成）；
        role: ``user`` / ``assistant`` / ``tool`` / ``system``；
        text: 正文（助手为 Markdown 原文）；
        state: ``pending`` / ``done`` / ``error``（工具与流式占位用）；
        tool_name: 工具名（``role == "tool"`` 时有效）；
        ts: 创建时间（epoch 秒，默认当前时间）；
        usage: 本轮 token / 耗时快照（``input`` / ``output`` / ``duration_s`` …）；
        tool_calls: 工具调用明细（``name`` / ``params`` / ``state`` / ``duration_s`` / ``result``）；
        model: 生成该消息的模型 id；
        provider: 模型供应商；
        copy_text: 复制用纯文本（空则回落到 ``text``）；
        finish_reason: 模型结束原因（``stop`` / ``tool_calls`` …）；
        error: 错误信息（缺省 ``None`` 表示无错；``state == "error"`` 时展示）；
        streaming: 是否仍在追加（L2.4 流式使用，本轮恒 ``False``）。
    """

    id: str = field(default_factory=_new_id)
    role: str = "user"
    text: str = ""
    state: str = "done"
    tool_name: str = ""
    ts: float = field(default_factory=time.time)
    usage: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    model: str = ""
    provider: str = ""
    copy_text: str = ""
    finish_reason: str = ""
    error: str | None = None
    streaming: bool = False

    @property
    def copy_body(self) -> str:
        """复制到剪贴板的正文（``copy_text`` 优先，避免复制 Markdown 标记）。"""
        return self.copy_text or self.text

    def with_changes(self, **changes: Any) -> "Message":
        """返回改过字段的新实例（不在渲染中的对象上原地改）。"""
        return replace(self, **changes)


class Transcript:
    """消息列表容器：**唯一写入点**，渲染方只取 ``snapshot()`` 副本。

    线程模型（SPEC 3.5 / REVIEW 7.5）：

    - 工作线程只调 :meth:`append` / :meth:`update` / :meth:`clear`；
    - 主线程渲染前调 :meth:`snapshot` 拿副本，不在锁外持有可变列表；
    - 消息本身按不可变方式更新（:meth:`Message.with_changes`），所以快照里的
      对象即使被“更新”也不会在渲染过程中变脸；
    - 锁用 ``RLock``：``update`` 内部不需要重入，但允许调用方在回调里再取快照。
    """

    def __init__(self, messages: Iterable[Message] | None = None) -> None:
        self._lock = threading.RLock()
        self._messages: list[Message] = list(messages or ())

    def __len__(self) -> int:
        with self._lock:
            return len(self._messages)

    def append(self, message: Message) -> Message:
        """追加一条消息，返回同一条（便于调用方拿 id 做后续更新）。"""
        with self._lock:
            self._messages.append(message)
        return message

    def extend(self, messages: Iterable[Message]) -> list[Message]:
        """批量追加。"""
        added = list(messages)
        with self._lock:
            self._messages.extend(added)
        return added

    def update(self, message_id: str, **changes: Any) -> Message | None:
        """按 id 替换字段（生成新实例），返回替换后的消息。"""
        with self._lock:
            for index, message in enumerate(self._messages):
                if message.id == message_id:
                    updated = message.with_changes(**changes)
                    self._messages[index] = updated
                    return updated
        return None

    def clear(self) -> None:
        """清空（``/clear`` 用）。"""
        with self._lock:
            self._messages.clear()

    def remove(self, message_id: str) -> bool:
        """按 id 删除一条（流式占位消息的失败回滚用）；返回是否删到。"""
        with self._lock:
            for index, message in enumerate(self._messages):
                if message.id == message_id:
                    del self._messages[index]
                    return True
        return False

    def snapshot(self) -> list[Message]:
        """只读快照（浅拷贝列表；消息对象不可变更新）。"""
        with self._lock:
            return list(self._messages)


# ---------------------------------------------------------------------------
# 渲染：Message → 逐行 ANSI 文本
# ---------------------------------------------------------------------------
def tool_summary(message: Message) -> str:
    """工具单行摘要（v3 6.3）：``✓ bash · ls -la · 0.4s``。

    优先用 ``tool_calls`` 里的参数摘要与耗时；缺字段就省略，不填假数据。
    """
    icon = {"pending": "⏳", "done": "✓", "error": "✗"}.get(message.state, "·")
    calls = message.tool_calls or [{}]
    call = calls[-1] if calls else {}
    name = str(call.get("name") or message.tool_name or "tool")
    params = call.get("params")
    detail = ""
    if isinstance(params, dict):
        detail = str(params.get("command") or params.get("path") or params.get("query") or "")
    elif params:
        detail = str(params)
    duration = call.get("duration_s")
    parts = [f"{icon} {name}"]
    if detail:
        parts.append(detail)
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        parts.append(f"{float(duration):.1f}s")
    return " · ".join(parts)


def message_lines(
    message: Message,
    width: int,
    style: render.Style | None = None,
) -> list[str]:
    """单条消息渲染成逐行 ANSI 文本（不含消息间空行）。"""
    st = style or render.Style()
    w = max(10, int(width))
    text = str(message.text or "")
    if message.role == "user":
        return render.render_user_message(text, width=w, style=st).splitlines()
    if message.role == "assistant":
        lines = render.render_assistant_message(text, width=w, style=st).splitlines()
        if message.state == "error" or message.error:
            detail = message.error or text or "处理失败"
            lines.extend(render.render_assistant_message(f"✗ {detail}", width=w, style=st).splitlines())
        return lines
    if message.role == "tool":
        return [tool_line(message, w, st)]
    # system / 未知角色：次要色纯文本（首屏欢迎、命令输出）
    if not text.strip():
        return []
    return [
        st.muted(render._truncate(line, w))  # noqa: SLF001 - 复用渲染层折行/截断
        for line in render._wrap_text(text, w)  # noqa: SLF001
    ]


def tool_line(message: Message, width: int, style: render.Style) -> str:
    """工具消息的单行渲染：有结果就复用 render 的工具行，否则用摘要行。"""
    calls = message.tool_calls or []
    result = calls[-1].get("result") if calls else None
    if isinstance(result, dict):
        return render.tool_result_line(
            str(calls[-1].get("name") or message.tool_name or "tool"),
            result,
            style,
            width=width,
        )
    if message.state == "pending":
        return render.tool_call_line(message.tool_name or "tool", style, width=width)
    return style.muted(render._truncate(tool_summary(message), width))  # noqa: SLF001


def chat_lines(
    messages: Sequence[Message],
    width: int,
    style: render.Style | None = None,
) -> list[str]:
    """把整条消息列表渲染成 Chat 行（消息之间空 1 行）。"""
    st = style or render.Style()
    w = max(10, int(width))
    blocks: list[list[str]] = []
    for message in messages:
        block = message_lines(message, w, st)
        if block:
            blocks.append(block)
    out: list[str] = []
    for index, block in enumerate(blocks):
        if index:
            out.append("")
        out.extend(block)
    return out


def welcome_messages() -> list[Message]:
    """首屏欢迎消息（Chat 段初始内容，替代 L1 打印到滚动区的首屏）。"""
    lines = [
        f"{render.ASSISTANT_NAME} · {render.SPLASH_TAGLINE}",
        "/help 查看命令 · Enter 发送 · Ctrl+D 退出",
    ]
    return [Message(role="system", text="\n".join(lines))]


# ---------------------------------------------------------------------------
# ScreenContent 适配：Header / Footer / Chat 三段内容
# ---------------------------------------------------------------------------
HeaderProvider = Callable[[int], str]
FooterProvider = Callable[[int], str]


class MessageScreen(l2layout.ScreenContent):
    """四段布局的内容来源：Chat 读消息模型，Header / Footer 读调用方给的渲染器。

    参数：
        transcript: 消息容器（渲染时取 ``snapshot()``，不在渲染中持有写句柄）；
        style: 主题样式（颜色来自令牌，Chat 不拼 ANSI）；
        header: ``(width) -> ANSI 字符串``，缺省留白；
        footer: ``(width) -> ANSI 字符串``，缺省留白。
    """

    def __init__(
        self,
        transcript: Transcript,
        style: render.Style | None = None,
        *,
        header: HeaderProvider | None = None,
        footer: FooterProvider | None = None,
    ) -> None:
        self.transcript = transcript
        self.style = style or render.Style()
        self._header = header
        self._footer = footer

    def header(self, width: int) -> str:
        return self._header(width) if self._header is not None else ""

    def footer(self, width: int) -> str:
        return self._footer(width) if self._footer is not None else ""

    def chat_lines(self, width: int) -> list[str]:
        return chat_lines(self.transcript.snapshot(), width, self.style)
