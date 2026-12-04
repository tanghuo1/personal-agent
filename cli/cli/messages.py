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

L3 细节（SPEC-UI-replica-v3 6.3 / 6.4 / 12）：

- 可点击区域由 :class:`ChatAction` 描述：:func:`chat_rows` 除了逐行 ANSI 文本，
  还给出“这一行能点什么”（复制用户消息 / 复制代码块 / 展开工具卡片）；
  真正的鼠标事件与片段拼装留在 :mod:`cli.completion`（PT 层），本模块只提供
  行级语义与 :meth:`MessageScreen.apply_action` 的行为；
- 工具卡片默认折叠单行，点击展开参数与结果摘要（最多
  :data:`TOOL_EXPANDED_MAX_ROWS` 行），展开状态存在
  ``Message.expanded`` 上，重绘不丢；
- 助手消息里的围栏代码块渲染成 ``╭─ lang ── [Copy] ╮`` +
  代码行 + ``╰──╯``，点击标题行复制不含围栏的代码原文；
- thinking 行（``Message.thinking`` / ``thinking_level``）：置灰斜体 + 级别色，
  数据由 :mod:`cli.app` 把 llm 的 ``on_reasoning`` 增量写进 ``Message.thinking``；
  ``thinking_off``、或 ``SHOW_THINKING=0`` 且 debug 关时，只留一行
  ``…thinking…`` 摘要（见 :func:`thinking_hidden`）。

渲染口径（v3 第 6 节）：

- 用户消息：整行 ``user_message_bg`` 底色 + 左右 1 空格 + 右下 ``[Copy]``；
- 助手消息：Markdown 令牌上色、无标题头、不整体加粗；
- 工具：单行摘要，不插成对话气泡；
- 消息之间空 1 行；追加后滚到底由布局层的 ``get_vertical_scroll`` 负责。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Sequence

from . import clipboard, l2layout, render

__all__ = [
    "ACTION_COPY",
    "ACTION_TOGGLE_TOOL",
    "ChatAction",
    "COPY_FAIL_TEXT",
    "COPY_OK_TEXT",
    "COPY_STATUS_TTL",
    "Message",
    "MessageScreen",
    "TOOL_ELLIPSIS",
    "TOOL_EXPANDED_MAX_ROWS",
    "Transcript",
    "chat_lines",
    "chat_rows",
    "message_lines",
    "message_rows",
    "show_thinking_enabled",
    "thinking_hidden",
    "tool_summary",
    "welcome_messages",
]

#: 点击动作：复制文本（用户消息 / 代码块）。
ACTION_COPY = "copy"
#: 点击动作：展开/折叠工具卡片。
ACTION_TOGGLE_TOOL = "toggle_tool"
#: 工具卡片展开后最多显示的行数（含标题行，超出省略）。
TOOL_EXPANDED_MAX_ROWS = 6
#: 展开内容被截断时的省略标注。
TOOL_ELLIPSIS = "…"
#: 复制成功的状态文案（Chat 底部短暂显示）。
COPY_OK_TEXT = "已复制"
#: 复制失败的状态文案（后端全失败，不抛异常）。
COPY_FAIL_TEXT = "复制失败：剪贴板不可用"
#: 复制提示的停留时长（秒）。
COPY_STATUS_TTL = 1.5
#: 工具卡片折叠/展开指示符（dim）。
_TOOL_COLLAPSED_MARK = "▸"
_TOOL_EXPANDED_MARK = "▾"


