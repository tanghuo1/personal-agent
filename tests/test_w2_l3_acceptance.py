"""W2-C：L3 细节移植的独立验收测试（SPEC-UI-replica-v3 第 11 节 L3）。

本文件按 W2-C 契约写，**只读实现、只写 tests/**；全部 headless：

- ``DATA_DIR`` / ``APPDATA`` 收敛到临时目录，不联网、不启动真实终端；
- 子进程一律 monkeypatch ``subprocess.run``，不执行真实剪贴板命令；
- prompt_toolkit Application 只在内存里构造（管道输入 + ``DummyOutput``）。

六条契约与实现方：

======  ==================================================  ==========
契约     断言                                                实现方
======  ==================================================  ==========
1         ``cli.clipboard.copy_text``：三平台命令分支、       W2-B
          ``shell=True`` 禁止、``timeout``、OSC52 回退、
          全失败返回 False 不抛
2         ``Message.expanded`` 默认 False、点击切换、展开      W2-A
          含参数/结果且 ≤6 行、折叠单行、Ctrl+O 切最后一条
3         助手 fenced code → 渲染头 ``[Copy]`` + 语言名；      W2-A
          copy handler 收到纯代码；窄屏不截半个中文字
4         ``Message.thinking`` / ``thinking_level``；级别色     W2-B
          用 ``theme.thinking_*``；off / SHOW_THINKING=0 隐藏
5         spinner 10 帧 + 120ms；Chat 窗口挂 ScrollbarMargin    W2-A
6         fake 流 reasoning 分片 → ``on_reasoning`` 顺序与拼接、 W2-B
          非流式不回调
======  ==================================================  ==========

实现未合入时按仓库既有做法 ``skipTest``，原因写明缺失的契约与实现方；
A/B 合并后 rebase 复跑自动生效。
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import importlib
import io
import locale
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

#: 契约 5：L3 spinner 帧序列与刷新间隔。
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_INTERVAL_S = 0.12

#: 契约 1：各平台期望调用的剪贴板程序（首项即规格命令）。
PLATFORM_PROGRAMS = {"linux": "xclip", "darwin": "pbcopy", "win32": "clip"}

IMPL_A = "W2-A（渲染/交互：折叠卡、代码块 Copy、spinner、滚动条）"
IMPL_B = "W2-B（数据源：剪贴板、thinking、reasoning）"


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def strip_ansi(text: Any) -> str:
    """去掉 SGR 转义，按显示文本断言。"""
    return ANSI_RE.sub("", str(text))


def display_width(text: Any) -> int:
    """显示宽度（ANSI 不计宽；东亚宽字符按 2 列）。"""
    total = 0
    for char in strip_ansi(text):
        if unicodedata.combining(char):
            continue
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return total


def flatten(value: Any) -> str:
    """把渲染结果（str / list[str] / 片段）拼成一段文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(flatten(item) for item in value)
    return str(value)


def field_names(cls: type) -> tuple[str, ...]:
    """dataclass 字段名（非 dataclass 退回类注解）。"""
    if dataclasses.is_dataclass(cls):
        return tuple(item.name for item in dataclasses.fields(cls))
    return tuple(getattr(cls, "__annotations__", {}) or ())


def field_default(cls: type, name: str) -> Any:
    """dataclass 字段默认值；取不到时返回 ``None`` 并由调用方断言存在性。"""
    if not dataclasses.is_dataclass(cls):
        return getattr(cls, name, None)
    for item in dataclasses.fields(cls):
        if item.name != name:
            continue
        if item.default is not dataclasses.MISSING:
            return item.default
        if item.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
            return item.default_factory()  # type: ignore[misc]
    return None


