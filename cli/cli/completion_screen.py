"""completion.py 的全屏/输入控件布局与动画（从主模块拆出）。

由 :mod:`completion` 导入并 re-export；依赖 prompt_toolkit 与 cli.l2layout。
"""

from __future__ import annotations

import logging
import threading
from functools import partial
from typing import Any, Sequence, cast

from prompt_toolkit.application.current import get_app  # pyright: ignore[reportMissingImports]
from prompt_toolkit.buffer import Buffer  # pyright: ignore[reportMissingImports]
from prompt_toolkit.filters import Condition  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout import DynamicContainer, HSplit, VSplit, Window  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.controls import FormattedTextControl  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.dimension import Dimension as D  # pyright: ignore[reportMissingImports]
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor  # pyright: ignore[reportMissingImports]
from prompt_toolkit.mouse_events import MouseEventType  # pyright: ignore[reportMissingImports]
from prompt_toolkit.styles import Style as PromptToolkitStyle  # pyright: ignore[reportMissingImports]

from .fragments import ansi_lines_to_fragments
from .l2layout import (
    LayoutPlan,
    ScreenContent,
    clip_lines,
    plan_layout,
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

