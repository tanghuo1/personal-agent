"""斜杠命令补全与交互输入绑定（MASTER-PLAN 2026-12-01 第 6 节 / 7.4）。

职责：
- :class:`CommandRegistry`：命令候选表的唯一来源，内置命令取自
  :data:`cli.commands.COMMAND_HELP`（与 ``/help`` 同源），并提供
  :func:`register_commands` 扩展位，后续 skills / prompts / MCP 追加候选项；
- :class:`CommandCompleter`：prompt_toolkit ``Completer`` 实现，负责触发条件
  （``/`` 开头、命令词阶段）与大小写不敏感子串过滤；
- :func:`build_key_bindings`：``Tab/Enter`` 选中、``Esc`` 关闭；``↑/↓`` 由
  prompt_toolkit ``Buffer.auto_up/auto_down`` 默认在补全菜单内移动；
- :func:`build_prompt_session`：创建带历史回溯与补全下拉的 ``PromptSession``。

本模块不做任何 I/O：不打印、不写文件、不读配置，可脱机单测。
prompt-toolkit 属声明依赖；若运行环境缺失，:mod:`cli.app` 延迟导入本模块时
捕获 ImportError，直接降级为裸 ``input()``（不影响一次性模式与离线脚本）。
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from functools import partial
from typing import Any, Iterable, Iterator, Mapping, Sequence, cast

# prompt-toolkit 是声明依赖（requirements.txt / pyproject.toml）。
# 缺失时的降级发生在 cli.app：它延迟导入本模块并捕获 ImportError，退回裸 input()。
# ``pyright: ignore[reportMissingImports]``：本机 pyright runner 解析不到已安装的
# prompt_toolkit（与 agent/llm.py 对 openai 的写法一致），不影响运行时导入。
from prompt_toolkit.application import Application  # pyright: ignore[reportMissingImports]
from prompt_toolkit.application.current import get_app  # pyright: ignore[reportMissingImports]
from prompt_toolkit.buffer import Buffer  # pyright: ignore[reportMissingImports]
from prompt_toolkit.completion import Completer, Completion  # pyright: ignore[reportMissingImports]
from prompt_toolkit.filters import Condition, has_completions  # pyright: ignore[reportMissingImports]
from prompt_toolkit.history import InMemoryHistory  # pyright: ignore[reportMissingImports]
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings  # pyright: ignore[reportMissingImports]
from prompt_toolkit.key_binding.defaults import load_key_bindings  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, VSplit, Window  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.containers import ConditionalContainer, DynamicContainer  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.dimension import Dimension as D  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.menus import CompletionsMenu  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.margins import (  # pyright: ignore[reportMissingImports]
    ConditionalMargin,
    ScrollbarMargin,
)
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor  # pyright: ignore[reportMissingImports]
from prompt_toolkit.mouse_events import MouseEventType  # pyright: ignore[reportMissingImports]
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession  # pyright: ignore[reportMissingImports]
from prompt_toolkit.styles import Style as PromptToolkitStyle  # pyright: ignore[reportMissingImports]

from .fragments import ansi_lines_to_fragments
from .l2layout import (
    LayoutPlan,
    ScreenContent,
    StaticScreenContent,
    clip_lines,
    plan_layout,
)

__all__ = [
    "CommandEntry",
    "CommandRegistry",
    "CommandCompleter",
    "ScreenHandle",
    "SpinnerAnimator",
    "build_app_key_bindings",
    "build_key_bindings",
    "build_prompt_application",
    "build_prompt_session",
    "default_registry",
    "register_commands",
    "reset_default_registry",
]

# 内置命令候选项来源（只读，与 /help 同源）。
_BUILTIN_SOURCE = "builtin"

# 底部工具栏开关：PERSONAL_AGENT_TOOLBAR=0 关闭（窄终端 / 不喜欢多一行的场景）。
_TOOLBAR_ENV = "PERSONAL_AGENT_TOOLBAR"
_FALSE_VALUES = {"0", "off", "false", "no"}

# 命令词长度上限：超过后不再弹补全，避免异常输入拖慢下拉。
_MAX_TOKEN_LEN = 64


# ---------------------------------------------------------------------------
# 命令候选表
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CommandEntry:
    """一条命令候选。

    属性：
        name: 不带前导 ``/`` 的命令名（``skill:foo``、``mcp__srv__prompt`` 同理）；
        description: 下拉第二列与 ``/help`` 展示的同一份说明；
        source: 来源标记（``builtin`` / ``skill`` / ``prompt`` / ``mcp``，便于排查）。
    """

    name: str
    description: str = ""
    source: str = _BUILTIN_SOURCE

    def __post_init__(self) -> None:
        cleaned = str(self.name or "").strip().lstrip("/")
        if not cleaned:
            raise ValueError("命令名不能为空")
        object.__setattr__(self, "name", cleaned)
        object.__setattr__(self, "description", str(self.description or "").strip())
        object.__setattr__(self, "source", str(self.source or _BUILTIN_SOURCE).strip())

    @property
    def display_name(self) -> str:
        """下拉第一列展示文本（带前导斜杠）。"""
        return f"/{self.name}"


EntryLike = CommandEntry | str | Sequence[Any] | Mapping[str, Any]


def _coerce(entry: EntryLike) -> CommandEntry:
    """把多种写法归一为 :class:`CommandEntry`。

    支持 ``CommandEntry``、纯命令名 ``"skill:foo"``、``(name, description)``
    二元组（可带第三项 source）、以及带 ``name``/``description`` 的映射。
    """
    if isinstance(entry, CommandEntry):
        return entry
    if isinstance(entry, str):
        return CommandEntry(entry)
    if isinstance(entry, Mapping):
        name = entry.get("name") or entry.get("command") or ""
        description = entry.get("description") or entry.get("help") or ""
        source = entry.get("source") or _BUILTIN_SOURCE
        return CommandEntry(str(name), str(description), str(source))
    if isinstance(entry, Sequence):
        if not entry:
            raise ValueError("命令候选不能是空序列")
        name = entry[0]
        description = entry[1] if len(entry) > 1 else ""
        source = entry[2] if len(entry) > 2 else _BUILTIN_SOURCE
        return CommandEntry(str(name), str(description), str(source))
    raise TypeError(f"无法识别的命令候选：{entry!r}")


class CommandRegistry:
    """命令候选表（插入顺序稳定，重名后注册覆盖前注册）。"""

    def __init__(self, entries: Iterable[EntryLike] | None = None) -> None:
        self._entries: dict[str, CommandEntry] = {}
        if entries:
            self.register(entries)

    # -- 写入 ---------------------------------------------------------
    def register(self, entries: EntryLike | Iterable[EntryLike]) -> list[CommandEntry]:
        """注册一批候选，返回本次生效的条目。

        参数：单个候选或候选可迭代对象；重名命令以最后一次注册为准。
        """
        items = [entries] if _is_single_entry(entries) else list(entries)  # type: ignore[arg-type]
        added: list[CommandEntry] = []
        for item in items:
            entry = _coerce(item)  # type: ignore[arg-type]
            self._entries[entry.name.lower()] = entry
            added.append(entry)
        return added

    # 语义别名：后续 skills / prompts / MCP 侧统一调用这个名字。
    register_commands = register

    def unregister(self, name: str) -> bool:
        """删除一条候选，返回是否真的删除了。"""
        return self._entries.pop(str(name or "").strip().lstrip("/").lower(), None) is not None

    def clear(self) -> None:
        """清空候选表（主要给单测与热重载用）。"""
        self._entries.clear()

    # -- 读取 ---------------------------------------------------------
    def entries(self) -> list[CommandEntry]:
        """按注册顺序返回全部候选。"""
        return list(self._entries.values())

    def names(self) -> list[str]:
        """按注册顺序返回全部命令名（不带斜杠）。"""
        return [entry.name for entry in self._entries.values()]

    def find(self, name: str) -> CommandEntry | None:
        """按命令名精确查找（大小写不敏感）。"""
        return self._entries.get(str(name or "").strip().lstrip("/").lower())

    def search(self, needle: str = "") -> list[CommandEntry]:
        """大小写不敏感子串过滤：先匹命令名，再匹描述；前缀命中排在前面。

        参数：needle 为用户已输入的命令词（不含前导 ``/``）。
        返回：匹配的候选列表（同为前缀命中时保持注册顺序）。
        """
        text = str(needle or "").strip().lower()
        prefix_hits: list[CommandEntry] = []
        other_hits: list[CommandEntry] = []
        for entry in self._entries.values():
            name = entry.name.lower()
            if text in name:
                (prefix_hits if name.startswith(text) else other_hits).append(entry)
            elif text and text in entry.description.lower():
                other_hits.append(entry)
        return prefix_hits + other_hits

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[CommandEntry]:
        return iter(self._entries.values())

    def __contains__(self, name: object) -> bool:
        return self.find(str(name)) is not None if isinstance(name, str) else False


def _is_single_entry(value: Any) -> bool:
    """判断入参是单条候选还是一批候选。"""
    if isinstance(value, (CommandEntry, str, Mapping)):
        return True
    if isinstance(value, Sequence):
        # ("help", "说明") 是单条；[("help", "说明"), ...] 是批量。
        return bool(value) and isinstance(value[0], str)
    return False


_DEFAULT_REGISTRY: CommandRegistry | None = None


def default_registry() -> CommandRegistry:
    """默认候选表：内置命令与 ``/help`` 同源（``COMMAND_HELP``）。"""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        registry = CommandRegistry()
        # 延迟导入：cli.commands 依赖 agent.config，避免模块导入期连锁失败。
        from .commands import COMMAND_HELP

        registry.register(COMMAND_HELP)
        _DEFAULT_REGISTRY = registry
    return _DEFAULT_REGISTRY


def register_commands(
    entries: EntryLike | Iterable[EntryLike],
    registry: CommandRegistry | None = None,
) -> list[CommandEntry]:
    """扩展位：向默认候选表追加命令（skills / prompts / MCP prompts 后续调用）。

    参数：候选（同 :meth:`CommandRegistry.register` 的入参）；registry 为空时写入
    默认表（即 REPL 补全使用的表）。返回本次生效的候选条目。
    """
    return (registry if registry is not None else default_registry()).register(entries)


def reset_default_registry() -> None:
    """重建默认候选表（仅供单测与热重载使用）。"""
    global _DEFAULT_REGISTRY
    _DEFAULT_REGISTRY = None


# ---------------------------------------------------------------------------
# 补全器
# ---------------------------------------------------------------------------
class CommandCompleter(Completer):
    """斜杠命令补全器：只要用户还在输入命令词（首个空格之前）就弹下拉。"""

    def __init__(self, registry: CommandRegistry | None = None) -> None:
        self.registry = registry if registry is not None else default_registry()

    # -- 触发条件 -----------------------------------------------------
    def active_token(self, text_before_cursor: str) -> str | None:
        """返回当前正在输入的命令词（不含前导 ``/``）；不该弹补全时返回 ``None``。

        规则（第 6.4 节）：
        - 必须以 ``/`` 开头；
        - 命令词阶段才弹：出现空白（已进入参数态）即不再弹；
        - 已经输入完整命令名时不再弹，保证回车能直接执行该命令。
        """
        text = str(text_before_cursor or "")
        stripped = text.lstrip()
        if not stripped.startswith("/"):
            return None
        token = stripped[1:]
        if len(token) > _MAX_TOKEN_LEN:
            return None
        if any(char.isspace() for char in token):
            # 参数态（``/model gpt``）或换行输入：不弹补全。
            return None
        if self.registry.find(token) is not None:
            # 完整命令名已在输入框中：交给回车执行，避免"再确认一次"。
            return None
        return token

    # -- prompt_toolkit 接口 ------------------------------------------
    def get_completions(self, document: Any, complete_event: Any = None) -> Iterator[Completion]:
        """产出补全候选；``Completion.text`` 只含命令名，斜杠保留在输入框里。"""
        token = self.active_token(getattr(document, "text_before_cursor", ""))
        if token is None:
            return
        for entry in self.registry.search(token):
            yield Completion(
                text=entry.name,
                start_position=-len(token),
                display=entry.display_name,
                display_meta=entry.description,
            )


# ---------------------------------------------------------------------------
# prompt_toolkit 会话 / 键绑定
# ---------------------------------------------------------------------------
def _toolbar_text() -> str:
    """底部工具栏文案（一行提示，不影响输入框内容）。"""
    return " / 斜杠命令 · ↑↓ 选择 · Tab/Enter 确认 · Esc 关闭 · Ctrl+D 退出 "


def toolbar_enabled() -> bool:
    """底部工具栏是否启用；默认启用，``PERSONAL_AGENT_TOOLBAR=0`` 关闭。"""
    raw = os.environ.get(_TOOLBAR_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSE_VALUES


def _apply_selected(buffer: Any) -> None:
    """选中当前高亮的候选（无高亮时取第一条），并关闭下拉。"""
    state = getattr(buffer, "complete_state", None)
    if state is None:
        return
    completion = getattr(state, "current_completion", None)
    if completion is None:
        completions = list(getattr(state, "completions", ()) or ())
        completion = completions[0] if completions else None
    if completion is None:
        buffer.cancel_completion()
        return
    buffer.apply_completion(completion)


def build_key_bindings() -> KeyBindings:
    """补全相关键位：Tab/Enter 选中、Esc 关闭（↑/↓ 用默认的菜单上下移动）。"""
    bindings = KeyBindings()

    @bindings.add("tab", filter=has_completions)
    def _select_by_tab(event: Any) -> None:
        """Tab：确认高亮候选（无高亮时取第一条）。"""
        _apply_selected(event.current_buffer)

    @bindings.add("enter", filter=has_completions)
    def _select_by_enter(event: Any) -> None:
        """Enter：下拉打开时先确认候选；再按一次 Enter 才执行命令。"""
        _apply_selected(event.current_buffer)

    @bindings.add("escape", filter=has_completions)
    def _close_by_escape(event: Any) -> None:
        """Esc：关闭下拉并保留已输入文本。"""
        event.current_buffer.cancel_completion()

    return bindings


def build_app_key_bindings() -> KeyBindings:
    """输入控件的键位：补全键位 + Ctrl+C 中断 + Ctrl+D 退出。

    与 :func:`build_key_bindings` 的区别：多出 PromptSession 同款的
    Ctrl+C（中断）与 Ctrl+D（空输入时退出）——裸 ``Application`` 默认没有这两个。
    """
    bindings = build_key_bindings()

    @bindings.add("c-c")
    def _interrupt(event: Any) -> None:
        """Ctrl+C：中断当前输入（REPL 捕获 KeyboardInterrupt 后退出）。"""
        event.app.exit(exception=KeyboardInterrupt(), style="class:aborting")

    @bindings.add("c-d", filter=Condition(lambda: not _current_buffer_text()))
    def _eof(event: Any) -> None:
        """Ctrl+D：输入为空时退出（REPL 捕获 EOFError 后退出）。"""
        event.app.exit(exception=EOFError(), style="class:exiting")

    return bindings


def build_prompt_session(
    registry: CommandRegistry | None = None,
    *,
    history: Any = None,
    toolbar: bool | None = None,
) -> PromptSession:
    """创建 REPL 用的 ``PromptSession``（补全 + 历史 + 可选底部工具栏）。

    参数：
        registry 为命令候选表（默认取 :func:`default_registry`）；
        history 为历史对象（默认进程内 ``InMemoryHistory``，由 ↑/↓ 回溯）；
        toolbar 为底部工具栏开关（默认取 :func:`toolbar_enabled`）。
    返回：``PromptSession`` 实例。

    .. note::
        L1 起 REPL 改用 :func:`build_prompt_application`（输入框就是真实控件）；
        本函数保留给旧调用点与既有回归用例。
    """
    if toolbar is None:
        toolbar = toolbar_enabled()
    return PromptSession(
        completer=CommandCompleter(registry),
        complete_while_typing=True,
        complete_style=CompleteStyle.COLUMN,
        key_bindings=build_key_bindings(),
        history=history if history is not None else InMemoryHistory(),
        reserve_space_for_menu=8,
        bottom_toolbar=_toolbar_text if toolbar else None,
    )


# ---------------------------------------------------------------------------
# v3 L1：真实输入控件（圆角输入框 + 贴边补全菜单 + 底部工具栏）
# ---------------------------------------------------------------------------
# 旧实现是“先 print 一个静态框，再调用 prompt_toolkit.prompt()”：真实输入行、
# 补全菜单与工具栏都落在静态框的下面，看起来像消息掉到框外。本节把输入框本身
# 做成 prompt_toolkit 控件：Frame 里就是 BufferControl，补全菜单用 FloatContainer
# 挂在输入控件正下方，底部工具栏与输入框属于同一个 Application。

# 圆角框字符（v3 8.1）。
_FRAME_TOP_LEFT = "╭"
_FRAME_TOP_RIGHT = "╮"
_FRAME_BOTTOM_LEFT = "╰"
_FRAME_BOTTOM_RIGHT = "╯"
_FRAME_HORIZONTAL = "─"
_FRAME_VERTICAL = "│"
# 圆角框左侧缩进（v3 8.1：左缩进 2 列）。
_EDITOR_LEFT_INSET = 2
# 圆角框占用的行数（顶边框 + 输入行 + 底边框）。
_FRAME_ROWS = 3
# 补全菜单最多显示的行数。
_MENU_MAX_ROWS = 16
# Chat 右侧滚动条占用的列数（L3：内容超出时才显示，行宽固定预留）。
_SCROLLBAR_COLUMNS = 1
# 输入框提示符（accent 色）。
_EDITOR_PROMPT = "> "


def _app_style() -> PromptToolkitStyle | None:
    """prompt_toolkit 样式：边框与提示符走 accent 令牌；无颜色时用默认样式。"""
    rules: list[tuple[str, str]] = []
    try:
        from . import theme
        from .render import color_enabled

        if color_enabled():
            rules = [
                ("frame.border", theme.hex_of("accent")),
                ("editor.prompt", theme.hex_of("accent")),
                ("editor.placeholder", theme.hex_of("muted")),
                ("editor.working", theme.hex_of("accent")),
                ("toolbar.text", theme.hex_of("muted")),
                # L3 滚动条（v3 3.1：轨道 border_muted、滑块 accent）。
                ("scrollbar.background", theme.hex_of("border_muted")),
                ("scrollbar.button", theme.hex_of("accent")),
                ("scrollbar.arrow", theme.hex_of("dim")),
            ]
    except Exception:  # noqa: BLE001 - 主题不可用时用默认样式
        rules = []
    return PromptToolkitStyle(rules)


def _rounded_frame(
    body: Any,
    *,
    style: str = "class:frame.border",
    title: Any = None,
    bottom: bool = True,
) -> Any:
    """用圆角边框（╭ ╮ ╰ ╯ ─）包裹输入控件（v3 8.1）。

    ``title`` 为可选的上边框标题（str 或 ``() -> str`` 可调用对象）：
    L2.4 用它把 working spinner（``⠋ working``）嵌进顶边框，空闲时返回空串，
    标题窗口宽度收敛为 0，边框总宽不变。
    ``bottom=False`` 时不画下边框（紧凑框 = 上边框 + 输入行，共 2 行）：
    SPEC 4.1 要求 ``H = 20`` 时 Editor >= 2 且 Chat >= 3，完整框（3 行）
    会把 Chat 压到 2 行，因此该档位用紧凑框。
    """
    fill = partial(Window, style=style)
    inset = partial(Window, width=_EDITOR_LEFT_INSET, char=" ")

    def _title_text() -> str:
        value = title() if callable(title) else title
        return str(value or "")

    top_parts: list[Any] = [
        inset(),
        fill(width=1, height=1, char=_FRAME_TOP_LEFT),
        fill(char=_FRAME_HORIZONTAL),
    ]
    if title is not None:
        # 标题窗口宽度跟随文本（空串时 0 列），两侧横线均分剩余列。
        top_parts.append(
            Window(
                FormattedTextControl(_title_text),
                height=1,
                width=lambda: D.exact(len(_title_text())),
                style="class:editor.working",
                dont_extend_width=True,
            )
        )
        top_parts.append(fill(char=_FRAME_HORIZONTAL))
    top_parts.append(fill(width=1, height=1, char=_FRAME_TOP_RIGHT))
    top = VSplit(top_parts, height=1)
    middle = VSplit(
        [
            inset(),
            fill(width=1, char=_FRAME_VERTICAL),
            Window(width=1, char=" "),
            DynamicContainer(lambda: body),
            fill(width=1, char=_FRAME_VERTICAL),
        ],
        padding=0,
    )
    bottom_border = VSplit(
        [
            inset(),
            fill(width=1, height=1, char=_FRAME_BOTTOM_LEFT),
            fill(char=_FRAME_HORIZONTAL),
            fill(width=1, height=1, char=_FRAME_BOTTOM_RIGHT),
        ],
        height=1,
    )
    if bottom:
        return HSplit([top, middle, bottom_border])
    # 紧凑框（H=20）：只有上边框 + 输入行，共 2 行。
    return HSplit([top, middle])


def _placeholder_processor(buffer: Buffer, text: str) -> ConditionalProcessor:
    """空输入时在光标后显示 placeholder（dim）。"""
    if not str(text or "").strip():
        return ConditionalProcessor(
            processor=AfterInput(lambda: ""),
            filter=Condition(lambda: False),
        )
    return ConditionalProcessor(
        processor=AfterInput(lambda: [("class:editor.placeholder", str(text))]),
        filter=Condition(lambda: buffer.text == ""),
    )


def _accept_buffer(buffer: Buffer) -> bool:
    """Enter 提交：记录历史并退出 Application，返回输入文本。"""
    try:
        buffer.append_to_history()
    except Exception:  # noqa: BLE001 - 历史写入失败不影响提交
        pass
    try:
        app = get_app()
    except Exception:  # noqa: BLE001 - 不在 Application 内时忽略
        app = None
    if app is not None:
        app.exit(result=buffer.document.text)
    return True  # 保留文本（下一轮由调用方 reset）


def _menu_rows() -> int:
    """当前补全菜单占用的行数（0 = 未打开）。"""
    try:
        app = get_app()
    except Exception:  # noqa: BLE001 - 不在 Application 内时无菜单
        return 0
    state = getattr(app.current_buffer, "complete_state", None)
    completions = list(getattr(state, "completions", ()) or ())
    if not completions:
        return 0
    return max(1, min(_MENU_MAX_ROWS, len(completions)))


def _current_buffer_text() -> str:
    """当前 Application 的输入框文本（不在 Application 内时返回空串）。"""
    try:
        return str(get_app().current_buffer.text or "")
    except Exception:  # noqa: BLE001 - 不在 Application 内时按空处理
        return ""


# ---------------------------------------------------------------------------
# L2.1：四段全屏布局（Header / Chat / Footer / Editor）
# ---------------------------------------------------------------------------
# 与上面的行内控件共用同一个 Application 构造入口（build_prompt_application）：
# `full_screen=True` 时把 Layout 换成四段 HSplit，编辑器仍复用 `_rounded_frame`
# + BufferControl + 补全菜单；非 TTY / 管道 / 一次性模式永远走行内或裸 input()。


def _measure_size(size: tuple[int, int] | None) -> tuple[int, int]:
    """终端尺寸（宽度只在顶层算一次，SPEC 4.2）。

    ``size`` 显式给出时直接用（单测固定尺寸，不读真实终端）；否则读一次
    ``cli.render.terminal_width()`` / ``terminal_height()``，四段共享结果。
    """
    if size is not None:
        return max(20, int(size[0])), max(4, int(size[1]))
    from . import render as render_module

    return (
        max(20, int(render_module.terminal_width())),
        max(4, int(render_module.terminal_height())),
    )


class SpinnerAnimator:
    """working spinner 帧推进器（L3：10 帧 / 120ms / 后台计时线程）。

    设计要点（SPEC-UI-replica-v3 14.3 待核对项 3 + 本任务约定）：

    - 帧序列固定在 :data:`cli.render.SPINNER_FRAMES`（``⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏``）；
    - 每 120ms 推一帧，并且**通过工作线程 + ``call_soon_threadsafe`` 请求重绘**
      （工作线程不直接碰 prompt_toolkit 控件：SPEC 3.5 / REVIEW 7.5）；
    - 线程只在 ``busy`` 为真时存在：:meth:`ensure_running` 在主线程（每次重绘前）
      调一次，空闲时自动停掉；测试可以不启动线程直接调 :meth:`tick`。

    参数：
        busy: ``() -> bool``，本轮是否在跑；
        request_redraw: ``() -> None``，跨线程请求重绘（内部用 ``call_soon_threadsafe``）；
        frames: 帧字符串（缺省 :data:`cli.render.SPINNER_FRAMES`）；
        interval: 帧间隔秒数（缺省 0.120）；
        can_run: ``() -> bool``，界面是否真的在跑（Application 未 ``run()``
            时不起线程，避免 headless 测试/静态渲染泄漏后台线程）。
    """

    def __init__(
        self,
        busy: Any,
        request_redraw: Any = None,
        *,
        frames: str = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
        interval: float = 0.120,
        can_run: Any = None,
    ) -> None:
        self._busy = busy
        self._request_redraw = request_redraw
        self._can_run = can_run
        self.frames = frames or "⠋"
        self.interval = max(0.01, float(interval))
        self._lock = threading.Lock()
        self._index = 0
        self._generation = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- 帧 ---------------------------------------------------------------
    @property
    def index(self) -> int:
        """当前帧序号。"""
        with self._lock:
            return self._index

    def char(self) -> str:
        """当前帧字符。"""
        with self._lock:
            return self.frames[self._index % len(self.frames)]

    def tick(self) -> str:
        """推进一帧并返回新字符（线程与单测共用）。"""
        with self._lock:
            self._index = (self._index + 1) % len(self.frames)
            return self.frames[self._index]

    def reset(self) -> None:
        """回到首帧（spinner 停后重新开始时用）。"""
        with self._lock:
            self._index = 0

    def label(self) -> str:
        """Editor 顶边框文案：忙碌时 ``⠙ working``，空闲时空串。"""
        if not self.is_busy():
            return ""
        return f"{self.char()} working"

    # -- 线程 -------------------------------------------------------------
    def is_busy(self) -> bool:
        """状态源包一层：异常按空闲处理（不拆界面）。"""
        provider = self._busy
        try:
            value = provider() if callable(provider) else provider
        except Exception:  # noqa: BLE001 - 状态源异常不影响重绘
            return False
        return bool(value)

    def ensure_running(self) -> None:
        """忙碌且无线程时启动计时线程；空闲时停掉（幂等，只主线程调）。"""
        if not self.is_busy() or not self.can_run():
            self.stop()
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._generation += 1
            generation = self._generation
            thread = threading.Thread(
                target=self._run, args=(generation,), name="l3-spinner", daemon=True
            )
            self._thread = thread
        thread.start()

    def can_run(self) -> bool:
        """现在可以起线程吗（缺省总是可以；界面未运行时注入的守卫返回假）。"""
        check = self._can_run
        if check is None:
            return True
        try:
            return bool(check())
        except Exception:  # noqa: BLE001 - 守卫异常按“不能跑”处理
            return False

    def stop(self) -> None:
        """请求计时线程退出（不 join：线程只等一个 interval 就结束）。"""
        with self._lock:
            self._generation += 1
            self._stop.set()

    @property
    def running(self) -> bool:
        """计时线程是否在跑（证据/测试用）。"""
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def _run(self, generation: int) -> None:
        """计时循环：120ms 一帧，帧变了才请求重绘（空闲/换代就退出）。"""
        try:
            while not self._stop.wait(self.interval):
                if generation != self._generation or not self.is_busy():
                    break
                self.tick()
                self._redraw()
        finally:
            with self._lock:
                if generation == self._generation:
                    self._thread = None

    def _redraw(self) -> None:
        callback = self._request_redraw
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001 - 重绘失败不能把计时线程炸掉
            logging.getLogger(__name__).debug("spinner 重绘请求失败", exc_info=True)


def _redraw_from_thread(app: Any) -> None:
    """跨线程请求重绘：``loop.call_soon_threadsafe(app.invalidate)``。

    Application 还没跑（``app.loop`` 为空）或已关闭时直接跳过：没有界面要画，
    也不应该从工作线程直接碰控件（SPEC 3.5）。
    """
    if app is None:
        return
    invalidate = getattr(app, "invalidate", None)
    if not callable(invalidate):
        return
    loop = getattr(app, "loop", None)
    is_running = getattr(loop, "is_running", None)
    if loop is None or not callable(is_running) or not is_running():
        return
    try:
        loop.call_soon_threadsafe(invalidate)
    except RuntimeError:  # 事件循环刚关掉：这一帧丢掉就行
        return


class ScreenHandle:
    """全屏 Application 与主循环之间的窄接口（``on_submit`` 回调收到的句柄）。

    主循环只通过这里的三件事驱动屏幕：

    - :attr:`buffer`：输入框 Buffer（清空/读取文本）；
    - :meth:`invalidate`：主线程重绘（工作线程必须先 ``call_soon_threadsafe``）；
    - :meth:`exit`：请求退出 Application（``/exit``、Ctrl+D 语义）。
    布局尺寸/分段可通过 :attr:`plan` / :meth:`size` 查到（测试与证据用）。
    """

    def __init__(self) -> None:
        self._app: Any = None
        self._buffer: Buffer | None = None
        self._layout: _FullScreenLayout | None = None

    # -- 绑定（build_prompt_application 内部一次）--------------------------
    def bind(self, app: Any, buffer: Buffer, layout: _FullScreenLayout) -> None:
        """绑定 Application / Buffer / 布局对象（内部接口）。"""
        self._app = app
        self._buffer = buffer
        self._layout = layout

    @property
    def buffer(self) -> Buffer | None:
        """输入框 Buffer（未绑定时 ``None``）。"""
        return self._buffer

    @property
    def plan(self) -> LayoutPlan:
        """当前布局分段（未绑定时按 80x24 估算，便于离线断言）。"""
        return self._layout.plan if self._layout is not None else plan_layout(80, 24)

    def size(self) -> tuple[int, int]:
        """当前屏幕尺寸 ``(列, 行)``。"""
        if self._layout is None:
            return (80, 24)
        return (self._layout.width, self._layout.height)

    def invalidate(self) -> None:
        """请求重绘（只能在主线程调用；工作线程用 ``call_soon_threadsafe``）。"""
        app = self._app
        if app is not None:
            app.invalidate()

    def exit(self, result: Any = None) -> None:
        """请求退出 Application（等价 Ctrl+D / ``/exit``）。"""
        app = self._app
        if app is not None:
            app.exit(result=result)


class _FullScreenLayout:
    """四段布局的几何与内容装配（宽度只算一次，四段共享）。

    - :attr:`plan` 是唯一的行数来源（见 :func:`cli.l2layout.plan_layout`）；
    - Header / Footer 按固定行数裁剪/补空，超出部分不挤占 Chat；
    - Chat 行数扣除补全菜单占用的行数（菜单用 Float 画在 Footer 上方的空位）。
    """

    def __init__(
        self,
        screen: ScreenContent,
        size: tuple[int, int] | None = None,
        busy: Any = None,
    ) -> None:
        self.screen = screen
        self._fixed_size = size
        self._busy = busy
        #: L3 spinner 帧推进器（由 ``_build_full_screen_application`` 注入）。
        self.spinner: SpinnerAnimator | None = None
        width, height = _measure_size(size)
        self.width = width
        self.height = height
        self.plan = plan_layout(width, height)

    def busy(self) -> bool:
        """本轮是否在跑（L2.4：Editor 顶边框 spinner / 状态行 working）。"""
        provider = self._busy
        if provider is None:
            return False
        try:
            value = provider() if callable(provider) else provider
        except Exception:  # noqa: BLE001 - 状态源异常不影响重绘
            return False
        return bool(value)

    @property
    def fixed_size(self) -> tuple[int, int] | None:
        """显式固定的尺寸（单测）；``None`` 表示跟随真实终端。"""
        return self._fixed_size

    def resize(
        self,
        width: int | None = None,
        height: int | None = None,
    ) -> LayoutPlan:
        """重算尺寸与分段（``on_resize`` 调用）。

        不传参数时重新测量终端（显式 ``size`` 时沿用该尺寸）；传参时用给定尺寸
        （单测直接验证降级分支）。
        """
        if width is None or height is None:
            new_width, new_height = _measure_size(self._fixed_size)
            width = new_width if width is None else width
            height = new_height if height is None else height
        self.width = max(20, int(width))
        self.height = max(4, int(height))
        self.plan = plan_layout(self.width, self.height)
        return self.plan

    def header_lines(self) -> list[str]:
        """Header 精确行数（不足补空行，超出裁掉尾部）。"""
        return clip_lines(
            self.screen.header(self.width).splitlines(),
            self.plan.header_height,
        )

    @property
    def chat_width(self) -> int:
        """Chat 渲染宽度：**预留给右侧滚动条 1 列**（v3 10 / L3 滚动条）。

        滚动条只在内容超出时可显示，但行宽固定预留：否则滚动条一出现就会
        把每行右边界顶掉 1 列（``[Copy]`` 标签会被切）。
        """
        return max(10, self.width - _SCROLLBAR_COLUMNS)

    def chat_overflow(self) -> bool:
        """Chat 内容是否超出可见行数（滚动条据此自动隐藏）。"""
        return len(self.chat_lines()) > self.chat_visible_rows()

    def working_label(self) -> str:
        """Editor 顶边框工作态文案（顺带推进 spinner 线程，L3）。"""
        if not self.busy():
            return ""
        spinner = self.spinner
        if spinner is None:
            return "⠋ working"
        spinner.ensure_running()
        return spinner.label()

    def footer_lines(self) -> list[str]:
        """Footer 精确行数（不足补空行，超出裁掉尾部）。"""
        return clip_lines(
            self.screen.footer(self.width).splitlines(),
            self.plan.footer_height,
        )

    def chat_lines(self) -> list[str]:
        """Chat 全部文本行（滚动到底由 ``get_vertical_scroll`` 负责）。"""
        return list(self.screen.chat_lines(self.chat_width))

    def chat_visible_rows(self) -> int:
        """Chat 可见行数（扣掉补全菜单占用的行数）。

        SPEC 4.1 允许 ``14 <= H < 20`` 时 Chat = 0（不为负即可）；布局层按
        ``max(0, ...)`` 收口，不再强行拉成 1 行，否则四段之和会超过终端高度。
        """
        return max(0, self.plan.chat_height - _menu_rows())


def _formatted_lines(lines: Any) -> Any:
    """把“逐行 ANSI 文本”回调包成 ``FormattedTextControl`` 能吃的来源。

    ``cli.fragments`` 保持纯字符串转换（不 import prompt_toolkit），这里把返回值
    标注成 PT 的 ``OneStyleAndTextTuple`` 列表，避免递归别名在类型检查里对不上
    （运行时就是普通 ``[(style, text), ...]``）。
    """
    from typing import cast

    from prompt_toolkit.formatted_text import (  # pyright: ignore[reportMissingImports]
        OneStyleAndTextTuple,
    )

    return lambda: cast(list[OneStyleAndTextTuple], ansi_lines_to_fragments(lines()))


def _chat_scroll(window: Any, layout: _FullScreenLayout) -> int:
    """Chat 纵向滚动位置：始终贴底（追加消息后滚到底，SPEC 5.2）。

    行数由我们自己的内容层算（``wrap_lines=False``，渲染前置已按宽度折行），
    因此不依赖 prompt_toolkit 的二次换行估算；可见高度优先取上一帧的
    ``render_info.window_height``，首帧回退布局计划值。
    """
    total = len(layout.chat_lines())
    info = getattr(window, "render_info", None)
    visible = getattr(info, "window_height", None)
    if not isinstance(visible, int) or visible <= 0:
        visible = layout.chat_visible_rows()
    return max(0, total - visible)


class _ChatTextControl(FormattedTextControl):
    """Chat 只读控件 + 整行点击区域（L3 鼠标 Copy / 工具折叠卡）。

    为什么不用片段 3 元组 handler：prompt_toolkit 会把鼠标事件坐标翻译成控件内容
    坐标（``position.y`` = 含滚动偏移的**内容行号**），所以用行号查表更直接，
    片段保持 ``(style, text)`` 二元组（静态渲染、既有断言与缓存都不受影响）。

    参数：
        action_at: ``(row_index) -> ChatAction | None``，该行的点击语义；
        on_action: ``(ChatAction) -> None``，命中后执行并请求重绘。
    """

    def __init__(
        self,
        text: Any = "",
        *,
        action_at: Any = None,
        on_action: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(text, **kwargs)
        self._action_at = action_at
        self._on_action = on_action

    def mouse_handler(self, mouse_event: Any) -> Any:
        """鼠标点击：命中行区域就执行动作；其余事件交回基类（不报错）。"""
        lookup = self._action_at
        trigger = self._on_action
        if (
            lookup is not None
            and trigger is not None
            and getattr(mouse_event, "event_type", None) == MouseEventType.MOUSE_UP
        ):
            action = None
            try:
                action = lookup(int(mouse_event.position.y))
            except Exception:  # noqa: BLE001 - 坐标异常按“点空白”处理
                action = None
            if action is not None:
                trigger(action)
                return None
        return super().mouse_handler(mouse_event)


def _chat_action_lookup(screen: Any, layout: _FullScreenLayout) -> Any:
    """行号 → ``ChatAction`` 查表函数（屏幕无 ``chat_rows`` 时返回 ``None``）。"""
    rows_provider = getattr(screen, "chat_rows", None)
    if not callable(rows_provider):
        return None

    def _lookup(row_index: int) -> Any:
        rows: Sequence[Any] = cast("Sequence[Any]", rows_provider(layout.chat_width))
        if 0 <= row_index < len(rows):
            return rows[row_index][1]
        return None

    return _lookup


def _chat_action_apply(screen: Any, redraw: Any) -> Any:
    """执行 ``ChatAction`` 并请求重绘（“已复制”提示靠重绘后的状态行显示）。"""

    def _apply(action: Any) -> None:
        apply = getattr(screen, "apply_action", None)
        if callable(apply):
            try:
                apply(action)
            except Exception:  # noqa: BLE001 - 点击失败不拆界面
                logging.getLogger(__name__).exception("Chat 点击处理失败")
        redraw()

    return _apply


def _accept_screen(
    buffer: Buffer,
    handle: ScreenHandle,
    on_submit: Any,
) -> bool:
    """全屏模式的 Enter 提交：交给 ``on_submit`` 且不退出 Application。

    没有 ``on_submit``（纯读取场景）时保持行内控件的语义：提交即退出并
    把文本作为 ``Application.run()`` 的返回值。
    """
    text = buffer.document.text
    try:
        buffer.append_to_history()
    except Exception:  # noqa: BLE001 - 历史写入失败不影响提交
        pass
    buffer.reset()
    if on_submit is None:
        handle.exit(result=text)
        return True
    try:
        on_submit(text, handle)
    except (EOFError, KeyboardInterrupt):
        raise
    except Exception:  # noqa: BLE001 - 单次提交失败不拆掉整个界面
        logging.getLogger(__name__).exception("全屏输入提交处理失败")
    return True


def _build_full_screen_application(
    *,
    registry: CommandRegistry | None,
    history: Any,
    placeholder: str,
    prompt: str,
    input: Any,
    output: Any,
    screen: ScreenContent,
    on_submit: Any,
    size: tuple[int, int] | None,
    busy: Any = None,
) -> Application[str]:
    """构建四段全屏 Application（Header / Chat / Footer / Editor）。

    - 宽度只在 :class:`_FullScreenLayout` 构造时算一次（SPEC 4.2），
      Header / Chat / Footer 都吃同一个 ``plan.width``；
    - Header / Footer 复用 ``cli.render`` 的字符串渲染器，经
      :mod:`cli.fragments` 转成 prompt_toolkit 片段（R2 片段契约）；
    - Chat 是只读 ``FormattedTextControl``（不冒充编辑器，禁 7.1 第 1 条）；
    - Editor 仍是 ``BufferControl`` + 圆角框，补全菜单占 Footer 上方一行段；
      ``busy`` 为真时顶边框嵌 ``⠋ working``（L2.4 spinner），结束后自动清除；
    - ``before_render`` 对比输出尺寸、变化时重算分段（等效 on_resize + invalidate）；
    - ``mouse_support=True`` 与 ``full_screen=True`` 按 SPEC 3.3 骨架设置。
    """
    from .messages import COPY_STATUS_TTL
    from .render import SPINNER_FRAMES, SPINNER_INTERVAL_S

    layout = _FullScreenLayout(screen, size, busy)
    handle = ScreenHandle()
    holder: dict[str, Any] = {}

    def _redraw_now() -> None:
        """主线程重绘 + 为“已复制”提示排一个 TTL 到期重绘。"""
        app_ref = holder.get("app")
        invalidate = getattr(app_ref, "invalidate", None)
        if not callable(invalidate):
            return
        invalidate()
        loop = getattr(app_ref, "loop", None)
        call_later = getattr(loop, "call_later", None)
        if not callable(call_later):
            return
        try:
            call_later(COPY_STATUS_TTL + 0.1, invalidate)
        except Exception:  # noqa: BLE001 - 事件循环已关：提示就留在屏上
            return

    layout.spinner = SpinnerAnimator(
        layout.busy,
        lambda: _redraw_from_thread(holder.get("app")),
        frames=SPINNER_FRAMES,
        interval=SPINNER_INTERVAL_S,
        # 界面没 run()（静态渲染 / headless 测试）不起后台线程。
        can_run=lambda: bool(getattr(holder.get("app"), "is_running", False)),
    )

    buffer = Buffer(
        completer=CommandCompleter(registry),
        complete_while_typing=True,
        history=history if history is not None else InMemoryHistory(),
        multiline=False,
        accept_handler=lambda current: _accept_screen(current, handle, on_submit),
    )
    input_control = BufferControl(
        buffer=buffer,
        input_processors=[_placeholder_processor(buffer, placeholder)],
    )
    input_window = Window(
        input_control,
        height=1,
        wrap_lines=False,
        get_line_prefix=lambda line_number, wrap_count: [
            ("class:editor.prompt", prompt)
        ],
    )

    def _working_title() -> str:
        """Editor 顶边框标题：忙碌时 ``⠋ working``（L3 spinner 帧），空闲空串。"""
        label = layout.working_label()
        return f" {label} " if label else ""

    framed_editor = _rounded_frame(input_window, title=_working_title)
    # Editor 三档（SPEC 4.1 的代码分支，不是文档描述）：
    # 完整圆角框 3 行 / 紧凑框（上边框 + 输入）2 行 / 裸输入 1 行。
    compact_editor = _rounded_frame(
        input_window,
        title=_working_title,
        bottom=False,
    )

    def _editor() -> Any:
        plan = layout.plan
        if not plan.editor_frame:
            return input_window
        return framed_editor if plan.editor_frame_bottom else compact_editor

    editor = DynamicContainer(_editor)

    header_window = Window(
        FormattedTextControl(_formatted_lines(layout.header_lines)),
        height=lambda: D.exact(layout.plan.header_height),
        wrap_lines=False,
        dont_extend_height=True,
        style="class:l2.header",
    )
    chat_window = Window(
        _ChatTextControl(
            _formatted_lines(layout.chat_lines),
            action_at=_chat_action_lookup(screen, layout),
            on_action=_chat_action_apply(screen, _redraw_now),
        ),
        height=lambda: D.exact(layout.chat_visible_rows()),
        wrap_lines=False,
        dont_extend_height=True,
        style="class:l2.chat",
        get_vertical_scroll=lambda window: _chat_scroll(window, layout),
        # L3 滚动条：内容不足时自动隐藏（ConditionalMargin 宽度转 0）。
        right_margins=[
            ConditionalMargin(
                ScrollbarMargin(display_arrows=False),
                filter=Condition(layout.chat_overflow),
            )
        ],
    )
    footer_window = Window(
        FormattedTextControl(_formatted_lines(layout.footer_lines)),
        height=lambda: D.exact(layout.plan.footer_height),
        wrap_lines=False,
        dont_extend_height=True,
        style="class:l2.footer",
    )

    menu = CompletionsMenu(max_height=_MENU_MAX_ROWS, scroll_offset=1)
    # 菜单占 Footer 上方的一行段：Chat 让出同样的行数（chat_visible_rows），
    # 所以菜单不会压住对话，也不会摇动 Header / Footer / Editor。
    container = HSplit(
        [header_window, chat_window, menu, footer_window, editor],
        padding=0,
    )

    def _before_render(app: Any) -> None:
        """绘制前检查终端尺寸：变化时重算宽度与分段（SPEC 4.2 / R7）。

        prompt_toolkit 3.0.53 的 ``Application`` 没有 ``on_resize`` 参数，
        尺寸变化由它自己失效重绘；我们在每次绘制前对比输出尺寸，变化则重算
        ``LayoutPlan``（四段高度都是 callable，本帧就生效），等效于 on_resize。
        显式传入 ``size`` 时（单测）不跟随真实终端。
        另外顺手推进 L3 spinner 线程：忙碌时启动、空闲时停掉。
        """
        if layout.spinner is not None:
            layout.spinner.ensure_running()
        if layout.fixed_size is not None:
            return
        try:
            size = app.output.get_size()
        except Exception:  # noqa: BLE001 - 取不到尺寸时保持当前分段
            return
        columns, rows = int(size.columns), int(size.rows)
        if (columns, rows) != (layout.width, layout.height):
            layout.resize(width=columns, height=rows)

    def _on_reset(_app: Any = None) -> None:
        """退出时停掉 spinner 计时线程（不留孤儿线程）。"""
        if layout.spinner is not None:
            layout.spinner.stop()

    # L3 键盘备用：Ctrl+O 展开/折叠最后一条工具卡片。
    screen_bindings = KeyBindings()

    @screen_bindings.add("c-o")
    def _toggle_last_tool(event: Any) -> None:
        """Ctrl+O：切换最后一条工具卡片的展开态（鼠标点击的等效入口）。"""
        toggle = getattr(screen, "toggle_last_tool", None)
        if callable(toggle):
            try:
                toggle()
            except Exception:  # noqa: BLE001 - 快捷键失败不拆界面
                logging.getLogger(__name__).exception("Ctrl+O 切换工具卡片失败")
        event.app.invalidate()

    app = Application(
        layout=Layout(container, focused_element=input_window),
        key_bindings=merge_key_bindings(
            [load_key_bindings(), build_app_key_bindings(), screen_bindings]
        ),
        style=_app_style(),
        full_screen=True,
        mouse_support=True,
        before_render=_before_render,
        on_reset=_on_reset,
        # Windows 无 SIGWINCH：靠轮询拿尺寸，保证缩放后四段不裂。
        terminal_size_polling_interval=0.5,
        input=input,
        output=output,
    )
    holder["app"] = app
    handle.bind(app, buffer, layout)
    return app


def build_prompt_application(
    registry: CommandRegistry | None = None,
    *,
    history: Any = None,
    toolbar: bool | None = None,
    placeholder: str = "",
    prompt: str = _EDITOR_PROMPT,
    input: Any = None,
    output: Any = None,
    full_screen: bool = False,
    screen: ScreenContent | None = None,
    on_submit: Any = None,
    size: tuple[int, int] | None = None,
    busy: Any = None,
) -> Application[str]:
    """构建 REPL 输入控件（v3 8.1）；``full_screen=True`` 时是四段全屏布局。

    行内模式（默认，结构如下）::

        ╭─ ──────────────────────╮
        │ > 输入内容              │
        ╰─────────────────────────╯
        / 斜杠命令 · ↑↓ 选择 · Tab/Enter 确认 · Esc 关闭 · Ctrl+D 退出

    全屏模式（L2.1，结构如下）::

        Header  固定 12 行（render_header 字符串 → PT 片段）
        Chat    剩余行数（只读 FormattedTextControl，追加后滚到底）
        Footer  固定 3 行（render_footer_bar 字符串 → PT 片段）
        Editor  固定底部（圆角框 + BufferControl + 补全菜单浮层）

    - 输入行就是 ``Frame`` 里的 ``BufferControl``（不是预打印的静态框）；
    - 补全菜单通过 ``FloatContainer`` 挂载，行内模式挂输入框正下方，
      全屏模式挂在 Footer 上方的预留行（不遮住工具栏/Footer）；
    - 保留历史（↑/↓）、Ctrl+D（退出）/ Ctrl+C（中断）、斜杠补全与候选过滤；
    - Enter 提交；补全菜单打开时 Enter/Tab 先选中当前项，Esc 关闭菜单；
    - 全屏模式下 Enter 交给 ``on_submit(text, handle)``，不退出 Application，
      由主循环追加消息后重绘（L2.2/L2.3）；无 ``on_submit`` 时保持行内语义
      （提交即退出并返回文本）。

    参数：
        registry 为命令候选表（默认取 :func:`default_registry`）；
        history 为历史对象（默认进程内 ``InMemoryHistory``）；
        toolbar 为底部工具栏开关（默认取 :func:`toolbar_enabled`；全屏模式由
            Footer 承担状态区，不再画工具栏行，参数保留兼容）；
        placeholder 为空输入时显示的提示文字；
        prompt 为输入框内的提示符（默认 ``"> "``）；
        input / output 为可选的 prompt_toolkit 输入输出（单测用管道输入）；
        full_screen 为 True 时构建四段全屏布局（SPEC-L2-v1.3 3.2）；
        screen 为四段内容来源（缺省用空白的 :class:`StaticScreenContent`）；
        on_submit 为全屏模式的提交回调 ``(text, handle) -> None``；
        size 为固定屏幕尺寸 ``(列, 行)``（单测用；缺省读一次终端尺寸）；
        busy 为 ``() -> bool`` 回调（全屏模式下为真时 Editor 顶边框显示
            ``⠋ working`` spinner，L2.4）。
    返回：``prompt_toolkit.application.Application`` 实例。
    """
    if full_screen:
        return _build_full_screen_application(
            registry=registry,
            history=history,
            placeholder=placeholder,
            prompt=prompt,
            input=input,
            output=output,
            screen=screen or StaticScreenContent(),
            on_submit=on_submit,
            size=size,
            busy=busy,
        )

    if toolbar is None:
        toolbar = toolbar_enabled()

    buffer = Buffer(
        completer=CommandCompleter(registry),
        complete_while_typing=True,
        history=history if history is not None else InMemoryHistory(),
        multiline=False,
        accept_handler=_accept_buffer,
    )

    input_control = BufferControl(
        buffer=buffer,
        input_processors=[_placeholder_processor(buffer, placeholder)],
    )
    input_window = Window(
        input_control,
        height=1,
        wrap_lines=False,
        # 提示符画在输入行左侧（accent 色），与渲染层编辑器一致。
        get_line_prefix=lambda line_number, wrap_count: [
            ("class:editor.prompt", prompt)
        ],
    )
    frame = _rounded_frame(input_window)

    menu = CompletionsMenu(max_height=_MENU_MAX_ROWS, scroll_offset=1)
    toolbar_window = Window(
        FormattedTextControl(_toolbar_text),
        height=1,
        style="class:toolbar.text",
        dont_extend_height=True,
    )

    container = FloatContainer(
        content=HSplit(
            [
                frame,
                # 菜单打开时预留同等行数，底部工具栏不会被浮层遮住。
                ConditionalContainer(
                    content=Window(height=_menu_rows, char=" "),
                    filter=has_completions,
                ),
                ConditionalContainer(
                    content=toolbar_window,
                    filter=Condition(lambda: bool(toolbar)),
                ),
            ]
        ),
        floats=[
            # 菜单挂在输入框正下方（框底边框的下一行），不再飘到屏幕底部。
            Float(
                xcursor=True,
                top=_FRAME_ROWS,
                height=_menu_rows,
                content=menu,
            )
        ],
    )

    return Application(
        layout=Layout(container, focused_element=input_window),
        # prompt_toolkit 的按键处理取“最后一个匹配”的绑定，因此自定义的
        # Tab/Enter/Esc 必须放在默认键位之后（与 PromptSession 的合并顺序一致）。
        key_bindings=merge_key_bindings([load_key_bindings(), build_app_key_bindings()]),
        style=_app_style(),
        full_screen=False,
        erase_when_done=False,
        input=input,
        output=output,
    )