class FakeStdout:
    """可捕获写入的 stdout 替身；``failing=True`` 时任何 IO 都抛 OSError。"""

    def __init__(self, failing: bool = False) -> None:
        self.failing = failing
        self._text = io.StringIO()
        self.buffer = self  # OSC52 有些实现走 sys.stdout.buffer.write

    def getvalue(self) -> str:
        return self._text.getvalue()

    def isatty(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self.failing:
            raise OSError("stdout unavailable")
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8", "replace")
        return self._text.write(str(data))

    def flush(self) -> None:
        if self.failing:
            raise OSError("stdout unavailable")
        self._text.flush()


class RecordingRun:
    """假 ``subprocess.run``：记录调用参数，按预设返回码 / 异常响应。"""

    def __init__(self, returncode: int = 0, exc: Exception | None = None) -> None:
        self.returncode = returncode
        self.exc = exc
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    def __call__(self, args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(returncode=self.returncode, stdout=b"", stderr=b"")


# ---------------------------------------------------------------------------
# 共用基类：环境隔离 + 缺失实现的 skip 口径
# ---------------------------------------------------------------------------
class L3Case(unittest.TestCase):
    """临时 DATA_DIR / 无颜色 / 逐模块 import 的验收测试基类。"""

    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.repo_root = Path(__file__).resolve().parents[1]

    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="agent-w2-l3-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            "COLOR",
            "NO_COLOR",
            "PERSONAL_AGENT_UI",
            "PERSONAL_AGENT_INPUT",
            "PERSONAL_AGENT_DEBUG",
            "THINKING_LEVEL",
            "SHOW_THINKING",
        ):
            os.environ.pop(name, None)
        os.environ.update(
            {
                "DATA_DIR": str(root / "data"),
                "APPDATA": str(root / "appdata"),
                "NO_COLOR": "1",
                "PERSONAL_AGENT_INPUT": "plain",
            }
        )

    # -- 模块与属性 ---------------------------------------------------------
    def module(self, name: str) -> Any:
        """import 模块；不存在时 skip（缺谁的实现由子类说明）。"""
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:
            self.skipTest(f"模块缺失：{name}（{exc}）")

    def repo_module(self, name: str, impl: str) -> Any:
        """import 且确认模块来自**当前 checkout**（防止 editable 安装串仓）。"""
        module = self.module(name)
        path = Path(getattr(module, "__file__", "") or "").resolve()
        if path and self.repo_root not in path.parents:
            self.skipTest(
                f"{impl}：{name} 来自另一个 checkout（{path}），"
                f"当前仓库 {self.repo_root} 里还没有它；合并后复跑"
            )
        return module

    def require_attr(self, module: Any, name: str, impl: str, what: str) -> Any:
        """取模块属性；缺失时 skip 并指明契约与实现方。"""
        value = getattr(module, name, None)
        if value is None:
            self.skipTest(f"{impl} 未合入：缺少 {module.__name__}.{name}（{what}）")
        return value

    def require_fields(self, cls: type, names: tuple[str, ...], impl: str) -> None:
        """确认 ``cls`` 有契约要求的字段；缺失时 skip。"""
        present = field_names(cls)
        missing = [name for name in names if name not in present]
        if missing:
            self.skipTest(
                f"{impl} 未合入：{cls.__name__} 缺少字段 "
                f"{', '.join(missing)}（当前字段：{', '.join(present)}）"
            )

    def require_source(self, relpath: str, needles: tuple[str, ...], impl: str, what: str) -> None:
        """检查实现文件里已有某特性（用于“没合入”与“合入但写错”区分）。"""
        path = self.repo_root / relpath
        if not path.is_file():
            self.skipTest(f"{impl} 未合入：{relpath} 不存在（{what}）")
        source = path.read_text(encoding="utf-8", errors="replace")
        missing = [needle for needle in needles if needle not in source]
        if missing:
            self.skipTest(
                f"{impl} 未合入：{relpath} 里没有 {', '.join(missing)}（{what}）"
            )

    # -- 渲染 / 布局 -------------------------------------------------------
    def style(self, enabled: bool = False) -> Any:
        """显式开关的 ``render.Style``（不依赖真实 TTY）。"""
        render = self.module("cli.render")
        return render.Style(enabled=enabled)

    @contextlib.contextmanager
    def app_session(self):
        """内存里的 prompt_toolkit 会话（管道输入 + 假输出），不启动真实终端。"""
        try:
            application = importlib.import_module("prompt_toolkit.application")
            pt_input = importlib.import_module("prompt_toolkit.input")
            pt_output = importlib.import_module("prompt_toolkit.output")
        except ModuleNotFoundError:
            self.skipTest("prompt_toolkit 未安装，无法 headless 构造布局")
        with pt_input.create_pipe_input() as pipe:
            with application.create_app_session(
                input=pipe, output=pt_output.DummyOutput()
            ):
                yield pipe

    def build_app(self, screen: Any, size: tuple[int, int] = (100, 32)) -> Any:
        """在内存会话里构造四段全屏 Application；入口缺失时 skip。"""
        completion = self.module("cli.completion")
        pt_output = importlib.import_module("prompt_toolkit.output")

        with self.app_session() as pipe:
            try:
                return completion.build_prompt_application(
                    None,
                    screen=screen,
                    full_screen=True,
                    size=size,
                    input=pipe,
                    output=pt_output.DummyOutput(),
                )
            except TypeError as exc:
                self.skipTest(
                    f"{IMPL_A} 未合入：build_prompt_application 不接受 "
                    f"screen/size（{exc}）"
                )


# ===========================================================================
# 契约 1：剪贴板
# ===========================================================================
class ClipboardTests(L3Case):
    """``cli.clipboard.copy_text`` 的平台分支、OSC52 回退与失败语义。"""

    def clipboard(self) -> tuple[Any, Any]:
        module = self.repo_module("cli.clipboard", IMPL_B)
        copy_text = getattr(module, "copy_text", None)
        if not callable(copy_text):
            self.skipTest(f"{IMPL_B} 未合入：cli.clipboard.copy_text 不存在")
        return module, copy_text

    @contextlib.contextmanager
    def platform(self, kind: str):
        """把平台探测指向 linux / darwin / win32（只改探测面，不替实现决策）。"""
        module, _ = self.clipboard()
        sysplat = {"linux": "linux", "darwin": "darwin", "win32": "win32"}[kind]
        system = {"linux": "Linux", "darwin": "Darwin", "win32": "Windows"}[kind]
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "platform", sysplat))
            stack.enter_context(
                patch.object(os, "name", "nt" if kind == "win32" else "posix")
            )
            stack.enter_context(patch("platform.system", return_value=system))
            # 模块级平台快照（例如 ``_PLATFORM = sys.platform``）也要跟着走。
            for attr in ("_platform", "_PLATFORM", "_sys_platform", "OS_NAME"):
                original = getattr(module, attr, None)
                if isinstance(original, str):
                    value = system if original in ("Windows", "Linux", "Darwin") else sysplat
                    stack.enter_context(patch.object(module, attr, value))
            yield module, sysplat

    def stub_which(self, module: Any) -> None:
        """``shutil.which`` 一律命中：不依赖测试机是否装了剪贴板工具。"""
        patcher = patch.object(
            module.shutil, "which", side_effect=lambda name, *a, **k: f"/usr/bin/{name}"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- 用例 ---------------------------------------------------------------
    def test_platform_command_has_no_shell_and_has_timeout(self) -> None:
        """契约 1：三平台分别调用对应命令；argv 序列、无 shell=True、有 timeout。"""
        for kind, program in PLATFORM_PROGRAMS.items():
            with self.subTest(platform=kind):
                with self.platform(kind) as (module, _sysplat):
                    copy_text = module.copy_text
                    self.stub_which(module)
                    runner = RecordingRun(returncode=0)
                    stdout = FakeStdout()
                    with patch("subprocess.run", new=runner):
                        with patch.object(sys, "stdout", stdout):
                            result = copy_text("粘贴内容")

                    self.assertTrue(
                        result, f"{kind}：命令成功时 copy_text 应返回 True"
                    )
                    self.assertTrue(
                        runner.calls, f"{kind}：没有调用 subprocess.run"
                    )
                    args, kwargs = runner.calls[0]
                    self.assertIsInstance(
                        args,
                        (list, tuple),
                        f"{kind}：必须用 argv 序列（实际 {type(args).__name__}）",
                    )
                    self.assertEqual(
                        Path(str(args[0])).name,
                        program,
                        f"{kind}：期望调用 {program}，实际 {args!r}",
                    )
                    self.assertNotEqual(
                        kwargs.get("shell"),
                        True,
                        f"{kind}：剪贴板命令禁止 shell=True（注入风险）",
                    )
                    timeout = kwargs.get("timeout")
                    if timeout is None:
                        self.fail(f"{kind}：subprocess.run 必须传 timeout")
                    self.assertGreater(
                        float(timeout), 0, f"{kind}：timeout 必须为正"
                    )
                    payload = kwargs.get("input")
                    if not isinstance(payload, (bytes, bytearray)):
                        self.fail(f"{kind}：正文应通过 input 传入 bytes")
                    self.assertIn(
                        "粘贴内容",
                        self.payload_texts(kind, bytes(payload)),
                        f"{kind}：传给命令的正文被改动",
                    )

    @staticmethod
    def payload_texts(kind: str, payload: bytes) -> list[str]:
        """按平台可接受的编码还原 stdin 正文（UTF-8 / 本地代码页 / UTF-16LE）。"""
        encodings = ["utf-8"]
        if kind == "win32":
            preferred = locale.getpreferredencoding(False) or ""
            encodings.extend([preferred, "cp936", "utf-16-le", "cp1252"])
        texts: list[str] = []
        for encoding in encodings:
            if not encoding:
                continue
            try:
                texts.append(payload.decode(encoding))
            except (LookupError, UnicodeDecodeError):
                continue
        return texts

    def test_command_failure_falls_back_to_osc52(self) -> None:
        """契约 1：命令失败时向 stdout 写 OSC52（``\\x1b]52;c;``）。"""
        with self.platform("linux") as (module, _sysplat):
            self.stub_which(module)
            runner = RecordingRun(returncode=1)
            stdout = FakeStdout()
            with patch("subprocess.run", new=runner):
                with patch.object(sys, "stdout", stdout):
                    module.copy_text("回退内容")

        out = stdout.getvalue()
        self.assertIn(
            "\x1b]52;c;",
            out,
            f"命令失败后未回退 OSC52；stdout 实际内容：{out!r}",
        )
        encoded = out.split("\x1b]52;c;", 1)[1]
        encoded = encoded.split("\x07", 1)[0].strip()
        self.assertEqual(
            base64.b64decode(encoded + "===").decode("utf-8"),
            "回退内容",
            f"OSC52 载荷不是原文的 base64：{encoded!r}",
        )

    def test_all_failures_return_false_without_raising(self) -> None:
        """契约 1：命令与 OSC52 全失败时返回 False，且不抛异常。"""
        with self.platform("linux") as (module, _sysplat):
            self.stub_which(module)
            runner = RecordingRun(exc=OSError("剪贴板后端不可用"))
            stdout = FakeStdout(failing=True)
            with patch("subprocess.run", new=runner):
                with patch.object(sys, "stdout", stdout):
                    try:
                        result = module.copy_text("无法复制")
                    except Exception as exc:  # noqa: BLE001 - 契约要求不抛
                        self.fail(f"copy_text 不应抛异常，实际抛出 {exc!r}")

        self.assertIs(
            result, False, "命令与 OSC52 全失败时必须返回 False"
        )


# ===========================================================================
# 契约 2：工具折叠卡
# ===========================================================================
class ToolCardFoldTests(L3Case):
    """``Message.expanded``、点击切换、展开/折叠渲染与 Ctrl+O。"""

    RESULT = "2 files changed"
    COMMAND = "git status"

    def messages_api(self) -> Any:
        return self.repo_module("cli.messages", IMPL_A)

    def require_expanded(self) -> Any:
        messages = self.messages_api()
        self.require_fields(messages.Message, ("expanded",), IMPL_A)
        return messages

    def make_tool(self, *, expanded: bool = False, result: str | None = None) -> Any:
        messages = self.require_expanded()
        return messages.Message(
            role="tool",
            tool_name="bash",
            state="done",
            expanded=expanded,
            tool_calls=[
                {
                    "name": "bash",
                    "params": {"command": self.COMMAND},
                    "result": {"ok": True, "message": result or self.RESULT},
                    "duration_s": 0.4,
                }
            ],
        )

    def transcript(self, *messages_: Any) -> Any:
        return self.messages_api().Transcript(list(messages_))

    def require_screen(self) -> Any:
        messages = self.require_expanded()
        for name, what in (
            ("MessageScreen", "四段布局的 Chat 内容来源"),
            ("ChatAction", "行级点击语义"),
            ("ACTION_TOGGLE_TOOL", "工具卡片的点击动作"),
        ):
            self.require_attr(messages, name, IMPL_A, what)
        return messages

    def make_screen(self, transcript: Any) -> Any:
        messages = self.require_screen()
        return messages.MessageScreen(transcript, self.style(False))

    def tool_actions(self, message: Any, screen: Any) -> list[Any]:
        """Chat 行里该工具消息的点击动作（等价于 PT 层的鼠标命中）。"""
        messages = self.require_screen()
        rows = messages.message_rows(message, 80, self.style(False))
        actions = [action for _line, action in rows if action is not None]
        self.assertTrue(actions, "工具消息的行上没有注册任何点击动作")
        for action in actions:
            self.assertEqual(
                action.kind,
                messages.ACTION_TOGGLE_TOOL,
                f"工具行的点击动作应为 toggle，实际 {action.kind!r}",
            )
            self.assertEqual(
                action.message_id, message.id, "点击动作没有指向该工具消息"
            )
        del screen
        return actions

    # -- 用例 ---------------------------------------------------------------
    def test_message_expanded_defaults_to_false(self) -> None:
        """契约 2：``Message.expanded`` 存在且默认 False。"""
        messages = self.require_expanded()
        self.assertIs(
            field_default(messages.Message, "expanded"),
            False,
            "Message.expanded 的默认值必须是 False",
        )
        self.assertFalse(messages.Message(role="tool").expanded)
        self.assertTrue(messages.Message(role="tool", expanded=True).expanded)

    def test_click_handler_toggles_expanded(self) -> None:
        """契约 2：点击 handler（apply_action）在 True/False 之间切换。"""
        message = self.make_tool()
        transcript = self.transcript(message)
        screen = self.make_screen(transcript)
        action = self.tool_actions(message, screen)[0]

        screen.apply_action(action)
        updated = self.lookup(transcript, message.id)
        self.assertTrue(updated.expanded, "点击一次后应展开")

        screen.apply_action(action)
        updated = self.lookup(transcript, message.id)
        self.assertFalse(updated.expanded, "再点一次应折叠回单行")

    def test_expanded_card_shows_params_and_result_up_to_six_lines(self) -> None:
        """契约 2：展开渲染含参数与结果，最多 6 行。"""
        messages = self.require_expanded()
        message = self.make_tool(expanded=True)
        lines = messages.message_lines(message, 80, self.style(False))
        body = strip_ansi(flatten(lines))

        self.assertGreater(len(lines), 1, "展开态不应仍是单行")
        self.assertLessEqual(
            len(lines), 6, f"展开卡片最多 6 行，实际 {len(lines)} 行：{body!r}"
        )
        self.assertIn(self.COMMAND, body, "展开卡片缺少工具参数")
        self.assertIn(self.RESULT, body, "展开卡片缺少工具结果")

    def test_expanded_card_caps_long_result_at_six_lines(self) -> None:
        """契约 2：结果很长时也最多 6 行（不撑爆 Chat）。"""
        messages = self.require_expanded()
        long_result = "\n".join(f"第 {index} 行输出" for index in range(40))
        message = self.make_tool(expanded=True, result=long_result)
        lines = messages.message_lines(message, 60, self.style(False))

        self.assertGreater(len(lines), 1, "展开态不应仍是单行")
        self.assertLessEqual(
            len(lines), 6, f"超长结果也必须收敛到 6 行，实际 {len(lines)} 行"
        )

    def test_collapsed_tool_renders_single_line(self) -> None:
        """契约 2：折叠态只有一行摘要（工具名 + 参数），不含结果详情。"""
        messages = self.require_expanded()
        message = self.make_tool()
        lines = messages.message_lines(message, 80, self.style(False))
        body = strip_ansi(flatten(lines))

        self.assertEqual(len(lines), 1, f"折叠态应为单行，实际 {len(lines)} 行：{body!r}")
        self.assertIn("bash", body, "折叠单行应包含工具名")
        self.assertIn(self.COMMAND, body, "折叠单行应包含参数摘要")

    def test_ctrl_o_toggles_last_tool_row(self) -> None:
        """契约 2：Ctrl+O 只切换**最后一条**工具行。"""
        messages = self.require_screen()
        first = self.make_tool()
        last = self.make_tool()
        transcript = self.transcript(
            first, messages.Message(role="user", text="看一下"), last
        )
        screen = self.make_screen(transcript)
        app = self.build_app(screen)

        bindings = [
            binding
            for binding in app.key_bindings.get_bindings_for_keys(("c-o",))
            if tuple(str(getattr(key, "value", key)) for key in binding.keys) == ("c-o",)
            and getattr(binding.handler, "__module__", "").startswith("cli.")
        ]
        self.assertTrue(
            bindings,
            "Ctrl+O 没有注册为全屏快捷键（契约 2 的键盘备用入口）",
        )
        event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: None))
        for binding in bindings:
            binding.handler(event)

        self.assertTrue(
            self.lookup(transcript, last.id).expanded, "Ctrl+O 没有展开最后一条工具行"
        )
        self.assertFalse(
            self.lookup(transcript, first.id).expanded,
            "Ctrl+O 不应动到更早的工具行",
        )

        for binding in bindings:
            binding.handler(event)
        self.assertFalse(
            self.lookup(transcript, last.id).expanded, "再按一次 Ctrl+O 应收起"
        )

    @staticmethod
    def lookup(transcript: Any, message_id: str) -> Any:
        for message in transcript.snapshot():
            if getattr(message, "id", None) == message_id:
                return message
        raise AssertionError(f"transcript 里找不到消息 {message_id}")


