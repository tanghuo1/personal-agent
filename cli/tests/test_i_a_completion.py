"""I-A 斜杠命令自动补全验收：``CommandCompleter`` 的过滤与展示元数据。

依据 ``MASTER-PLAN-2026-12-01.md`` 第 6 节（斜杠命令自动补全方案）：
- 补全候选直接合并 ``cli.commands.COMMAND_HELP``（命令名 + 描述，与 ``/help`` 同源）；
- 输入 ``/`` 立即给出全部命令；继续输入按命令名做大小写不敏感子串过滤；
- 下拉第二列展示命令描述（展示元数据）；
- 已输入命令参数（``/model gpt-4``）后不再弹命令候选。

状态：阶段 I-A 的 ``cli/completion.py`` 仍在本分支之外（未合并），
本文件按规格写成契约测试，模块缺失时整类跳过；合并后自动生效。
接口探测是刻意宽松的：既接受 ``prompt_toolkit.Completer.get_completions``，
也接受 ``complete(text)`` 形式的模块内实现，避免把测试绑死在 A 的具体写法上。
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import unittest
from typing import Any, Iterable, cast


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class CommandCompleterCase(unittest.TestCase):
    """构造补全器并统一读取候选（命令名 + 展示元数据）。"""

    def setUp(self) -> None:
        self.commands = require_module(self, "cli.commands")
        try:
            util = importlib.util.find_spec("cli.completion")
        except ModuleNotFoundError:
            util = None
        if util is None:
            self.skipTest(
                "cli/completion.py 尚未合并（阶段 I-A 斜杠命令补全），"
                "本文件按规格先落地契约，合入后自动生效"
            )
        try:
            importlib.import_module("prompt_toolkit")
        except ModuleNotFoundError:
            self.skipTest("prompt_toolkit 未安装，无法运行补全契约测试")

        self.module = importlib.import_module("cli.completion")
        self.help_table = list(self.commands.COMMAND_HELP)
        self.help_names = [name for name, _ in self.help_table]
        self.help_descriptions = dict(self.help_table)
        self.completer = self.build_completer()

    def build_completer(self):
        """按可能的构造签名构造 ``CommandCompleter``。"""
        cls = getattr(self.module, "CommandCompleter", None)
        if cls is None:
            self.fail("cli/completion.py 中没有 CommandCompleter")
        candidates = (
            ((), {}),
            ((self.help_table,), {}),
            ((), {"commands": self.help_table}),
            ((), {"command_table": self.help_table}),
            ((), {"commands": [name for name in self.help_names]}),
        )
        for args, kwargs in candidates:
            try:
                return cls(*args, **kwargs)
            except TypeError:
                continue
        self.fail(f"CommandCompleter 无法用 {[kind for kind in ('无参', '命令表')]} 构造")
        return None

    def completions(self, text: str) -> list[Any]:
        """取补全候选：优先 prompt_toolkit 协议，其次模块内简化接口。"""
        getter = getattr(self.completer, "get_completions", None)
        if callable(getter):
            # 动态导入：prompt_toolkit 是可选运行时依赖，与实现侧保持一致写法。
            completion_module = importlib.import_module("prompt_toolkit.completion")
            document_module = importlib.import_module("prompt_toolkit.document")
            document = document_module.Document(text, len(text))
            return list(cast(Iterable[Any], getter(document, completion_module.CompleteEvent())))
        for name in ("complete", "completions", "get_completions_for"):
            helper: Any = getattr(self.completer, name, None)
            if callable(helper):
                return list(cast(Iterable[Any], helper(text)))
        self.fail("CommandCompleter 未提供 get_completions / complete(text) 接口")
        return []

    def names(self, text: str) -> list[str]:
        """候选的命令名（去掉前导 ``/`` 与首尾空白）。"""
        names: list[str] = []
        for completion in self.completions(text):
            value = getattr(completion, "text", completion)
            value = str(value or "").strip()
            if value.startswith("/"):
                value = value[1:]
            names.append(value)
        return names

    def meta(self, completion) -> str:
        """候选的展示元数据（描述列）文本。"""
        for attribute in ("display_meta_text", "display_meta"):
            value = getattr(completion, attribute, None)
            if value:
                return str(value)
        return ""


class TriggerTests(CommandCompleterCase):
    def test_slash_lists_every_command(self) -> None:
        """§6.4：输入 ``/`` 立即弹出全部命令，且与 ``/help`` 同源。"""
        names = self.names("/")

        self.assertEqual(
            sorted(set(names)),
            sorted(self.help_names),
            f"补全候选与 COMMAND_HELP 不一致：{sorted(set(names))}",
        )

    def test_non_slash_input_has_no_command_candidates(self) -> None:
        """§6.4：普通输入不弹命令下拉。"""
        self.assertEqual(self.names("hello"), [])
        self.assertEqual(self.names(""), [])


class FilterTests(CommandCompleterCase):
    def test_prefix_filter_narrows_candidates(self) -> None:
        """§6.4：继续输入按命令名子串过滤（``/mod`` → model / models）。"""
        names = set(self.names("/mod"))

        self.assertTrue(names, "``/mod`` 没有候选，过滤逻辑缺失")
        self.assertLess(set(names), set(self.help_names), "过滤后候选没有收窄")
        self.assertEqual(names, {"model", "models"} & set(self.help_names), f"候选不符合预期：{names}")

    def test_filter_is_case_insensitive(self) -> None:
        """§6.4：过滤大小写不敏感。"""
        self.assertEqual(set(self.names("/MO")), set(self.names("/mo")))
        self.assertIn("model", self.names("/MO"))

    def test_unique_prefix_filters_to_single_command(self) -> None:
        """§6.4：唯一前缀只保留一个候选（如 ``/us`` → usage）。"""
        self.assertEqual(self.names("/us"), ["usage"])

    def test_unknown_command_has_no_candidates(self) -> None:
        """§6.4：没有匹配命令时不弹候选。"""
        self.assertEqual(self.names("/zzz-not-a-command"), [])

    def test_argument_state_does_not_pop_command_menu(self) -> None:
        """§6.4/§6.5：已输入命令参数后不再弹命令候选。"""
        self.assertEqual(
            self.names("/model gpt-4"),
            [],
            "参数态仍弹出命令候选（规格要求不误弹）",
        )


class MetadataTests(CommandCompleterCase):
    def test_candidates_carry_help_descriptions(self) -> None:
        """§6.4：下拉第二列展示命令描述，与 ``/help`` 文案同源。"""
        completions = {
            (str(getattr(item, "text", item)).strip().lstrip("/")): item
            for item in self.completions("/")
        }
        for name in self.help_names:
            with self.subTest(command=name):
                self.assertIn(name, completions, f"``/{name}`` 没有候选")
                description = self.help_descriptions[name]
                metadata = self.meta(completions[name])
                self.assertTrue(metadata, f"``/{name}`` 候选缺少展示元数据/描述")
                self.assertIn(
                    description,
                    metadata,
                    f"``/{name}`` 的描述与 COMMAND_HELP 不同源：{metadata!r}",
                )


class InputControlTests(unittest.TestCase):
    """v3 8.1：输入框本身是真实控件（圆角框 + 贴边补全菜单 + 底部工具栏）。"""

    def setUp(self) -> None:
        self.module = require_module(self, "cli.completion")
        try:
            importlib.import_module("prompt_toolkit")
        except ModuleNotFoundError:
            self.skipTest("prompt_toolkit 未安装，无法运行输入控件用例")
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._pipe = self._stack.enter_context(create_pipe_input())
        self._output = DummyOutput()

    def build(self, **kwargs: Any):
        """构造输入控件 Application（管道输入 + 假输出，离线可跑）。"""
        app = self.module.build_prompt_application(
            input=self._pipe, output=self._output, **kwargs
        )
        return app, self._pipe

    def test_frame_is_rounded_and_menu_is_a_float(self) -> None:
        """输入框用圆角边框绘制，补全菜单是挂在输入控件旁的浮层。"""
        app, _pipe = self.build()

        container = app.layout.container
        floats = getattr(container, "floats", None)
        self.assertTrue(
            floats, "补全菜单必须挂在 FloatContainer 上（不能再飘到屏幕底部）"
        )

        chars: set[str] = set()

        def collect(node: Any) -> None:
            char = getattr(node, "char", None)
            if isinstance(char, str):
                chars.add(char)
            get_children: Any = getattr(node, "get_children", None)
            if callable(get_children):
                for child in get_children():  # type: ignore[union-attr]
                    collect(child)

        collect(container)
        for expected in "╭╮╰╯─│":
            self.assertIn(expected, chars, f"输入框缺少圆角框字符 {expected}")

    def test_ctrl_d_exits_with_eof(self) -> None:
        """Ctrl+D（空输入）退出 Application，语义与 ``input()`` 一致。"""
        app, pipe = self.build()
        pipe.send_text("\x04")
        with self.assertRaises(EOFError):
            app.run()

    def test_ctrl_c_interrupts(self) -> None:
        """Ctrl+C 中断当前输入。"""
        app, pipe = self.build()
        pipe.send_text("\x03")
        with self.assertRaises(KeyboardInterrupt):
            app.run()

    def test_completion_menu_stays_next_to_input(self) -> None:
        """补全菜单的浮层固定在输入框正下方（不是屏幕底部）。"""
        app, _pipe = self.build()
        floats = list(getattr(app.layout.container, "floats", []) or [])
        self.assertEqual(len(floats), 1, "补全菜单应只有一个浮层")
        top = getattr(floats[0], "top", None)
        self.assertIsNotNone(top, "补全菜单浮层应固定在输入框下方（top）")
        self.assertGreater(int(top or 0), 0, "补全菜单浮层不应贴在第 0 行")


if __name__ == "__main__":
    unittest.main()
