"""completion.py 的完整 Application 构建（从主模块拆出）。

行内与全屏（四段布局）输入控件；由 :mod:`completion` 导入并 re-export。
"""

from __future__ import annotations

import logging
from typing import Any

from prompt_toolkit.application import Application  # pyright: ignore[reportMissingImports]
from prompt_toolkit.buffer import Buffer  # pyright: ignore[reportMissingImports]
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

from .completion import (
    CommandCompleter,
    CommandRegistry,
    _toolbar_text,
    build_app_key_bindings,
    toolbar_enabled,
)
from .completion_screen import (
    ScreenHandle,
    SpinnerAnimator,
    _ChatTextControl,
    _FullScreenLayout,
    _accept_buffer,
    _app_style,
    _chat_action_apply,
    _chat_action_lookup,
    _chat_scroll,
    _formatted_lines,
    _menu_rows,
    _placeholder_processor,
    _redraw_from_thread,
    _rounded_frame,
    _EDITOR_LEFT_INSET,
    _EDITOR_PROMPT,
    _FRAME_BOTTOM_LEFT,
    _FRAME_BOTTOM_RIGHT,
    _FRAME_HORIZONTAL,
    _FRAME_ROWS,
    _FRAME_TOP_LEFT,
    _FRAME_TOP_RIGHT,
    _FRAME_VERTICAL,
    _MENU_MAX_ROWS,
    _SCROLLBAR_COLUMNS,
)
from .l2layout import (
    LayoutPlan,
    ScreenContent,
    StaticScreenContent,
    clip_lines,
    plan_layout,
)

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
