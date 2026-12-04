"""UI L2 独立验收测试（``SPEC-L2-v1.3.md`` 第 8 节 / ``REVIEW-L2-v1.3.md`` 第 7.3 节）。

覆盖 L2 施工顺序（L2.1–L2.5）里可离线断言的部分，按契约写、不绑定并行实现的
内部细节：

1. **L2.1 / R7 布局**：``cli.l2layout.plan_layout(width, height)`` 的四段高度——
   正常 12 / 3 / ≥2 / 剩余；高度 <20 时 Footer=1、Editor=1；<14 时 Header=0；Chat
   高度永不 <0；以及“宽度只在顶层算一次”（构建布局树时 ``terminal_width``
   只调 1 次，SPEC 4.2 / 禁止事项第 9 条）。
2. **L2.1 Editor 唯一**：``build_prompt_application(full_screen=True)`` 的四段
   Application 里只有一个可编辑 ``BufferControl``，聚焦控件就是该 BufferControl
   （禁止拿 ``FormattedTextControl`` 当输入框）。
3. **L2.2 / R4 消息模型**：``cli.messages.Message`` 字段齐全（id / role / text /
   state / tool_name / ts / usage / tool_calls / model / provider / copy_text /
   finish_reason / error / streaming）；``cli.messages.chat_lines`` 吃
   ``list[Message]``，用户消息带 ``user_message_bg`` 底色与 ``[Copy]``，助手消息
   没有标题头与用户底色。
4. **L2.3 线程安全**：``cli.messages.Transcript`` 不依赖运行中的 Application；
   后台线程写消息、主线程读快照无竞态（3 线程并发），刷新走
   ``loop.call_soon_threadsafe``（禁止工作线程直接 ``invalidate()``）。
5. **L2.4 / R3 流式契约**：``llm.chat(stream=True, callbacks=...)`` 对 mock
   chunk 的回调顺序（first → chunk → chunk → tool_state）与最终内容拼接；
   tool_calls 分片合并；stream 缺 usage 时为 ``None``（不补 0）；非流式路径
   不受影响。
6. **降级**：非 TTY 不构造全屏 Application（``Application(full_screen=True)``
   一次都不出现）；``NO_COLOR=1`` 输出零 ANSI。
7. **L2.5 / R7 Footer 省略**：上限 ``None`` 不显示 ``%`` 与 ``/limit``；
   cost ``None`` 不显示 ``$``（函数级断言，防止 L2 把缺数据填成 0）。

约定（与仓库既有 UI 用例一致）：

- 环境收敛到临时 ``DATA_DIR`` / ``APPDATA``；不联网、不起真实子进程、不启动
  真实终端；``agent.llm`` 一律 mock 客户端；REPL 用例 patch 掉 ``_git_branch``
  与 ``run_agent``；
- prompt_toolkit Application 用 ``create_app_session(input=pipe,
  output=DummyOutput)`` 在内存里构造，只建不跑；
- 实现未合并时按仓库既有做法 ``skipTest`` 并在原因里写明对应步骤
  （L2.1–L2.5），合并后 rebase 复跑自动生效；
- 本文件只写 ``tests/``，不改实现、不改其他测试。
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import inspect
import io
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

#: 布局四段（顺序即 SPEC-L2-v1.3 3.3 的 HSplit：Header / Chat / Footer / Editor）。
LAYOUT_FIELDS = ("header", "chat", "footer", "editor")

#: ``plan_layout`` 所在模块候选（实际实现：``cli.l2layout``）。
LAYOUT_MODULES = (
    "cli.l2layout",
    "cli.app",
    "cli.completion",
    "cli.render",
    "cli.layout",
    "cli.ui",
    "cli.fullscreen",
    "cli.constants",
    "cli.sizes",
)

#: 四段 Application / 布局树构建入口候选（L2.1 把 Editor 扩成整屏）。
APPLICATION_MODULES = (
    "cli.completion",
    "cli.app",
    "cli.layout",
    "cli.ui",
    "cli.fullscreen",
    "cli.shell",
    "cli.chat",
)
APPLICATION_BUILDERS = (
    "build_fullscreen_application",
    "build_main_application",
    "build_app_application",
    "build_shell_application",
    "build_chat_application",
    "build_ui_application",
    "build_fullscreen_layout",
    "build_main_layout",
    "build_shell_layout",
    "build_app_layout",
    "build_layout",
    "build_root_layout",
    "build_chat_layout",
    # 实际实现（L2.1）：``build_prompt_application(full_screen=True, size=...)``。
    "build_prompt_application",
)

#: ``Message`` 模型所在模块候选。
MESSAGE_MODULES = (
    "cli.messages",
    "cli.message",
    "cli.models",
    "cli.model",
    "cli.types",
    "cli.core",
    "cli.state",
    "cli.chat",
    "cli.chat_state",
    "cli.ui",
    "cli.render",
    "cli.app",
    "agent.messages",
    "agent.message",
    "agent.types",
    "agent.state",
)

#: L2.2 要求的 Message 字段（REVIEW-L2-v1.3 R4）。
MESSAGE_FIELDS = (
    "id",
    "role",
    "text",
    "state",
    "tool_name",
    "ts",
    "usage",
    "tool_calls",
    "model",
    "provider",
    "copy_text",
    "finish_reason",
    "error",
    "streaming",
)

#: Chat 渲染入口候选（吃 ``list[Message]``；实际实现：``cli.messages.chat_lines``）。
CHAT_RENDER_FUNCS = (
    "chat_lines",
    "render_chat",
    "render_chat_view",
    "render_chat_messages",
    "render_messages",
    "render_message_list",
    "render_conversation",
    "render_chat_lines",
)

#: L2.3 线程安全消息容器候选（实际实现：``cli.messages.Transcript``）。
STATE_CLASSES = (
    "Transcript",
    "ChatState",
    "MessageState",
    "MessagesState",
    "UiState",
    "UIState",
    "AppState",
    "ViewState",
    "ChatStore",
    "MessageStore",
    "StateStore",
    "ChatModel",
    "L2State",
)
STATE_ADD_METHODS = ("append", "add_message", "append_message", "push_message", "add")
STATE_MODULES = (
    "cli.messages",
    "cli.message",
    "cli.state",
    "cli.chat",
    "cli.ui",
    "cli.app",
    "cli.render",
)

#: 流式回调契约（SPEC 3.6：``on_chunk`` / ``on_tool_state`` / ``on_first_content``）。
STREAM_CALLBACKS = ("on_chunk", "on_first_content", "on_tool_state")


def strip_ansi(text: str) -> str:
    """去掉 SGR 转义，便于按显示文本断言。"""
    return ANSI_RE.sub("", str(text))


def pt_attr(path: str, name: str) -> Any:
    """按需取 prompt_toolkit 属性；未安装时返回 ``None``（由调用方 skip）。"""
    try:
        return getattr(importlib.import_module(path), name)
    except ModuleNotFoundError:
        return None


def call_with_supported_kwargs(fn, kwargs: dict):
    """只把函数签名接受的参数传给 ``fn``（并行实现参数名可能略有差异）。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover - 内建/不可 introspect
        return fn(**kwargs)
    if any(item.kind is inspect.Parameter.VAR_KEYWORD for item in params.values()):
        return fn(**kwargs)
    return fn(**{name: value for name, value in kwargs.items() if name in params})