@dataclass(frozen=True)
class ChatAction:
    """Chat 某一行的点击语义（鼠标事件 → 行为）。

    属性：
        kind: :data:`ACTION_COPY` 或 :data:`ACTION_TOGGLE_TOOL`；
        text: 要复制进剪贴板的纯文本（``ACTION_COPY``）；
        message_id: 被操作的 ``Message.id``（``ACTION_TOGGLE_TOOL``）。
    """

    kind: str
    text: str = ""
    message_id: str = ""

    def __post_init__(self) -> None:
        if self.kind not in (ACTION_COPY, ACTION_TOGGLE_TOOL):
            raise ValueError(f"未知 ChatAction：{self.kind!r}")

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
        streaming: 是否仍在追加（L2.4 流式使用，本轮恒 ``False``）；
        expanded: 工具卡片是否展开（L3；点工具行或 Ctrl+O 切换，存在消息上所以
            重绘不丢）；
        thinking: 模型推理原文（L3；由 llm 侧 ``on_reasoning`` 回调填入，缺失为空串）；
        thinking_level: 推理级别（``minimal``/``low``/``medium``/``high``/``xhigh``/
            ``max``/``off``；决定 thinking 行的令牌色）。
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
    expanded: bool = False
    thinking: str = ""
    thinking_level: str | None = None

    @property
    def copy_body(self) -> str:
        """复制到剪贴板的正文（``copy_text`` 优先，避免复制 Markdown 标记）。"""
        return self.copy_text or self.text

    @property
    def is_tool(self) -> bool:
        """是否工具消息（工具卡片才能折叠/展开）。"""
        return self.role == "tool"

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
        #: 内容版本号：每次写入 +1（渲染缓存 key；不暴露写入口）。
        self._revision = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._messages)

    @property
    def revision(self) -> int:
        """内容版本号（只读；缓存失效判断用，不改语义）。"""
        with self._lock:
            return self._revision

    def append(self, message: Message) -> Message:
        """追加一条消息，返回同一条（便于调用方拿 id 做后续更新）。"""
        with self._lock:
            self._messages.append(message)
            self._revision += 1
        return message

    def extend(self, messages: Iterable[Message]) -> list[Message]:
        """批量追加。"""
        added = list(messages)
        with self._lock:
            self._messages.extend(added)
            self._revision += 1
        return added

    def update(self, message_id: str, **changes: Any) -> Message | None:
        """按 id 替换字段（生成新实例），返回替换后的消息。"""
        with self._lock:
            for index, message in enumerate(self._messages):
                if message.id == message_id:
                    updated = message.with_changes(**changes)
                    self._messages[index] = updated
                    self._revision += 1
                    return updated
        return None

    def clear(self) -> None:
        """清空（``/clear`` 用）。"""
        with self._lock:
            self._messages.clear()
            self._revision += 1

    def remove(self, message_id: str) -> bool:
        """按 id 删除一条（流式占位消息的失败回滚用）；返回是否删到。"""
        with self._lock:
            for index, message in enumerate(self._messages):
                if message.id == message_id:
                    del self._messages[index]
                    self._revision += 1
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


def show_thinking_enabled() -> bool:
    """是否展示推理原文（W2-B 的 ``SHOW_THINKING``，默认 0 = 不展示）。

    配置层不可读（如单测缺环境）时按“不展示”处理：宁可只给一行摘要，
    也不把推理原文误倒到屏幕上。
    """
    try:
        from agent import config

        return bool(getattr(config.get_settings(), "show_thinking", False))
    except Exception:  # noqa: BLE001 - 配置不可用按不展示处理
        return False


def thinking_hidden(
    level: str | None,
    *,
    show: bool | None = None,
    debug: bool | None = None,
) -> bool:
    """thinking 原文是否隐藏（v3 3.5 / L3 + W2-B 配置）。

    隐藏条件（任一成立）：

    1. 级别为 ``off``（``Settings.thinking_level`` 或消息上的 ``thinking_level``）；
    2. ``SHOW_THINKING`` 为关（默认）**且** debug 也关：推理原文属调试信息，
       默认只留一行 ``…thinking…`` 摘要（级别色仍生效）。

    参数：
        level: 消息的 thinking 级别（``None`` = 未知，不当作 ``off``）；
        show: ``SHOW_THINKING`` 的显式值（缺省读配置层，测试可注入）；
        debug: debug 开关（缺省读 ``PERSONAL_AGENT_DEBUG``）。
    """
    key = str(level or "").strip().lower().replace("-", "_")
    if key in ("off", "none", "disabled"):
        return True
    if show is None:
        show = show_thinking_enabled()
    if show:
        return False
    if debug is None:
        debug = render.debug_enabled()
    return not debug