# ===========================================================================
# 契约 3：代码块 Copy
# ===========================================================================
class CodeBlockCopyTests(L3Case):
    """助手 fenced code 的 ``[Copy]`` 头、复制纯代码与窄屏截断。"""

    CODE = "print('你好')\nx = 1"
    MARKDOWN = (
        "先看这段代码：\n\n"
        "```python\n"
        f"{CODE}\n"
        "```\n\n"
        "就这样。"
    )

    def messages_api(self) -> Any:
        return self.repo_module("cli.messages", IMPL_A)

    def require_copy_action(self) -> tuple[Any, Any]:
        messages = self.messages_api()
        for name, what in (
            ("ChatAction", "行级点击语义"),
            ("ACTION_COPY", "代码块的复制动作"),
            ("message_rows", "逐行渲染 + 行级语义"),
        ):
            self.require_attr(messages, name, IMPL_A, what)
        return messages, messages.ACTION_COPY

    def copy_rows(self, message: Any, width: int = 80) -> list[tuple[str, Any]]:
        """该助手消息里挂复制动作的行（即代码块标题行）。"""
        messages, action_copy = self.require_copy_action()
        rows = messages.message_rows(message, width, self.style(False))
        picked: list[tuple[str, Any]] = []
        for line, action in rows:
            if action is None:
                continue
            self.assertEqual(
                action.kind,
                action_copy,
                f"助手消息只应有复制动作，实际 {action.kind!r}",
            )
            picked.append((line, action))
        return picked

    # -- 用例 ---------------------------------------------------------------
    def test_code_block_head_has_copy_label_and_language(self) -> None:
        """契约 3：fenced code 的渲染头含 ``[Copy]`` 与语言名。"""
        messages = self.messages_api()
        message = messages.Message(role="assistant", text=self.MARKDOWN)

        rows = self.copy_rows(message)
        self.assertEqual(
            len(rows), 1, f"一个代码块应恰有一行复制头，实际 {len(rows)} 行"
        )
        head, _action = rows[0]
        self.assertIn("[Copy]", head, f"代码块头缺少 [Copy]：{head!r}")
        self.assertIn("python", head, f"代码块头缺少语言名：{head!r}")

    def test_copy_handler_receives_plain_code_without_fence(self) -> None:
        """契约 3：复制动作的文本是纯代码（无围栏、无解释文字）。"""
        messages = self.messages_api()
        message = messages.Message(role="assistant", text=self.MARKDOWN)
        _head, action = self.copy_rows(message)[0]

        self.assertEqual(
            action.text.strip(), self.CODE, f"复制文本应为纯代码，实际 {action.text!r}"
        )
        self.assertNotIn("```", action.text, "复制文本不应包含围栏标记")

        transcript = messages.Transcript([message])
        copied: list[str] = []
        screen = messages.MessageScreen(
            transcript, self.style(False), copier=lambda text: copied.append(text) or True
        )
        screen.apply_action(action)
        self.assertEqual(
            copied, [self.CODE], f"copy handler 收到的不是纯代码：{copied!r}"
        )

    def test_two_code_blocks_copy_their_own_bodies_in_order(self) -> None:
        """契约 3：多个代码块的复制文本按顺序一一对应。"""
        messages = self.messages_api()
        text = "```bash\nls -la\n```\n\n中间说明\n\n```python\nprint(1)\n```"
        message = messages.Message(role="assistant", text=text)
        bodies = [action.text for _line, action in self.copy_rows(message)]
        self.assertEqual(
            [body.strip() for body in bodies],
            ["ls -la", "print(1)"],
            f"代码块与复制文本没有按顺序对应：{bodies!r}",
        )

    def test_narrow_width_never_cuts_a_chinese_char(self) -> None:
        """契约 3：窄屏按显示宽度截断，不留下半个中文字。"""
        self.require_copy_action()  # 代码块框线是 L3 能力，未合入时 skip
        messages = self.messages_api()
        code = "中文注释要完整显示，不能截半个字。"
        message = messages.Message(
            role="assistant", text=f"```python\n{code}\n```"
        )
        for width in range(12, 31):
            with self.subTest(width=width):
                lines = messages.message_lines(message, width, self.style(False))
                self.assertTrue(lines, f"width={width} 时没有渲染出内容")
                for line in lines:
                    plain = strip_ansi(line)
                    self.assertLessEqual(
                        display_width(plain),
                        width,
                        f"width={width} 的行超宽：{plain!r}",
                    )
                    self.assertNotIn("\ufffd", plain, f"出现替换字符：{plain!r}")
                    if not plain.startswith(("╭", "╰")):
                        stripped = plain.rstrip("…").rstrip()
                        self.assertTrue(
                            code.startswith(stripped),
                            f"width={width} 的代码行不是原文前缀（截断了半个字）："
                            f"{plain!r}",
                        )