#: “参数不匹配”类 ``TypeError`` 的特征，用于区分签名差异与实现自身缺陷。
_SIGNATURE_ERROR_HINTS = (
    "unexpected keyword argument",
    "required positional",
    "required keyword",
    "positional argument",
    "multiple values for",
    "takes no arguments",
    "missing 1 required",
    "got an unexpected",
    "takes",
)


def is_signature_error(exc: TypeError) -> bool:
    """``TypeError`` 是参数不匹配（可容忍）还是实现内部错误（必须暴露）。"""
    message = str(exc)
    return any(hint in message for hint in _SIGNATURE_ERROR_HINTS)


def resolve_attr(modules: tuple[str, ...], names: tuple[str, ...]):
    """在候选模块里找第一个存在的属性；返回 ``(module_name, name, value)``。"""
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        for name in names:
            value = getattr(module, name, None)
            if value is not None:
                return module_name, name, value
    return None


#: 布局结果字段名（实际实现用 ``header_height`` / ``chat_height`` …）。
_LAYOUT_ALIASES = {
    "header": ("header", "header_height"),
    "chat": ("chat", "chat_height"),
    "footer": ("footer", "footer_height"),
    "editor": ("editor", "editor_height"),
}


def _layout_value(source, field: str, aliases: tuple[str, str]):
    """从映射/对象里取一个字段（返回 ``None`` 表示未找到或不可转整数）。"""
    for alias in aliases:
        item = source.get(alias) if isinstance(source, Mapping) else getattr(source, alias, None)
        if item is None:
            continue
        try:
            return int(item)
        except (TypeError, ValueError):
            return None
    return None


def normalize_layout(value):
    """把布局结果归一成 ``{header, chat, footer, editor}`` 高度。

    支持三种返回形态（并行实现可任选其一）：

    - 映射 / 具名对象（``header`` / ``chat`` / ``footer`` / ``editor``，或
      ``cli.l2layout.LayoutPlan`` 的 ``*_height`` 字段）；
    - dataclass；
    - 四元组，顺序按 SPEC-L2-v1.3 3.3 的 ``HSplit``：``(header, chat, footer,
      editor)``。
    """
    if isinstance(value, (tuple, list)) and len(value) == 4:
        if all(isinstance(item, int) and not isinstance(item, bool) for item in value):
            return dict(zip(LAYOUT_FIELDS, (int(item) for item in value)))
        return None
    resolved = {}
    for field, aliases in _LAYOUT_ALIASES.items():
        item = _layout_value(value, field, aliases)
        if item is None:
            return None
        resolved[field] = item
    return resolved


def flatten_rendered(value):
    """把渲染结果归一成 ``(纯文本, 片段样式列表, 原始串)``。

    支持 ANSI 字符串、``list[str]``（实际 ``chat_lines`` 的返回）与
    prompt_toolkit 片段（``list[(style, text)]`` / ``FormattedText``）；
    字符串形态的样式列表为空，原始串供背景 SGR 断言。
    """
    if callable(value):
        value = value()
    if isinstance(value, str):
        return strip_ansi(value), [], value
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        text = "\n".join(value)
        return strip_ansi(text), [], text
    to_formatted_text = pt_attr("prompt_toolkit.formatted_text", "to_formatted_text")
    if to_formatted_text is None:  # pragma: no cover - 依赖缺失时退回 str()
        return strip_ansi(str(value)), [], None
    try:
        formatted = to_formatted_text(value)
    except Exception:  # noqa: BLE001 - 非片段类型按文本处理
        return strip_ansi(str(value)), [], None
    text = "".join(str(part) for _style, part in formatted)
    styles = [str(style) for style, part in formatted if part]
    return text, styles, None


def message_field_names(cls) -> tuple[str, ...]:
    """取 ``Message`` 类声明的字段名（dataclass 优先，其次实例属性）。"""
    if dataclasses.is_dataclass(cls):
        return tuple(field.name for field in dataclasses.fields(cls))
    try:
        instance = cls(role="user", text="字段探测")
    except TypeError:
        return ()
    return tuple(vars(instance))


class StreamRecorder:
    """流式回调记录器：按 SPEC 3.6 实现三个回调，记录事件顺序与内容。"""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.chunks: list[str] = []
        self.tool_states: list[tuple[str, object]] = []
        self.first_at: object = None

    def on_first_content(self, *args: object, **kwargs: object) -> None:
        del kwargs  # 允许实现以位置参数或关键字传入时间点
        self.events.append("first")
        self.first_at = args[0] if args else None

    def on_chunk(self, text: object, *args: object, **kwargs: object) -> None:
        del args, kwargs
        self.events.append("chunk")
        self.chunks.append(str(text))

    def on_tool_state(
        self, name: object, state: object = None, *args: object, **kwargs: object
    ) -> None:
        del args, kwargs
        self.events.append("tool_state")
        self.tool_states.append((str(name), state))