def _tool_detail(message: Message) -> str:
    """工具参数摘要（展开卡片第一段）：命令 / 路径 / 查询优先，否则 JSON。"""
    calls = message.tool_calls or []
    call = calls[-1] if calls else {}
    params = call.get("params")
    if isinstance(params, dict):
        for key in ("command", "path", "query", "prompt", "url"):
            value = params.get(key)
            if value:
                return str(value)
        try:
            return json.dumps(params, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(params)
    if params:
        return str(params)
    return ""


def _tool_result_text(message: Message) -> str:
    """工具结果摘要（展开卡片第二段）：message → 业务摘要 → 紧凑 JSON。"""
    calls = message.tool_calls or []
    call = calls[-1] if calls else {}
    result = call.get("result")
    name = str(call.get("name") or message.tool_name or "tool")
    if not isinstance(result, dict):
        return str(result) if result not in (None, "") else ""
    message_text = str(result.get("message") or "").strip()
    if message_text:
        return message_text
    data = result.get("data")
    summarizer = render._TOOL_SUMMARIZERS.get(name)  # noqa: SLF001 - 复用同一份摘要
    if summarizer is not None and isinstance(data, dict):
        summary = summarizer(data).strip()
        if summary:
            return summary
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)


def _indent_rows(
    label: str,
    body: str,
    width: int,
    style: render.Style,
) -> list[str]:
    """展开卡片的一段：``  label: body``，按宽度折行、缩进 2 列。"""
    if not body.strip():
        return []
    inner = max(4, width - 2 - len(label) - 2)
    pad = " " * (len(label) + 2)
    rows: list[str] = []
    for index, line in enumerate(render._wrap_text(body, inner)):  # noqa: SLF001
        prefix = f"  {label}: " if index == 0 else f"  {pad}"
        rows.append(style.muted(f"{prefix}{line}"))
    return rows


def tool_expanded_rows(message: Message, width: int, style: render.Style) -> list[str]:
    """工具卡片的展开视图（v3 6.3 / L3）。

    ``▾ ✓ bash · ls -la · 0.4s`` + ``参数`` / ``结果`` 两段，**最多
    :data:`TOOL_EXPANDED_MAX_ROWS` 行**，超出部分用 ``…`` 标在末行。
    """
    head = render._truncate(f"{tool_summary(message)} {_TOOL_EXPANDED_MARK}", width)  # noqa: SLF001
    rows = [style.muted(head)]
    rows.extend(_indent_rows("参数", _tool_detail(message), width, style))
    rows.extend(_indent_rows("结果", _tool_result_text(message), width, style))
    if len(rows) > TOOL_EXPANDED_MAX_ROWS:
        rows = rows[:TOOL_EXPANDED_MAX_ROWS]
        rows[-1] = render._truncate(rows[-1], max(4, width - 1)) + TOOL_ELLIPSIS  # noqa: SLF001
    return rows


def tool_line(message: Message, width: int, style: render.Style) -> str:
    """工具消息折叠态的单行渲染（v3 6.3 / L3）：``✓ bash · ls -la · 0.4s ▸``。

    结果摘要不再挤在这一行（点击展开后在卡片里看），所以折叠态统一用
    :func:`tool_summary`：工具名 + 参数摘要 + 耗时。
    """
    if message.state == "pending":
        return render.tool_call_line(message.tool_name or "tool", style, width=width)
    text = f"{tool_summary(message)} {_TOOL_COLLAPSED_MARK}"
    return style.muted(render._truncate(text, width))  # noqa: SLF001


def _tool_rows(message: Message, width: int, style: render.Style) -> list[str]:
    """工具行：默认单行摘要，``expanded`` 为真时展开卡片。"""
    if message.expanded:
        return tool_expanded_rows(message, width, style)
    return [tool_line(message, width, style)]


