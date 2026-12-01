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

import os
from dataclasses import dataclass
from functools import partial
from typing import Any, Iterable, Iterator, Mapping, Sequence

# prompt-toolkit 是声明依赖（requirements.txt / pyproject.toml）。
# 缺失时的降级发生在 cli.app：它延迟导入本模块并捕获 ImportError，退回裸 input()。
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition, has_completions
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import ConditionalContainer, DynamicContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession
from prompt_toolkit.styles import Style as PromptToolkitStyle

__all__ = [
    "CommandEntry",
    "CommandRegistry",
    "CommandCompleter",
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
                ("toolbar.text", theme.hex_of("muted")),
            ]
    except Exception:  # noqa: BLE001 - 主题不可用时用默认样式
        rules = []
    return PromptToolkitStyle(rules)


def _rounded_frame(body: Any, *, style: str = "class:frame.border") -> Any:
    """用圆角边框（╭ ╮ ╰ ╯ ─）包裹输入控件（v3 8.1）。"""
    fill = partial(Window, style=style)
    inset = partial(Window, width=_EDITOR_LEFT_INSET, char=" ")
    top = VSplit(
        [
            inset(),
            fill(width=1, height=1, char=_FRAME_TOP_LEFT),
            fill(char=_FRAME_HORIZONTAL),
            fill(width=1, height=1, char=_FRAME_TOP_RIGHT),
        ],
        height=1,
    )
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
    bottom = VSplit(
        [
            inset(),
            fill(width=1, height=1, char=_FRAME_BOTTOM_LEFT),
            fill(char=_FRAME_HORIZONTAL),
            fill(width=1, height=1, char=_FRAME_BOTTOM_RIGHT),
        ],
        height=1,
    )
    return HSplit([top, middle, bottom])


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


def build_prompt_application(
    registry: CommandRegistry | None = None,
    *,
    history: Any = None,
    toolbar: bool | None = None,
    placeholder: str = "",
    prompt: str = _EDITOR_PROMPT,
    input: Any = None,
    output: Any = None,
) -> Application[str]:
    """构建 REPL 输入控件（v3 8.1）：圆角输入框 + 贴边补全菜单 + 底部工具栏。

    结构::

        ╭─ ──────────────────────╮
        │ > 输入内容              │
        ╰─────────────────────────╯
        / 斜杠命令 · ↑↓ 选择 · Tab/Enter 确认 · Esc 关闭 · Ctrl+D 退出

    - 输入行就是 ``Frame`` 里的 ``BufferControl``（不是预打印的静态框）；
    - 补全菜单通过 ``FloatContainer`` 挂在输入框正下方（不再飘到屏幕底部），
      菜单打开时在布局里预留同等行数，底部工具栏不会被遮住；
    - 保留历史（↑/↓）、Ctrl+D（退出）/ Ctrl+C（中断）、斜杠补全与候选过滤；
    - Enter 提交；补全菜单打开时 Enter/Tab 先选中当前项，Esc 关闭菜单。

    参数：
        registry 为命令候选表（默认取 :func:`default_registry`）；
        history 为历史对象（默认进程内 ``InMemoryHistory``）；
        toolbar 为底部工具栏开关（默认取 :func:`toolbar_enabled`）；
        placeholder 为空输入时显示的提示文字；
        prompt 为输入框内的提示符（默认 ``"> "``）；
        input / output 为可选的 prompt_toolkit 输入输出（单测用管道输入）。
    返回：``prompt_toolkit.application.Application`` 实例（``run()`` 返回输入文本）。
    """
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