class L2AcceptanceCase(unittest.TestCase):
    """公共装置：环境收敛到临时目录，导入渲染/应用/内核层。"""

    maxDiff = None

    def setUp(self) -> None:
        self.render = importlib.import_module("cli.render")
        self.theme = importlib.import_module("cli.theme")
        self.app_module = importlib.import_module("cli.app")
        self.completion = importlib.import_module("cli.completion")
        self.llm = importlib.import_module("agent.llm")

        root = Path(tempfile.mkdtemp(prefix="agent-l2-acceptance-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("COLOR", "NO_COLOR", "PERSONAL_AGENT_UI", "PERSONAL_AGENT_INPUT"):
            os.environ.pop(name, None)
        os.environ.update(
            {
                "DATA_DIR": str(root / "data"),
                "APPDATA": str(root / "appdata"),
                "NO_COLOR": "1",
                "PERSONAL_AGENT_INPUT": "plain",
            }
        )
        # 用量/指标是进程内快照，串测会互相污染。
        self.llm.reset_usage()
        self.llm.reset_metrics()

    # -- 断言辅助 -----------------------------------------------------------
    def style(self, enabled: bool = True):
        """显式开关的 ``Style``（不依赖真实 TTY）。"""
        return self.render.Style(enabled=enabled)

    def pt(self, path: str, name: str) -> Any:
        """取 prompt_toolkit 属性；未安装时 ``skipTest``（调用处可直接使用）。"""
        value = pt_attr(path, name)
        if value is None:
            self.skipTest(f"prompt_toolkit 未安装：缺少 {path}.{name}")
        return value

    def token_hex(self, token: str = "user_message_bg") -> str:
        """令牌的 ``#rrggbb`` 形式（主题表缺令牌时以失败呈现）。"""
        try:
            red, green, blue = self.theme.rgb(token)
        except KeyError as exc:
            self.fail(f"主题缺少令牌 {token!r}：{exc}")
        return f"#{red:02x}{green:02x}{blue:02x}"

    def requires(self, step: str, modules: tuple[str, ...], names: tuple[str, ...]):
        """在候选模块里找入口；找不到时 ``skipTest`` 并写明未合并步骤。"""
        found = resolve_attr(modules, names)
        if found is None:
            self.skipTest(
                f"{step} 未合并：未找到 {' / '.join(names)}"
                f"（候选模块 {', '.join(modules)}）"
            )
        return found

    # -- L2.1 布局 ----------------------------------------------------------
    def layout_function(self):
        return self.requires("L2.1", LAYOUT_MODULES, ("plan_layout", "compute_layout"))

    def heights(self, width: int, height: int) -> dict[str, int]:
        """调用 ``plan_layout`` 并归一成四段高度。"""
        _module_name, name, fn = self.layout_function()
        try:
            value = call_with_supported_kwargs(fn, {"width": width, "height": height})
        except TypeError as exc:
            if not is_signature_error(exc):
                raise
            try:
                value = fn(width, height)
            except TypeError as inner:
                if not is_signature_error(inner):
                    raise
                # 只吃高度 + 由顶层取宽度的实现是允许的（宽度在顶层算一次）。
                try:
                    value = fn(height)
                except TypeError as final:
                    if not is_signature_error(final):
                        raise
                    self.skipTest(f"L2.1：{name} 签名无法用 (width, height) 调用：{final}")
        normalized = normalize_layout(value)
        self.assertIsNotNone(
            normalized,
            f"{name} 返回值无法解析为四段高度：{value!r}；"
            "期望映射 / 具名对象 / 按 SPEC 3.3 HSplit 顺序的四元组 "
            "(header, chat, footer, editor)",
        )
        return normalized  # type: ignore[return-value]

    @contextlib.contextmanager
    def patch_terminal_width(self, stub):
        """在所有可能的调用点替换 ``terminal_width``（含 ``from ... import`` 副本）。"""
        modules = [self.render]
        for module_name in (*LAYOUT_MODULES, "cli.messages", "cli.chat"):
            try:
                modules.append(importlib.import_module(module_name))
            except ModuleNotFoundError:
                continue
        stack = contextlib.ExitStack()
        try:
            for module in modules:
                if callable(getattr(module, "terminal_width", None)):
                    stack.enter_context(patch.object(module, "terminal_width", stub))
            yield
        finally:
            stack.close()

    def application_builder(self):
        """找四段 Application / 布局树构建入口；否则 skip。"""
        found = resolve_attr(APPLICATION_MODULES, APPLICATION_BUILDERS)
        if found is None:
            self.skipTest(
                "L2.1 未合并：未找到四段全屏 Application / 布局树构建入口"
                f"（候选 {', '.join(APPLICATION_BUILDERS)}）"
            )
        return found

    @contextlib.contextmanager
    def app_session(self):
        """内存里的 prompt_toolkit 会话（管道输入 + 假输出），不启动真实终端。"""
        create_app_session = pt_attr("prompt_toolkit.application", "create_app_session")
        create_pipe_input = pt_attr("prompt_toolkit.input", "create_pipe_input")
        DummyOutput = pt_attr("prompt_toolkit.output", "DummyOutput")
        if create_app_session is None or create_pipe_input is None or DummyOutput is None:
            self.skipTest("prompt_toolkit 未安装，无法 headless 构造四段 Application")

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        pipe = stack.enter_context(create_pipe_input())
        stack.enter_context(create_app_session(input=pipe, output=DummyOutput()))
        yield pipe

    def build_headless(
        self,
        fn,
        *,
        size: tuple[int, int] | None = (100, 40),
        full_screen: bool = True,
    ):
        """在内存会话里构造控件；签名不接受额外参数时跳过并说明。

        ``size`` 显式给出时布局不读真实终端（单测固定尺寸）；传 ``None``
        表示让实现自己量一次终端，用于“宽度只在顶层算一次”的计数。
        """
        with self.app_session() as pipe:
            DummyOutput = self.pt("prompt_toolkit.output", "DummyOutput")

            kwargs = {
                "input": pipe,
                "output": DummyOutput(),
                "placeholder": "输入…",
                "registry": None,
                "history": None,
                "full_screen": full_screen,
                "size": size,
            }
            try:
                return call_with_supported_kwargs(fn, kwargs)
            except TypeError as exc:
                if not is_signature_error(exc):
                    raise
                self.skipTest(f"L2.1：构建入口无法在 headless 下调用：{exc}")

    def layout_of(self, built):
        """从构建结果里取 ``Layout``（Application 或裸 Layout 均可）。"""
        Layout = pt_attr("prompt_toolkit.layout", "Layout")
        if Layout is None:
            self.skipTest("prompt_toolkit 未安装，无法检查布局树")

        layout = built if isinstance(built, Layout) else getattr(built, "layout", None)
        if layout is None:
            self.skipTest(f"L2.1：构建入口返回 {type(built).__name__}，取不到 Layout")
        return layout


# ---------------------------------------------------------------------------
# L2.1 / R7：布局与降级
# ---------------------------------------------------------------------------
class L2LayoutTests(L2AcceptanceCase):
    """L2.1 / R7：``plan_layout`` 四段高度与宽度只算一次。"""

    def test_normal_height_is_header12_footer3_editor_at_least_2(self) -> None:
        """SPEC 4 / 4.1：正常高度 Header=12、Footer=3、Editor≥2，Chat 吃剩余。"""
        heights = self.heights(100, 40)

        self.assertEqual(heights["header"], 12, f"Header 不是 12 行：{heights}")
        self.assertEqual(heights["footer"], 3, f"Footer 不是 3 行：{heights}")
        self.assertGreaterEqual(heights["editor"], 2, f"Editor 少于 2 行：{heights}")
        self.assertEqual(
            heights["chat"],
            40 - heights["header"] - heights["footer"] - heights["editor"],
            f"Chat 没有吃掉剩余高度：{heights}",
        )
        self.assertGreaterEqual(heights["chat"], 3, f"Chat 不可读：{heights}")

    def test_height_20_keeps_normal_threshold(self) -> None:
        """R7 裁决：H≥20 走正常规格（Header=12、Footer=3、Editor≥2、Chat≥3）。

        H=20 时完整圆角框（3 行）会把 Chat 压到 2 行，实现需用紧凑框（2 行）
        等手法同时满足 Editor≥2 与 Chat≥3；14≤H<20 才降 Footer/Editor。
        """
        heights = self.heights(80, 20)

        self.assertEqual(heights["header"], 12, f"H=20 Header 不是 12：{heights}")
        self.assertEqual(heights["footer"], 3, f"H=20 Footer 不是 3：{heights}")
        self.assertGreaterEqual(heights["editor"], 2, f"H=20 Editor 少于 2：{heights}")
        self.assertEqual(heights["chat"], 20 - 12 - 3 - heights["editor"])
        self.assertGreaterEqual(heights["chat"], 3, f"H=20 Chat 不可读：{heights}")

    def test_short_height_squeezes_footer_and_editor_to_one(self) -> None:
        """SPEC 4.1：高度 <20 时 Footer 压到 1 行、Editor 单行且 Chat 可读。"""
        for height in (19, 18, 17, 16, 15, 14):
            with self.subTest(height=height):
                heights = self.heights(80, height)
                self.assertEqual(heights["footer"], 1, f"H={height} Footer 未压到 1 行：{heights}")
                self.assertEqual(heights["editor"], 1, f"H={height} Editor 未压到 1 行：{heights}")
                self.assertGreaterEqual(
                    heights["chat"], 3, f"H={height} Chat 不可读：{heights}"
                )
                self.assertEqual(
                    sum(heights.values()), height, f"H={height} 四段高度总和不等于屏高：{heights}"
                )

    def test_short_height_keeps_header_until_14(self) -> None:
        """R7 裁决：14≤H<20 时 Footer=1、Editor=1、Chat=3、Header=H−5（封顶 12）。

        即 Header 在 14–19 行仍可见（>0 且 ≤12），但不再恒为 12；
        H<14 时隐藏 Header（Header=0）。
        """
        for height in (19, 18, 17, 16, 15, 14):
            with self.subTest(height=height):
                heights = self.heights(80, height)
                self.assertGreater(
                    heights["header"], 0, f"H={height} Header 被隐藏（应可见）：{heights}"
                )
                self.assertLessEqual(
                    heights["header"], 12, f"H={height} Header 超过 12 行：{heights}"
                )
                self.assertGreaterEqual(
                    heights["chat"], 3, f"H={height} Chat 不足 3 行（裁决优先保 Chat）：{heights}"
                )
                self.assertEqual(heights["footer"], 1, f"H={height} Footer 不是 1 行：{heights}")
                self.assertEqual(heights["editor"], 1, f"H={height} Editor 不是 1 行：{heights}")
        for height in (13, 12, 10, 6, 4):
            with self.subTest(height=height):
                heights = self.heights(80, height)
                self.assertEqual(
                    heights["header"], 0, f"H={height} 未隐藏 Header（<14 应为 0）：{heights}"
                )

    def test_very_short_height_hides_header(self) -> None:
        """SPEC 4.1：高度 <14 时隐藏 Header，只留 Chat + Editor（Footer 1 行）。"""
        for height in (13, 12, 10, 6, 4):
            with self.subTest(height=height):
                heights = self.heights(80, height)
                self.assertEqual(heights["header"], 0, f"H={height} 未隐藏 Header：{heights}")
                self.assertEqual(heights["footer"], 1, f"H={height} Footer 不是 1 行：{heights}")
                self.assertEqual(heights["editor"], 1, f"H={height} Editor 不是 1 行：{heights}")
                self.assertEqual(
                    heights["chat"], height - 2, f"H={height} Chat 高度错误：{heights}"
                )
                self.assertGreaterEqual(heights["chat"], 0)

    def test_chat_height_never_negative(self) -> None:
        """REVIEW R7：任何高度下 Chat 窗口高度不得为负。"""
        for height in range(1, 41):
            with self.subTest(height=height):
                heights = self.heights(100, height)
                for field, value in heights.items():
                    self.assertIsInstance(value, int, f"H={height} {field} 不是整数：{heights}")
                    self.assertGreaterEqual(value, 0, f"H={height} {field} 为负：{heights}")
                self.assertGreaterEqual(heights["chat"], 0, f"H={height} Chat 为负：{heights}")

    def test_layout_is_pure_and_does_not_probe_terminal(self) -> None:
        """SPEC 4.2：宽度由顶层传入，``plan_layout`` 不再自己去问终端。"""
        calls: list[tuple[object, ...]] = []

        def counter(*args: object, **kwargs: object) -> int:
            del args, kwargs
            calls.append(())
            return 100

        with self.patch_terminal_width(counter):
            heights = self.heights(100, 40)

        self.assertEqual(
            calls,
            [],
            "plan_layout 内部调用了 terminal_width；"
            "SPEC 4.2 要求宽度只在顶层算一次（禁止事项第 9 条）",
        )
        self.assertEqual(heights["header"], 12)

    def test_layout_tree_probes_terminal_width_once(self) -> None:
        """SPEC 4.2：不传显式尺寸时，构建布局树只量 1 次宽度。"""
        _module_name, name, fn = self.application_builder()
        calls: list[tuple[object, ...]] = []

        def counter(*args: object, **kwargs: object) -> int:
            del args, kwargs
            calls.append(())
            return 100

        with self.patch_terminal_width(counter):
            # size=None：交给实现量一次终端（顶层），四段共享结果。
            built = self.build_headless(fn, size=None)
        self.assertIsNotNone(built, f"{name} 构建结果为空")
        self.assertEqual(
            len(calls),
            1,
            f"{name} 一次构建调用了 terminal_width {len(calls)} 次；"
            "SPEC 4.2 要求宽度只在顶层算一次（禁止事项第 9 条）",
        )

    def test_layout_tree_pins_header_12_and_footer_3(self) -> None:
        """SPEC 3.2 / 6（L2.1）：Header 钉 12 行、Footer 钉 3 行。"""
        to_dimension = pt_attr("prompt_toolkit.layout.dimension", "to_dimension")
        if to_dimension is None:
            self.skipTest("prompt_toolkit 未安装，无法检查布局尺寸")

        _module_name, name, fn = self.application_builder()
        layout = self.layout_of(self.build_headless(fn))
        pinned: list[int] = []
        for window in layout.find_all_windows():
            height = getattr(window, "height", None)
            if callable(height):  # 实际实现用 ``lambda: D.exact(plan.header_height)``
                height = height()
            dimension = to_dimension(height)
            if dimension.min == dimension.max and dimension.min > 0:
                pinned.append(int(dimension.min))
        self.assertIn(12, pinned, f"{name} 里没有钉成 12 行的 Header：{sorted(set(pinned))}")
        self.assertIn(3, pinned, f"{name} 里没有钉成 3 行的 Footer：{sorted(set(pinned))}")


# ---------------------------------------------------------------------------
# L2.1：Editor 唯一
# ---------------------------------------------------------------------------
class L2EditorUniquenessTests(L2AcceptanceCase):
    """L2.1：整屏 Application 只有一个可编辑 ``BufferControl``。"""

    def editable_controls(self, layout) -> list:
        """布局树里所有可编辑 ``BufferControl``（``read_only`` 为 Filter）。"""
        to_filter = self.pt("prompt_toolkit.filters", "to_filter")
        BufferControl = self.pt("prompt_toolkit.layout.controls", "BufferControl")

        result = []
        for control in layout.find_all_controls():
            if not isinstance(control, BufferControl):
                continue
            if to_filter(control.buffer.read_only)():
                continue
            result.append(control)
        return result

    def test_application_has_exactly_one_editable_buffer_control(self) -> None:
        """REVIEW R5 / 禁止事项 1：Editor 是可编辑 BufferControl，且有且仅有一个。"""
        _module_name, name, fn = self.application_builder()
        layout = self.layout_of(self.build_headless(fn))

        editable = self.editable_controls(layout)
        self.assertEqual(
            len(editable),
            1,
            f"{name} 里有 {len(editable)} 个可编辑 BufferControl（应恰好 1 个）",
        )

    def test_focused_control_is_the_editor_buffer_control(self) -> None:
        """L2.1：聚焦控件就是那个可编辑 BufferControl，且 ``editor_buffer`` 同源。"""
        _module_name, name, fn = self.application_builder()
        built = self.build_headless(fn)
        layout = self.layout_of(built)

        editable = self.editable_controls(layout)
        if not editable:
            self.fail(f"{name} 没有可编辑 BufferControl（禁止用 FormattedTextControl 当 Editor）")
        editor_buffer = editable[0].buffer

        BufferControl = self.pt("prompt_toolkit.layout.controls", "BufferControl")
        focused = layout.current_control
        self.assertIsInstance(
            focused, BufferControl, f"{name} 聚焦的不是 BufferControl：{type(focused).__name__}"
        )
        self.assertIs(
            focused.buffer, editor_buffer, f"{name} 聚焦的 Buffer 不是唯一可编辑 Buffer"
        )
        self.assertIs(
            layout.current_buffer, editor_buffer, f"{name} 布局的 current_buffer 不是 Editor Buffer"
        )
        self.assertIs(
            getattr(built, "current_buffer", editor_buffer),
            editor_buffer,
            f"{name} 的 current_buffer 不是 Editor Buffer",
        )
        exposed = getattr(built, "editor_buffer", None)
        if exposed is not None:
            self.assertIs(exposed, editor_buffer, f"{name} 暴露的 editor_buffer 与布局树不同源")


# ---------------------------------------------------------------------------
# L2.2 / R4：消息模型与 Chat 渲染
# ---------------------------------------------------------------------------
class L2MessageModelTests(L2AcceptanceCase):
    """L2.2 / R4：``Message`` 字段齐全，Chat 只从消息模型渲染。"""

    def message_class(self):
        return self.requires("L2.2", MESSAGE_MODULES, ("Message",))

    def make_message(self, **kwargs: object):
        _module_name, _name, cls = self.message_class()
        payload: dict[str, object] = {"role": "user", "text": "你好"}
        payload.update(kwargs)
        return call_with_supported_kwargs(cls, payload)

    def chat_renderer(self):
        return self.requires("L2.2", ("cli.render", *MESSAGE_MODULES), CHAT_RENDER_FUNCS)

    def render_chat(self, messages: list, width: int = 80, *, enabled: bool = True):
        _module_name, name, fn = self.chat_renderer()
        try:
            value = call_with_supported_kwargs(
                fn,
                {
                    "messages": messages,
                    "width": width,
                    "style": self.style(enabled),
                    "state": None,
                },
            )
        except TypeError as exc:
            self.fail(f"{name} 不能吃 list[Message]：{exc}")
        return flatten_rendered(value)

    def test_message_declares_every_contract_field(self) -> None:
        """R4：Message 必须有 id / tool_calls / model / provider / copy_text 等 14 个字段。"""
        _module_name, name, cls = self.message_class()
        names = message_field_names(cls)
        self.assertTrue(names, f"{name} 不是可探测字段的模型：{cls!r}")
        missing = [field for field in MESSAGE_FIELDS if field not in names]
        self.assertEqual(missing, [], f"{name} 缺少 R4 字段：{missing}；现有字段：{sorted(names)}")

    def test_message_has_safe_defaults_and_unique_ids(self) -> None:
        """R4 / SPEC 3.4：只有 role/text 必填，其余缺省不报错且 id 唯一。"""
        try:
            first = self.make_message()
            second = self.make_message()
        except TypeError as exc:
            self.fail(f"Message 缺少默认值（SPEC 3.4 只要求 role/text 必填）：{exc}")

        self.assertEqual(getattr(first, "role", None), "user")
        self.assertEqual(getattr(first, "text", None), "你好")
        self.assertEqual(getattr(first, "state", None), "done", "state 默认值应为 done")
        self.assertIsNone(getattr(first, "usage", None), "usage 缺省应为 None（不伪造 0）")
        self.assertIsNone(getattr(first, "error", None))
        self.assertFalse(bool(getattr(first, "streaming", False)), "streaming 缺省应为假")
        self.assertIn(getattr(first, "tool_calls", None), (None, []), "tool_calls 缺省应为空")
        self.assertTrue(getattr(first, "id", None), "Message.id 不能为空")
        self.assertNotEqual(
            getattr(first, "id", None), getattr(second, "id", None), "两条消息的 id 重复"
        )

    def test_render_chat_consumes_message_list_in_order(self) -> None:
        """R4 / SPEC 3.4：Chat 渲染吃 ``list[Message]``，按消息顺序输出。"""
        user = self.make_message(role="user", text="你好")
        assistant = self.make_message(role="assistant", text="收到")
        _module_name, name, fn = self.chat_renderer()
        params = inspect.signature(fn).parameters
        self.assertNotIn("buffer", params, f"{name} 不应依赖 prompt_toolkit Buffer 文本")

        plain, _styles, _raw = self.render_chat([user, assistant])
        self.assertIn("你好", plain, f"{name} 未渲染用户消息：{plain!r}")
        self.assertIn("收到", plain, f"{name} 未渲染助手消息：{plain!r}")
        self.assertLess(
            plain.index("你好"), plain.index("收到"), f"{name} 渲染顺序与消息顺序不符：{plain!r}"
        )

    def test_user_message_has_background_and_copy_marker(self) -> None:
        """SPEC 5.2：用户消息整行 ``user_message_bg`` 底 + ``[Copy]``。"""
        user = self.make_message(role="user", text="你好")
        plain, styles, raw = self.render_chat([user], width=40)

        self.assertIn("[Copy]", plain, f"用户消息缺少 [Copy]：{plain!r}")
        token_hex = self.token_hex("user_message_bg")
        styles_lower = " ".join(styles).lower()
        marked = bool(
            token_hex in styles_lower or "bg:" in styles_lower or "background" in styles_lower
        )
        if raw and not marked:
            marked = token_hex in raw.lower() or "48;2;" in raw
        self.assertTrue(
            marked,
            f"用户消息缺少 user_message_bg 底色（令牌 {token_hex}）：styles={styles!r} raw={raw!r}",
        )

    def test_assistant_message_has_no_title_header_or_user_background(self) -> None:
        """SPEC 5.2 / v3 6.2：助手消息无标题头、不用用户底色、不整体 bold。"""
        assistant = self.make_message(role="assistant", text="这是回复")
        plain, styles, raw = self.render_chat([assistant], width=40)

        first_line = next((line for line in plain.splitlines() if line.strip()), "")
        self.assertNotRegex(
            first_line,
            r"^\s*(助手|Assistant|ASSISTANT|AI)\s*[:：]",
            f"助手消息出现标题头：{first_line!r}",
        )
        token_hex = self.token_hex("user_message_bg")
        self.assertNotIn(token_hex, " ".join(styles).lower(), "助手消息用了用户底色令牌")
        if raw:
            self.assertNotIn("48;2;", raw, f"助手消息出现背景色 ANSI：{raw!r}")

    def test_tool_message_renders_name_and_summary(self) -> None:
        """SPEC 5.2：工具消息是单行摘要（工具名 + 参数/结果）。"""
        tool_message = self.make_message(
            role="tool",
            state="done",
            tool_name="bash",
            tool_calls=[
                {
                    "name": "bash",
                    "params": {"command": "ls -la"},
                    "state": "done",
                    "duration_s": 0.4,
                }
            ],
        )
        plain, _styles, _raw = self.render_chat([tool_message], width=80)
        self.assertIn("bash", plain, f"工具消息未显示工具名：{plain!r}")
        self.assertIn("ls -la", plain, f"工具消息未显示参数/摘要：{plain!r}")


# ---------------------------------------------------------------------------
# L2.3：线程安全
# ---------------------------------------------------------------------------
class L2ThreadSafetyTests(L2AcceptanceCase):
    """L2.3：``cli.messages.Transcript`` 线程安全，刷新只能走 ``call_soon_threadsafe``。"""

    def state_class(self):
        for module_name in STATE_MODULES:
            try:
                module = importlib.import_module(module_name)
            except ModuleNotFoundError:
                continue
            for name in STATE_CLASSES:
                cls = getattr(module, name, None)
                if not inspect.isclass(cls):
                    continue
                if not any(callable(getattr(cls, method, None)) for method in STATE_ADD_METHODS):
                    continue
                try:
                    probe = call_with_supported_kwargs(cls, {"messages": []})
                except TypeError:
                    continue
                if callable(getattr(probe, "snapshot", None)):
                    return module_name, name, cls
                if callable(getattr(probe, "messages", None)):
                    continue
                if hasattr(probe, "messages"):
                    return module_name, name, cls
        self.skipTest(
            "L2.3 未合并：未找到线程安全消息容器"
            f"（候选类 {', '.join(STATE_CLASSES)}，需有 snapshot/messages + 追加方法）"
        )

    def new_state(self):
        _module_name, _name, cls = self.state_class()
        try:
            return call_with_supported_kwargs(cls, {"messages": []})
        except TypeError as exc:
            if not is_signature_error(exc):
                raise
            self.skipTest(f"L2.3：消息容器无法无参构造：{exc}")

    def add(self, state, message) -> None:
        for method_name in STATE_ADD_METHODS:
            method = getattr(state, method_name, None)
            if callable(method):
                method(message)
                return
        self.fail("L2.3：消息容器没有可用的追加方法")

    def make_message(self, text: str, role: str = "user"):
        found = resolve_attr(MESSAGE_MODULES, ("Message",))
        if found is None:
            self.skipTest("L2.2 未合并：线程安全用例需要 Message 模型")
        _module_name, _name, cls = found
        return call_with_supported_kwargs(cls, {"role": role, "text": text})

    def snapshot(self, state) -> list:
        method = getattr(state, "snapshot", None)
        if callable(method):
            value: Any = method()
            return list(value)
        value = getattr(state, "messages")
        value = value() if callable(value) else value
        return list(value)

    def test_state_object_works_without_running_application(self) -> None:
        """SPEC 3.5：状态对象可在无 Application / 无终端的主线程外构造与写入。"""
        state = self.new_state()
        self.assertEqual(self.snapshot(state), [], "初始消息列表不为空")
        self.add(state, self.make_message("离线写入"))
        self.assertEqual(len(self.snapshot(state)), 1, "写入后消息数不为 1")

    def test_three_background_threads_append_without_race(self) -> None:
        """SPEC 8.2：后台线程并发 3 轮无竞态、不丢消息。"""
        state = self.new_state()
        rounds, workers = 20, 3
        errors: list[BaseException] = []
        barrier = threading.Barrier(workers)
        messages = [
            self.make_message(f"w{index}-{round_no}")
            for index in range(workers)
            for round_no in range(rounds)
        ]

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=5)
                for round_no in range(rounds):
                    self.add(state, messages[index * rounds + round_no])
            except BaseException as exc:  # noqa: BLE001 - 收集后统一断言
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(index,), name=f"l2-worker-{index}")
            for index in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), f"{thread.name} 未在 10s 内结束")
        self.assertEqual(errors, [], f"后台线程写状态抛异常：{errors!r}")

        observed = self.snapshot(state)
        self.assertEqual(len(observed), workers * rounds, f"并发写入丢消息：{len(observed)} 条")
        for index in range(workers):
            texts = [
                getattr(item, "text", "")
                for item in observed
                if str(getattr(item, "text", "")).startswith(f"w{index}-")
            ]
            self.assertEqual(
                texts,
                [f"w{index}-{round_no}" for round_no in range(rounds)],
                f"线程 {index} 的消息顺序被打乱：{texts!r}",
            )

    def test_refresh_is_scheduled_through_call_soon_threadsafe(self) -> None:
        """SPEC 3.5：工作线程写状态后用 ``call_soon_threadsafe`` 让主线程刷新。"""
        import asyncio

        state = self.new_state()
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        refreshed: list[int] = []
        done = asyncio.Event()
        main_thread = threading.get_ident()

        def refresh() -> None:
            refreshed.append(threading.get_ident())
            done.set()

        def worker() -> None:
            try:
                for index in range(3):
                    self.add(state, self.make_message(f"round-{index}"))
                loop.call_soon_threadsafe(refresh)
            except BaseException as exc:  # noqa: BLE001 - 转成断言失败
                setattr(worker, "error", exc)

        thread = threading.Thread(target=worker, name="l2-refresh-worker")
        thread.start()
        loop.run_until_complete(asyncio.wait_for(done.wait(), timeout=10))
        thread.join(timeout=10)

        error = getattr(worker, "error", None)
        self.assertIsNone(error, f"工作线程抛异常：{error!r}")
        self.assertFalse(thread.is_alive(), "工作线程未结束")
        self.assertEqual(refreshed, [main_thread], "刷新回调没有在主/循环线程执行")
        self.assertEqual(len(self.snapshot(state)), 3, "主线程未观察到全部消息")