def _thinking_rows(message: Message, width: int, style: render.Style) -> list[str]:
    """thinking 行：置灰斜体、级别色；隐藏原文时只留一行摘要。"""
    body = str(message.thinking or "")
    if not body.strip():
        return []
    hidden = thinking_hidden(message.thinking_level)
    block = render.render_thinking(
        body,
        message.thinking_level,
        width=width,
        style=style,
        hidden=hidden,
    )
    return block.splitlines() if block else []


def message_rows(
    message: Message,
    width: int,
    style: render.Style | None = None,
) -> list[tuple[str, ChatAction | None]]:
    """单条消息渲染成 ``[(ansi_line, action|None), ...]``（不含消息间空行）。

    ``action`` 是该行的鼠标语义：用户消息的 ``[Copy]`` 行、代码块标题行、
    工具卡片行；其余行为 ``None``（点击不报错，什么也不做）。
    """
    st = style or render.Style()
    w = max(10, int(width))
    text = str(message.text or "")
    rows: list[tuple[str, ChatAction | None]] = []

    if message.role == "user":
        body = render.render_user_message(text, copy_label=False, width=w, style=st)
        rows.extend((line, None) for line in body.splitlines())
        if text.strip():
            copy_line = st.faint(render._pad(render.COPY_LABEL, w, "right"))  # noqa: SLF001
            rows.append((copy_line, ChatAction(ACTION_COPY, text=message.copy_body)))
        return rows

    if message.role == "assistant":
        rows.extend((line, None) for line in _thinking_rows(message, w, st))
        # 代码块逐个登记复制文本：标题行（code_head）按顺序消费下一段代码。
        code_bodies = [
            block.body
            for block in render.split_markdown_blocks(text)
            if block.kind == "code"
        ]
        pending = list(code_bodies)
        for kind, line in render.render_assistant_rows(text, width=w, style=st):
            action: ChatAction | None = None
            if kind == render.ASSISTANT_ROW_CODE_HEAD and pending:
                action = ChatAction(ACTION_COPY, text=pending.pop(0))
            rows.append((line, action))
        if message.state == "error" or message.error:
            detail = message.error or text or "处理失败"
            for line in render.render_assistant_message(
                f"✗ {detail}", width=w, style=st
            ).splitlines():
                rows.append((line, None))
        return rows

    if message.role == "tool":
        toggle = ChatAction(ACTION_TOGGLE_TOOL, message_id=message.id)
        return [(line, toggle) for line in _tool_rows(message, w, st)]

    # system / 未知角色：次要色纯文本（首屏欢迎、命令输出）
    if not text.strip():
        return []
    return [
        (st.muted(render._truncate(line, w)), None)  # noqa: SLF001
        for line in render._wrap_text(text, w)  # noqa: SLF001
    ]


def message_lines(
    message: Message,
    width: int,
    style: render.Style | None = None,
) -> list[str]:
    """单条消息渲染成逐行 ANSI 文本（不含消息间空行）。"""
    return [line for line, _action in message_rows(message, width, style)]


def chat_rows(
    messages: Sequence[Message],
    width: int,
    style: render.Style | None = None,
) -> list[tuple[str, ChatAction | None]]:
    """整条消息列表渲染成 Chat 行 + 行级点击语义（消息之间空 1 行）。"""
    st = style or render.Style()
    w = max(10, int(width))
    blocks: list[list[tuple[str, ChatAction | None]]] = []
    for message in messages:
        block = message_rows(message, w, st)
        if block:
            blocks.append(block)
    out: list[tuple[str, ChatAction | None]] = []
    for index, block in enumerate(blocks):
        if index:
            out.append(("", None))
        out.extend(block)
    return out