# ===========================================================================
# 契约 4：thinking
# ===========================================================================
class ThinkingTests(L3Case):
    """``Message.thinking`` / ``thinking_level`` 与级别色、隐藏规则。"""

    BODY = "先想清楚再回答。"

    def messages_api(self) -> Any:
        return self.repo_module("cli.messages", IMPL_A)

    def require_thinking(self) -> Any:
        messages = self.messages_api()
        self.require_fields(
            messages.Message, ("thinking", "thinking_level"), IMPL_B
        )
        return messages

    def render_thinking(self, level: str | None, *, show: str | None = "1") -> str:
        """渲染一条带推理原文的助手消息（可显式开关 SHOW_THINKING）。"""
        messages = self.require_thinking()
        if show is None:
            os.environ.pop("SHOW_THINKING", None)
        else:
            os.environ["SHOW_THINKING"] = show
        message = messages.Message(
            role="assistant",
            text="回答。",
            thinking=self.BODY,
            thinking_level=level,
        )
        return flatten(messages.message_lines(message, 80, self.style(True)))

    # -- 用例 ---------------------------------------------------------------
    def test_message_has_thinking_fields(self) -> None:
        """契约 4：Message 同时有 thinking / thinking_level，默认空。"""
        messages = self.require_thinking()
        self.assertEqual(
            field_default(messages.Message, "thinking"), "", "thinking 默认应为空串"
        )
        self.assertIsNone(
            field_default(messages.Message, "thinking_level"),
            "thinking_level 默认应为 None（未知级别）",
        )
        message = messages.Message(thinking=self.BODY, thinking_level="high")
        self.assertEqual(message.thinking, self.BODY)
        self.assertEqual(message.thinking_level, "high")

    def test_each_level_uses_its_theme_token(self) -> None:
        """契约 4：各级别用 theme 的 thinking_* 令牌着色。"""
        theme = self.repo_module("cli.theme", IMPL_B)
        for level in ("minimal", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(level=level):
                rendered = self.render_thinking(level)
                token = theme.thinking_token(level)
                self.assertEqual(
                    token, f"thinking_{level}", f"{level} 没有映射到 thinking_* 令牌"
                )
                self.assertIn(
                    theme.ansi_fg(token),
                    rendered,
                    f"{level} 的 thinking 行没有使用 {token} 的颜色",
                )
                self.assertIn(self.BODY, strip_ansi(rendered), "thinking 原文没渲染")

    def test_thinking_hidden_when_show_thinking_zero(self) -> None:
        """契约 4：``SHOW_THINKING=0`` 时不显示推理原文。"""
        rendered = self.render_thinking("high", show="0")
        plain = strip_ansi(rendered)
        self.assertNotIn(self.BODY, plain, f"SHOW_THINKING=0 仍显示原文：{plain!r}")
        self.assertTrue(plain.strip(), "隐藏原文后应保留一行 thinking 摘要")

    def test_thinking_hidden_when_level_off(self) -> None:
        """契约 4：``THINKING_LEVEL=off`` 时不显示推理原文。"""
        os.environ["THINKING_LEVEL"] = "off"
        os.environ["SHOW_THINKING"] = "1"
        config = self.repo_module("agent.config", IMPL_B)
        get_level = self.require_attr(
            config, "get_thinking_level", IMPL_B, "THINKING_LEVEL 配置读取"
        )
        level = get_level()
        self.assertEqual(level, "off", f"THINKING_LEVEL=off 没有被读到：{level!r}")

        rendered = self.render_thinking(level)
        plain = strip_ansi(rendered)
        self.assertNotIn(self.BODY, plain, f"级别 off 仍显示原文：{plain!r}")
        self.assertTrue(plain.strip(), "隐藏原文后应保留一行 thinking 摘要")

    def test_thinking_shown_when_enabled(self) -> None:
        """契约 4：``SHOW_THINKING=1`` 且级别非 off 时显示原文（对照用例）。"""
        rendered = self.render_thinking("high", show="1")
        self.assertIn(
            self.BODY,
            strip_ansi(rendered),
            "SHOW_THINKING=1 时推理原文应可见（否则上面的隐藏用例失去意义）",
        )


# ===========================================================================
# 契约 5：spinner / 滚动条
# ===========================================================================
class SpinnerScrollbarTests(L3Case):
    """spinner 帧序列与刷新间隔、Chat 窗口的 ``ScrollbarMargin``。"""

    def test_spinner_frames_and_interval(self) -> None:
        """契约 5：10 帧 braille 序列，120ms 一帧。"""
        render = self.module("cli.render")
        frames = self.require_attr(render, "SPINNER_FRAMES", IMPL_A, "spinner 帧序列")
        self.assertEqual(frames, SPINNER_FRAMES, "spinner 帧序列与规格不一致")

        interval = self.require_attr(
            render, "SPINNER_INTERVAL_S", IMPL_A, "spinner 刷新间隔"
        )
        self.assertAlmostEqual(
            float(interval), SPINNER_INTERVAL_S, places=6,
            msg=f"spinner 间隔应为 120ms，实际 {interval!r}",
        )

        spinner_char = self.require_attr(render, "spinner_char", IMPL_A, "按帧取字符")
        cycle = [spinner_char(index) for index in range(len(SPINNER_FRAMES))]
        self.assertEqual(
            "".join(cycle), SPINNER_FRAMES, "spinner_char 没有按帧序列推进"
        )
        self.assertEqual(
            spinner_char(len(SPINNER_FRAMES)), SPINNER_FRAMES[0], "spinner 应循环回第一帧"
        )

    def test_chat_layout_has_scrollbar_margin(self) -> None:
        """契约 5：Chat 窗口挂了 ScrollbarMargin（不是全屏或别的段）。"""
        self.require_source(
            "cli/completion.py", ("ScrollbarMargin",), IMPL_A, "Chat 滚动条"
        )
        messages = self.repo_module("cli.messages", IMPL_A)
        for name, what in (
            ("MessageScreen", "四段布局的 Chat 内容来源"),
            ("Message", "消息模型"),
            ("Transcript", "消息容器"),
        ):
            self.require_attr(messages, name, IMPL_A, what)
        try:
            pt_layout = importlib.import_module("prompt_toolkit.layout")
            pt_margins = importlib.import_module("prompt_toolkit.layout.margins")
        except ModuleNotFoundError:
            self.skipTest("prompt_toolkit 未安装，无法检查布局")
        Window = pt_layout.Window
        ConditionalMargin = pt_margins.ConditionalMargin
        ScrollbarMargin = pt_margins.ScrollbarMargin

        transcript = messages.Transcript([messages.Message(role="assistant", text="hi")])
        screen = messages.MessageScreen(transcript, self.style(False))
        app = self.build_app(screen)

        chat = next(
            (
                window
                for window in self.walk_windows(app.layout.container, Window)
                if "l2.chat" in str(getattr(window, "style", ""))
            ),
            None,
        )
        self.assertIsNotNone(chat, "四段布局里找不到 Chat 窗口（style 含 l2.chat）")

        found = False
        for margin in getattr(chat, "right_margins", []) or []:
            candidate = margin
            if isinstance(margin, ConditionalMargin):
                candidate = getattr(margin, "margin", None)
            if isinstance(candidate, ScrollbarMargin):
                found = True
                break
        self.assertTrue(
            found,
            "Chat 窗口没有挂 ScrollbarMargin（right_margins="
            f"{getattr(chat, 'right_margins', None)!r}）",
        )

    @classmethod
    def walk_windows(cls, node: Any, window_cls: type):
        """递归遍历布局容器，按深度优先产出 ``Window``。"""
        if isinstance(node, window_cls):
            yield node
            return
        for child in getattr(node, "children", None) or []:
            yield from cls.walk_windows(child, window_cls)


# ===========================================================================
# 契约 6：reasoning 数据源
# ===========================================================================
class ReasoningStreamTests(L3Case):
    """fake 流 reasoning 分片 → ``on_reasoning`` 顺序与拼接；非流式不回调。"""

    def llm_api(self) -> Any:
        return self.repo_module("agent.llm", IMPL_B)

    def require_reasoning(self) -> Any:
        llm = self.llm_api()
        callbacks_cls = self.require_attr(
            llm, "StreamCallbacks", IMPL_B, "流式回调集合"
        )
        if "on_reasoning" not in field_names(callbacks_cls):
            self.skipTest(
                f"{IMPL_B} 未合入：StreamCallbacks 没有 on_reasoning"
                f"（当前字段：{', '.join(field_names(callbacks_cls))}）"
            )
        self.require_attr(llm, "normalize_callbacks", IMPL_B, "回调归一化")
        return llm

    # -- fake 客户端 -------------------------------------------------------
    @staticmethod
    def chunk(content: str | None = None, reasoning: str | None = None) -> Any:
        delta = SimpleNamespace(content=content, reasoning_content=reasoning)
        return SimpleNamespace(
            choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None
        )

    @staticmethod
    def full_response(content: str = "整段回复", reasoning: str | None = "想") -> Any:
        message = SimpleNamespace(content=content, reasoning_content=reasoning)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage=None,
        )

    def install_client(self, responses: list[Any]) -> Any:
        """把 ``agent.llm.get_client`` 换成按序返回预设结果的假客户端。"""
        llm = self.require_reasoning()

        class FakeCompletions:
            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []

            def create(self, **kwargs: Any) -> Any:
                self.calls.append(kwargs)
                if not responses:
                    raise AssertionError("fake 客户端没有更多预设响应")
                return responses.pop(0)

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions()),
        )
        for target, value in (
            ("get_client", lambda: client),
            (
                "_connection_settings",
                lambda: ("http://gateway.local/v1", "test-token", True, "test"),
            ),
        ):
            patcher = patch.object(llm, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return client

    def chat(self, *, stream: bool, callbacks: Any) -> Any:
        llm = self.require_reasoning()
        return llm.chat(
            [{"role": "user", "content": "你好"}],
            model="test-model",
            stream=stream,
            callbacks=callbacks,
        )

    # -- 用例 ---------------------------------------------------------------
    def test_reasoning_chunks_arrive_in_order(self) -> None:
        """契约 6：分片按到达顺序回调，拼接等于 reasoning_content。"""
        self.install_client(
            [[self.chunk(reasoning="想"), self.chunk(content="答"),
              self.chunk(reasoning="考"), self.chunk(content="案")]]
        )
        received: list[str] = []
        message = self.chat(stream=True, callbacks={"on_reasoning": received.append})

        self.assertEqual(
            received, ["想", "考"], f"on_reasoning 顺序/分片不对：{received!r}"
        )
        self.assertEqual(
            getattr(message, "reasoning_content", None),
            "想考",
            f"reasoning_content 拼接不对：{message!r}",
        )
        self.assertEqual(
            getattr(message, "content", None),
            "答案",
            "reasoning 分片不应混进正文 content",
        )

    def test_non_stream_does_not_fire_reasoning(self) -> None:
        """契约 6：非流式路径不触发 on_reasoning。"""
        self.install_client([self.full_response(reasoning="想")])
        received: list[str] = []
        message = self.chat(stream=False, callbacks={"on_reasoning": received.append})

        self.assertEqual(received, [], "非流式请求不应触发 on_reasoning")
        self.assertEqual(getattr(message, "content", None), "整段回复")

    def test_callbacks_carry_on_reasoning(self) -> None:
        """契约 6：StreamCallbacks / normalize_callbacks 透传 on_reasoning。"""
        llm = self.require_reasoning()

        def on_reasoning(text: str) -> None:
            del text

        callbacks = llm.StreamCallbacks(on_reasoning=on_reasoning)
        normalized = llm.normalize_callbacks(callbacks)
        self.assertIs(
            getattr(normalized, "on_reasoning", None),
            on_reasoning,
            "normalize_callbacks 丢掉了 on_reasoning",
        )
        from_dict = llm.normalize_callbacks({"on_reasoning": on_reasoning})
        self.assertIs(
            getattr(from_dict, "on_reasoning", None),
            on_reasoning,
            "normalize_callbacks 丢弃了 dict 里的 on_reasoning",
        )


if __name__ == "__main__":  # pragma: no cover - 手工运行入口
    unittest.main()