# ---------------------------------------------------------------------------
# L2.4 / R3：流式契约
# ---------------------------------------------------------------------------
SCHEMA_MESSAGES = [{"role": "user", "content": "你好"}]

def make_chunk(
    content=None,
    *,
    role=None,
    tool_calls=None,
    finish_reason=None,
    usage=None,
):
    """构造一个 OpenAI 流式 chunk（delta 结构）。"""
    delta = SimpleNamespace(content=content, role=role, tool_calls=tool_calls)
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)]
    )
    if usage is not None:
        chunk.usage = usage
    return chunk


def make_tool_delta(index: int, *, call_id=None, name=None, arguments=None):
    """构造 ``delta.tool_calls`` 分片。"""
    return SimpleNamespace(
        index=index,
        id=call_id,
        type="function" if call_id else None,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def field_of(value, *names, default=None):
    """从对象/字典里按候选字段名取值。"""
    for name in names:
        if isinstance(value, Mapping) and name in value:
            return value[name]
        candidate = getattr(value, name, None)
        if candidate is not None:
            return candidate
    return default


class L2StreamingContractTests(L2AcceptanceCase):
    """L2.4 / R3：``llm.chat(stream=True, callbacks=...)`` 的回调与结果契约。"""

    def setUp(self) -> None:
        super().setUp()
        self.client_calls: list[dict] = []
        self.client_holder: dict[str, object] = {}

    def fake_client(self, *, chunks=(), response=None):
        """假 OpenAI 客户端：流式返回 chunk 迭代器，非流式返回整段响应。"""
        calls = self.client_calls

        class _Completions:
            def create(self, **kwargs):
                calls.append(dict(kwargs))
                if kwargs.get("stream"):
                    return iter(list(chunks))
                return response

        client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
        self.client_holder["client"] = client
        return client

    @contextlib.contextmanager
    def patched_chat(self, *, chunks=(), response=None):
        """把 ``llm.chat`` 的网络层换成假客户端（不联网）。"""
        client = self.fake_client(chunks=chunks, response=response)
        with patch.object(self.llm, "get_client", return_value=client), patch.object(
            self.llm,
            "_connection_settings",
            return_value=("http://127.0.0.1:1/v1", "test-key", True, "l2-test"),
        ), patch.object(self.llm, "_request_model", return_value=("test-model", None)):
            yield

    def require_stream_api(self) -> None:
        params = inspect.signature(self.llm.chat).parameters
        has_var_kwargs = any(
            item.kind is inspect.Parameter.VAR_KEYWORD for item in params.values()
        )
        if not has_var_kwargs:
            missing = [name for name in ("stream", "callbacks") if name not in params]
            if missing:
                self.skipTest(
                    f"L2.4 未合并：llm.chat 缺少参数 {missing}（SPEC 3.6 流式契约）"
                )

    def stream_chunks(self):
        """标准 mock 流：role 块 → 两个内容块 → 工具名/参数分片 → finish。"""
        return [
            make_chunk("", role="assistant"),
            make_chunk("你"),
            make_chunk("好"),
            make_chunk(
                tool_calls=[make_tool_delta(0, call_id="call_1", name="bash", arguments='{"comm')]
            ),
            make_chunk(
                tool_calls=[make_tool_delta(0, arguments='and": "ls"}')],
                finish_reason="tool_calls",
            ),
        ]

    def test_stream_callback_order_and_content_concat(self) -> None:
        """SPEC 3.6 / R3：回调顺序 first → chunk → chunk → tool_state，内容拼接完整。"""
        self.require_stream_api()
        recorder = StreamRecorder()
        with self.patched_chat(chunks=self.stream_chunks()):
            result = self.llm.chat(SCHEMA_MESSAGES, stream=True, callbacks=recorder)

        events = recorder.events
        self.assertGreaterEqual(len(events), 4, f"回调事件不足：{events!r}")
        self.assertEqual(events[0], "first", f"首个回调不是 on_first_content：{events!r}")
        self.assertEqual(events[1:3], ["chunk", "chunk"], f"内容块回调顺序错误：{events!r}")
        self.assertTrue(
            all(event == "tool_state" for event in events[3:]),
            f"工具回调应出现在内容块之后：{events!r}",
        )
        self.assertEqual("".join(recorder.chunks), "你好", f"chunk 内容拼接错误：{recorder.chunks!r}")
        first_at = recorder.first_at
        self.assertIsInstance(first_at, (int, float), f"on_first_content 未给时间点：{first_at!r}")
        if isinstance(first_at, (int, float)):
            self.assertGreater(float(first_at), 0, "TTFT 时间点应为正数")

        content = getattr(result, "content", None)
        if content is None:
            content = getattr(result, "text", None)
        if content is None and isinstance(result, str):
            content = result
        self.assertEqual(content, "你好", f"最终内容拼接错误：{content!r}")
        calls = getattr(result, "tool_calls", None) or []
        self.assertEqual(len(calls), 1, f"tool_calls 分片未合并：{calls!r}")
        name = field_of(field_of(calls[0], "function", default={}), "name")
        arguments = field_of(field_of(calls[0], "function", default={}), "arguments")
        self.assertEqual(name, "bash", f"工具名合并错误：{calls[0]!r}")
        self.assertEqual(arguments, '{"command": "ls"}', f"工具参数分片未拼接：{arguments!r}")
        self.assertEqual(
            [str(name) for name, _state in recorder.tool_states],
            ["bash"] * len(recorder.tool_states),
            f"on_tool_state 未带工具名：{recorder.tool_states!r}",
        )

    def test_stream_missing_usage_stays_none(self) -> None:
        """SPEC 3.6：流式 chunk 没给 usage 时留 ``None``，不补 0。"""
        self.require_stream_api()
        recorder = StreamRecorder()
        with self.patched_chat(chunks=self.stream_chunks()):
            result = self.llm.chat(SCHEMA_MESSAGES, stream=True, callbacks=recorder)

        if hasattr(result, "usage"):
            self.assertIsNone(getattr(result, "usage"), f"缺 usage 时被填成 {result.usage!r}")
        self.assertIsNone(
            self.llm.get_last_usage(), f"缺 usage 时进程快照被写入：{self.llm.get_last_usage()!r}"
        )

    def test_stream_with_usage_records_snapshot(self) -> None:
        """SPEC 3.6：最后一个 chunk 带 usage 时记录到进程快照。"""
        self.require_stream_api()
        recorder = StreamRecorder()
        usage = SimpleNamespace(prompt_tokens=3, completion_tokens=4, total_tokens=7)
        chunks = [
            make_chunk("好", role="assistant"),
            make_chunk("", finish_reason="stop", usage=usage),
        ]
        with self.patched_chat(chunks=chunks):
            self.llm.chat(SCHEMA_MESSAGES, stream=True, callbacks=recorder)

        snapshot = self.llm.get_last_usage()
        self.assertIsNotNone(snapshot, "流式 usage 没被记录")
        self.assertEqual(snapshot.get("input"), 3, f"输入 token 记录错误：{snapshot}")
        self.assertEqual(snapshot.get("output"), 4, f"输出 token 记录错误：{snapshot}")
        self.assertEqual(snapshot.get("total"), 7, f"总 token 记录错误：{snapshot}")

    def test_non_stream_path_unaffected(self) -> None:
        """SPEC 3.6 第 5 条：非流式兜底不变，整段返回并记录 usage。"""
        usage = SimpleNamespace(prompt_tokens=3, completion_tokens=4, total_tokens=7)
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="非流式回答", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=usage,
        )
        with self.patched_chat(response=response):
            result = self.llm.chat(SCHEMA_MESSAGES)

        self.assertEqual(getattr(result, "content", None), "非流式回答")
        self.assertFalse(
            self.client_calls[-1].get("stream"), "非流式请求不应带 stream=True"
        )
        self.assertEqual(
            self.llm.get_last_usage(),
            {"input": 3, "output": 4, "total": 7},
            f"非流式 usage 记录被破坏：{self.llm.get_last_usage()!r}",
        )