def chat_lines(
    messages: Sequence[Message],
    width: int,
    style: render.Style | None = None,
) -> list[str]:
    """把整条消息列表渲染成 Chat 行（消息之间空 1 行）。"""
    return [line for line, _action in chat_rows(messages, width, style)]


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

    L3 行为入口（PT 层把鼠标事件翻成 :class:`ChatAction` 后调这里）：

    - :meth:`chat_rows`：逐行文本 + 行级点击语义；
    - :meth:`apply_action`：复制到剪贴板 / 切换工具卡片，返回状态文案；
    - :meth:`toggle_last_tool`：键盘备用（Ctrl+O）；
    - :attr:`status`：短暂提示（“已复制”），由 :meth:`status_rows` 拼到 Chat 尾部。
    """

    def __init__(
        self,
        transcript: Transcript,
        style: render.Style | None = None,
        *,
        header: HeaderProvider | None = None,
        footer: FooterProvider | None = None,
        copier: Callable[[str], bool] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.transcript = transcript
        self.style = style or render.Style()
        self._header = header
        self._footer = footer
        self._copy = copier
        self._clock = clock or time.monotonic
        #: 最后一次操作的状态文案（“已复制” / 失败原因）；过期自动隐藏。
        self.status: str = ""
        self.status_at: float = 0.0
        # 渲染缓存：Chat 一帧会被多个调用方读（片段、滚动位置、滚动条），
        # 按（版本号, 宽度, 状态）缓存一份，避免 spinner 每 120ms 重算全篇。
        self._rows_key: tuple[Any, ...] | None = None
        self._rows_cache: list[tuple[str, ChatAction | None]] = []

    def header(self, width: int) -> str:
        return self._header(width) if self._header is not None else ""

    def footer(self, width: int) -> str:
        return self._footer(width) if self._footer is not None else ""

    # -- Chat 内容 -------------------------------------------------------
    def chat_rows(self, width: int) -> list[tuple[str, ChatAction | None]]:
        """Chat 逐行文本 + 点击语义（含可能的“已复制”状态行）。"""
        active = bool(self.status) and (self._clock() - self.status_at) <= COPY_STATUS_TTL
        key = (self.transcript.revision, int(width), self.status if active else "")
        if key == self._rows_key:
            return list(self._rows_cache)
        rows = chat_rows(self.transcript.snapshot(), width, self.style)
        if active:
            rows = rows + self.status_rows(width)
        self._rows_key = key
        self._rows_cache = rows
        return list(rows)

    def chat_lines(self, width: int) -> list[str]:
        return [line for line, _action in self.chat_rows(width)]

    def status_rows(self, width: int) -> list[tuple[str, ChatAction | None]]:
        """短暂状态行（把 :attr:`status` 拼到 Chat 末尾）。"""
        if not self.status:
            return []
        if (self._clock() - self.status_at) > COPY_STATUS_TTL:
            return []
        line = self.style.faint(render._truncate(self.status, width))  # noqa: SLF001
        return [("", None), (line, None)]

    # -- 交互行为 -------------------------------------------------------
    def _copy_text(self, text: str) -> bool:
        """写入剪贴板（未注入 copier 时**现查** ``cli.clipboard.copy_text``）。

        现查而不是构造时绑定：便于运行期替换后端（测试/降级），也避免
        模块级长引用把 monkeypatch 屏蔽掉。
        """
        copy = self._copy if self._copy is not None else clipboard.copy_text
        payload = str(text or "")
        if not payload:
            return False
        return bool(copy(payload))

    def apply_action(self, action: ChatAction) -> str:
        """执行一行的点击语义，返回状态文案（不抛异常）。"""
        if action.kind == ACTION_TOGGLE_TOOL:
            self.toggle_tool(action.message_id)
            return ""
        ok = False
        try:
            ok = self._copy_text(action.text)
        except Exception:  # noqa: BLE001 - 剪贴板异常不影响界面
            ok = False
        self.status = COPY_OK_TEXT if ok else COPY_FAIL_TEXT
        self.status_at = self._clock()
        return self.status

    def toggle_tool(self, message_id: str) -> bool:
        """切换指定工具卡片的展开态（状态存在 ``Message.expanded``）。"""
        for message in self.transcript.snapshot():
            if message.id == message_id and message.is_tool:
                self.transcript.update(message_id, expanded=not message.expanded)
                return True
        return False

    def toggle_last_tool(self) -> bool:
        """键盘备用：切换**最后一条**工具卡片（Ctrl+O）。"""
        for message in reversed(self.transcript.snapshot()):
            if message.is_tool:
                self.transcript.update(message.id, expanded=not message.expanded)
                return True
        return False