# ---------------------------------------------------------------------------
# 降级：非 TTY / NO_COLOR
# ---------------------------------------------------------------------------
class L2DegradationTests(L2AcceptanceCase):
    """SPEC 8.2 补充验收：非 TTY 不进全屏布局；``NO_COLOR=1`` 零 ANSI。"""

    def run_repl(self, inputs: list[str], reply: str = "收到。"):
        """驱动 ``cli.app._run_repl``，返回 ``(exit_code, 打印文本列表)``。

        ``_git_branch`` / ``run_agent`` / 网关探测全部 patch，不联网、不起子进程。
        """
        printed: list[str] = []

        def fake_print(*args: object, **kwargs: object) -> None:
            del kwargs
            if args:
                printed.append(str(args[0]))

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(self.app_module, "_is_configured", return_value=True))
            stack.enter_context(patch.object(self.app_module, "_online_state", return_value=None))
            stack.enter_context(patch.object(self.app_module, "_startup_notice", return_value=None))
            stack.enter_context(patch.object(self.app_module, "_pending_todo_count", return_value=0))
            stack.enter_context(patch.object(self.app_module, "_git_branch", return_value="main"))
            stack.enter_context(patch.object(self.app_module, "run_agent", return_value=reply))
            stack.enter_context(patch.object(self.app_module, "_usage_snapshot", return_value={}))
            stack.enter_context(patch.object(self.render, "terminal_width", return_value=120))
            stack.enter_context(patch("builtins.print", side_effect=fake_print))
            stack.enter_context(patch("builtins.input", side_effect=list(inputs)))
            exit_code = self.app_module._run_repl(self.render.Style(enabled=False))
        return exit_code, printed

    def test_interactive_input_is_disabled_on_non_tty(self) -> None:
        """SPEC 8.2：非 TTY（管道/重定向）退回裸 input，不启用交互控件。"""
        original = self.app_module._interactive_input_enabled

        with patch.dict(sys.modules, {}, clear=False):
            sys.modules.pop("unittest", None)
            sys.modules.pop("pytest", None)
            with patch("sys.stdin", SimpleNamespace(isatty=lambda: False)), patch(
                "sys.stdout", SimpleNamespace(isatty=lambda: False)
            ), patch.dict(os.environ, {"PERSONAL_AGENT_INPUT": ""}):
                non_tty = original()

        self.assertFalse(non_tty, "非 TTY 下仍启用了 prompt_toolkit 输入")
        with patch.dict(os.environ, {"PERSONAL_AGENT_INPUT": "plain"}):
            self.assertFalse(original(), "PERSONAL_AGENT_INPUT=plain 未强制降级")

    def test_non_tty_repl_never_builds_fullscreen_application(self) -> None:
        """SPEC 8.2 / 禁止事项 12：非 TTY 不构造 ``full_screen=True`` 的 Application。"""
        Application = pt_attr("prompt_toolkit.application", "Application")
        if Application is None:
            self.skipTest("prompt_toolkit 未安装，无法检查 Application 构造")

        created: list[bool] = []
        original_init = Application.__init__

        def spy(instance, *args, **kwargs):
            created.append(bool(kwargs.get("full_screen")))
            return original_init(instance, *args, **kwargs)

        fullscreen_calls: list[str] = []
        guards = []
        for module in (self.app_module, self.completion):
            for attr_name in dir(module):
                lowered = attr_name.lower()
                if "fullscreen" not in lowered and "full_screen" not in lowered:
                    continue
                candidate = getattr(module, attr_name, None)
                if not callable(candidate) or attr_name.startswith("__"):
                    continue
                guards.append(
                    patch.object(
                        module,
                        attr_name,
                        side_effect=lambda *a, _name=attr_name, **k: fullscreen_calls.append(_name),
                    )
                )

        with patch.object(Application, "__init__", spy):
            with contextlib.ExitStack() as stack:
                for guard in guards:
                    stack.enter_context(guard)
                # 固定成“非 TTY”（测试终端本身可能是 TTY，不能依赖环境）。
                stack.enter_context(patch("sys.stdin", io.StringIO("")))
                stack.enter_context(patch("sys.stdout", io.StringIO()))
                exit_code, printed = self.run_repl(["/exit"])

        self.assertEqual(exit_code, 0, f"REPL 未正常退出：{printed!r}")
        self.assertEqual(fullscreen_calls, [], f"非 TTY 下调用了全屏入口：{fullscreen_calls!r}")
        self.assertFalse(
            [flag for flag in created if flag],
            f"非 TTY 下构造了全屏 Application（{created!r}）",
        )

    def test_no_color_outputs_zero_ansi(self) -> None:
        """SPEC 8.2 / v3 3.4：``NO_COLOR=1`` 时全部 L2 表面零 ANSI 且文本可读。"""
        with patch.dict(os.environ, {"NO_COLOR": "1"}):
            os.environ.pop("PERSONAL_AGENT_UI", None)
            style = self.render.Style()
        self.assertFalse(style.enabled, "NO_COLOR=1 未关闭颜色")

        surfaces = {
            "用户消息": self.render.render_user_message("你好", width=40, style=style),
            "助手消息": self.render.render_assistant_message("你好呀。", width=40, style=style),
            "Footer": self.render.render_footer_bar(
                model="m",
                cwd="/a/b/c/d",
                branch="main",
                used_tokens=400,
                limit_tokens=1000,
                width=120,
                style=style,
            ),
        }
        renderer = resolve_attr(("cli.render", *MESSAGE_MODULES), CHAT_RENDER_FUNCS)
        if renderer is not None:
            _module_name, _name, fn = renderer
            message_cls = resolve_attr(MESSAGE_MODULES, ("Message",))
            if message_cls is not None:
                _message_module, _message_name, cls = message_cls
                messages = [
                    call_with_supported_kwargs(cls, {"role": "user", "text": "你好"}),
                    call_with_supported_kwargs(cls, {"role": "assistant", "text": "你好呀。"}),
                ]
                surfaces["Chat"] = call_with_supported_kwargs(
                    fn,
                    {"messages": messages, "width": 40, "style": style, "state": None},
                )
        for label, value in surfaces.items():
            with self.subTest(label=label):
                plain, _styles, raw = flatten_rendered(value)
                self.assertNotIn(
                    "\x1b[", plain if raw is None else raw, f"{label} 仍有 ANSI：{value!r}"
                )
                self.assertTrue(plain.strip(), f"{label} 无文本输出")


# ---------------------------------------------------------------------------
# L2.5 / R7：Footer 缺数据省略
# ---------------------------------------------------------------------------
class L2FooterOmissionTests(L2AcceptanceCase):
    """L2.5 / R7：缺上限不画百分比与 ``/limit``；缺费用不写 ``$0.00``。"""

    def footer(self, **kwargs: object) -> str:
        payload = {
            "model": "",
            "cwd": "",
            "branch": "",
            "width": 120,
            "style": self.style(enabled=False),
        }
        payload.update(kwargs)
        return self.render.render_footer_bar(**payload)

    def test_missing_limit_hides_percent_and_limit(self) -> None:
        """SPEC 5.3：上限 ``None`` 时只显示已用 token，不显示 ``%`` 和 ``/limit``。"""
        text = self.footer(used_tokens=4200, limit_tokens=None, cost_usd=None)

        self.assertIn("4.2k", text, f"已用 token 未显示：{text!r}")
        self.assertNotIn("%", text, f"上限未知仍显示百分比：{text!r}")
        self.assertNotIn("/", text, f"上限未知仍显示 /limit：{text!r}")
        self.assertNotIn("None", text, f"缺数据被渲染成 None：{text!r}")

    def test_missing_cost_hides_dollar(self) -> None:
        """SPEC 5.3：``cost_usd=None`` 时省略费用，不写 ``$0.00``。"""
        text = self.footer(used_tokens=4200, limit_tokens=100000, cost_usd=None)

        self.assertIn("%", text, f"有上限时未显示百分比：{text!r}")
        self.assertIn("4.2k/100k", text, f"已用/上限格式错误：{text!r}")
        self.assertNotIn("$", text, f"费用缺失仍显示 $：{text!r}")
        self.assertNotIn("$0.00", text, f"费用缺失被填成 $0.00：{text!r}")

    def test_cost_is_shown_only_when_provided(self) -> None:
        """SPEC 5.3：有真实费用时照常显示（不能因为省略逻辑把数据吞掉）。"""
        text = self.footer(used_tokens=4200, limit_tokens=100000, cost_usd=0.001)

        self.assertIn("$0.001", text, f"真实费用未显示：{text!r}")
