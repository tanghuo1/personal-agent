"""L2.3 验收：线程安全（SPEC-L2-v1.3 3.5 / REVIEW-L2-v1.3 7.3 R4 + 7.5）。

硬要求：

- 工作线程只改线程安全状态对象（锁保护的 messages / footer 快照）；
- 刷新只能走 ``loop.call_soon_threadsafe(app.invalidate)``，工作线程禁止直接改
  PT Buffer/控件、也不直接调 ``app.invalidate()``；
- 补 headless 测试：后台线程跑完一轮，主线程能观察到状态、无异常；并发 3 轮无竞态。

本文件不启动真实事件循环：用一个「只排队、不执行」的假 loop 记录
``call_soon_threadsafe`` 调用，再由测试在主线程手动排空，从而验证
「工作线程没有直接重绘」这件事本身。
"""

from __future__ import annotations

import importlib
import threading
import time
import unittest
import unittest.mock
from typing import Any

from cli import messages, render


class _RecordingLoop:
    """假事件循环：只记录 ``call_soon_threadsafe`` 的调用方与回调。"""

    def __init__(self) -> None:
        self.calls: list[tuple[threading.Thread, Any]] = []

    def call_soon_threadsafe(self, func: Any, *args: Any) -> None:
        self.calls.append((threading.current_thread(), (func, args)))

    def drain(self) -> int:
        """在主线程排空回调（模拟事件循环回到主线程执行）。"""
        drained, self.calls = self.calls, []
        for _thread, (func, args) in drained:
            func(*args)
        return len(drained)


class _FakeHandle:
    """ScreenHandle 替身：记录 invalidate / exit 及其调用线程。"""

    def __init__(self) -> None:
        self.threads: list[threading.Thread] = []
        self.exited = False
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self.threads.append(threading.current_thread())

    def exit(self, result: Any = None) -> None:
        del result
        self.exited = True

    @property
    def invalidations(self) -> int:
        with self._lock:
            return len(self.threads)


class TranscriptThreadSafetyTests(unittest.TestCase):
    """消息容器：并发写 + 并发读快照不丢、不炸。"""

    def test_concurrent_appends_are_all_kept(self) -> None:
        """3 个工作线程各追加 50 条：一条不丢。"""
        transcript = messages.Transcript()
        errors: list[BaseException] = []

        def writer(prefix: str) -> None:
            try:
                for index in range(50):
                    transcript.append(
                        messages.Message(role="assistant", text=f"{prefix}-{index}")
                    )
            except BaseException as exc:  # pragma: no cover - 失败即测试失败
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(f"t{index}",)) for index in range(3)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(len(transcript), 150)
        snapshot = transcript.snapshot()
        self.assertEqual(len(snapshot), 150)
        self.assertEqual(len({message.id for message in snapshot}), 150)

    def test_snapshot_during_writes_never_raises(self) -> None:
        """主线程边读快照、工作线程边写：不抛异常，快照内容自洽。"""
        transcript = messages.Transcript()
        stop = threading.Event()
        failures: list[BaseException] = []

        def writer() -> None:
            try:
                for index in range(200):
                    transcript.append(messages.Message(text=f"m{index}"))
            except BaseException as exc:  # pragma: no cover
                failures.append(exc)
            finally:
                stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        reads = 0
        while True:
            snapshot = transcript.snapshot()
            reads += 1
            # 快照必须是完整列表（元素都是 Message）。
            self.assertTrue(all(isinstance(item, messages.Message) for item in snapshot))
            if not thread.is_alive():
                break
            if reads > 10_000:  # pragma: no cover - 防御性上限
                break
        thread.join(10)

        self.assertEqual(failures, [])
        self.assertGreater(reads, 0)
        self.assertEqual(len(transcript), 200)

    def test_concurrent_update_keeps_single_entry(self) -> None:
        """同一条消息被并发更新：仍只有一条，最终状态是某次写入。"""
        transcript = messages.Transcript([messages.Message(role="tool", state="pending")])
        message_id = transcript.snapshot()[0].id
        errors: list[BaseException] = []

        def updater(state: str) -> None:
            try:
                transcript.update(message_id, state=state)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=updater, args=(state,))
            for state in ("done", "error", "done")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        self.assertEqual(errors, [])
        snapshot = transcript.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertIn(snapshot[0].state, {"done", "error"})


class BackgroundTurnTests(unittest.TestCase):
    """工作线程跑完一轮：主线程观察到状态、无异常、刷新只走 call_soon_threadsafe。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )
        self.driver = self.app_module._ScreenRepl(
            self.style, self.session, self.ctx, threaded=True
        )
        self.handle = _FakeHandle()
        self.loop = _RecordingLoop()
        self.driver.attach(self.handle, self.loop)

    def test_background_round_updates_state_without_direct_redraw(self) -> None:
        """后台线程跑完一轮：消息与 Footer 状态可见，且刷新全部排回主线程。"""
        release = threading.Event()

        def slow_reply(text: str, **kwargs: Any) -> str:
            release.wait(5)
            return f"回复：{text}"

        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=slow_reply
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            thread = self.driver.start_turn("你好")
            # 工作线程仍在跑：主线程此刻不应看到助手消息，也不应被阻塞。
            self.assertTrue(thread.is_alive(), "工作线程应该异步执行")
            release.set()
            thread.join(10)

        self.assertFalse(thread.is_alive(), "工作线程应在 10s 内结束")

        roles = [message.role for message in self.driver.transcript.snapshot()]
        self.assertEqual(roles, ["system", "user", "assistant"], roles)
        self.assertEqual(self.driver.transcript.snapshot()[-1].text, "回复：你好")
        self.assertEqual(self.driver.state, "✓ done")
        self.assertIsNotNone(self.driver.footer_state()["elapsed_s"])
        self.assertEqual(self.driver.footer_state()["state"], "✓ done")

        # 工作线程没有直接 invalidate：全部经 call_soon_threadsafe 排队。
        self.assertEqual(self.handle.invalidations, 0, "工作线程不得直接重绘")
        self.assertGreater(len(self.loop.calls), 0, "刷新必须排回主线程")
        for thread_ref, _callback in self.loop.calls:
            self.assertIs(thread_ref, thread, "排队应由工作线程发起（回调在主线程执行）")
        drained = self.loop.drain()
        self.assertGreater(drained, 0)
        self.assertGreater(self.handle.invalidations, 0)

    def test_background_failure_is_contained(self) -> None:
        """后台轮次抛异常：不冒到主线程，落地为错误消息。"""
        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=RuntimeError("boom")
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            thread = self.driver.start_turn("你好")
            thread.join(10)

        last = self.driver.transcript.snapshot()[-1]
        self.assertEqual(last.role, "assistant")
        self.assertEqual(last.state, "error")
        self.assertEqual(self.driver.state, "✗ error")

    def test_wait_for_turns_joins_workers(self) -> None:
        """``wait_for_turns`` 收尾：线程结束后列表不再残留活线程。"""
        with unittest.mock.patch.object(
            self.app_module, "run_agent", return_value="ok"
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            self.driver.start_turn("一")
            self.driver.wait_for_turns(10)
        self.assertEqual(self.driver._threads, [])


class ConcurrentTurnsTests(unittest.TestCase):
    """并发 3 轮无竞态：串行执行、消息成对出现、快照自洽。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )
        self.driver = self.app_module._ScreenRepl(
            self.style, self.session, self.ctx, threaded=True
        )
        self.driver.attach(_FakeHandle(), _RecordingLoop())

    def test_three_concurrent_turns(self) -> None:
        """3 轮并发：每轮 user→assistant 成对，顺序稳定，无异常。"""
        errors: list[BaseException] = []

        def reply(text: str, **kwargs: Any) -> str:
            time.sleep(0.01)
            return f"答：{text}"

        def worker(text: str) -> None:
            try:
                self.driver.run_turn(text)
            except BaseException as exc:  # pragma: no cover - 失败即测试失败
                errors.append(exc)

        with unittest.mock.patch.object(
            self.app_module, "run_agent", side_effect=reply
        ), unittest.mock.patch.object(self.app_module, "_usage_snapshot", return_value={}):
            threads = [
                threading.Thread(target=worker, args=(f"问题{index}",))
                for index in range(3)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)

        self.assertEqual(errors, [])
        snapshot = self.driver.transcript.snapshot()
        conversation = [message for message in snapshot if message.role in ("user", "assistant")]
        self.assertEqual(len(conversation), 6, conversation)
        for index in range(0, 6, 2):
            user, assistant = conversation[index], conversation[index + 1]
            self.assertEqual(user.role, "user")
            self.assertEqual(assistant.role, "assistant")
            self.assertEqual(assistant.text, f"答：{user.text}", "问答必须成对且不串台")
        self.assertEqual(len(self.driver.transcript), 7)  # 欢迎 + 3 问 + 3 答


class HeadlessApplicationThreadTests(unittest.TestCase):
    """端到端 headless：真 Application + 工作线程跑完一轮，主线程无异常。"""

    def test_application_survives_background_turn(self) -> None:
        """管道输入驱动全屏 Application：提交→后台跑→状态可见→Ctrl+D 退出。"""
        try:
            importlib.import_module("prompt_toolkit")
        except ModuleNotFoundError:  # pragma: no cover
            self.skipTest("prompt_toolkit 未安装")
        from prompt_toolkit.input import create_pipe_input  # pyright: ignore[reportMissingImports]
        from prompt_toolkit.output import DummyOutput  # pyright: ignore[reportMissingImports]

        app_module = importlib.import_module("cli.app")
        completion = importlib.import_module("cli.completion")
        style = render.Style(enabled=False)
        session = app_module.Session(10)
        ctx = app_module.command_module.CommandContext(session=session, style=style)
        driver = app_module._ScreenRepl(style, session, ctx, threaded=True)
        screen = messages.MessageScreen(
            driver.transcript, style, header=driver.header, footer=driver.footer
        )

        def feed(pipe: Any) -> None:
            """模拟用户敲一条消息，等回复落地后按 Ctrl+D。"""
            deadline = time.time() + 10
            pipe.send_text("你好\r")
            while time.time() < deadline:
                if any(
                    item.role == "assistant"
                    for item in driver.transcript.snapshot()
                ):
                    break
                time.sleep(0.02)
            pipe.send_text("\x04")

        with create_pipe_input() as pipe, unittest.mock.patch.object(
            app_module, "run_agent", return_value="收到。"
        ), unittest.mock.patch.object(app_module, "_usage_snapshot", return_value={}):
            app = completion.build_prompt_application(
                full_screen=True,
                screen=screen,
                on_submit=driver.on_submit,
                size=(100, 30),
                input=pipe,
                output=DummyOutput(),
            )
            feeder = threading.Thread(target=feed, args=(pipe,), daemon=True)
            feeder.start()
            # Ctrl+D / Ctrl+C 退出是正常路径（与 REPL 同语义），不让测试失败。
            with self.assertRaises((EOFError, KeyboardInterrupt)):
                app.run()
            feeder.join(10)
            driver.wait_for_turns(10)

        roles = [item.role for item in driver.transcript.snapshot()]
        self.assertEqual(roles, ["system", "user", "assistant"], roles)
        self.assertEqual(driver.transcript.snapshot()[-1].text, "收到。")
        self.assertEqual(driver.footer_state()["state"], "✓ done")
        self.assertEqual(driver._threads, [], "退出前应已收尾工作线程")


class RefreshThreadingTests(unittest.TestCase):
    """``refresh`` 的线程分支：主线程直绘、工作线程排回主线程。"""

    def setUp(self) -> None:
        self.app_module = importlib.import_module("cli.app")
        self.style = render.Style(enabled=False)
        self.session = self.app_module.Session(10)
        self.ctx = self.app_module.command_module.CommandContext(
            session=self.session, style=self.style
        )
        self.driver = self.app_module._ScreenRepl(self.style, self.session, self.ctx)

    def test_main_thread_refresh_calls_invalidate_directly(self) -> None:
        """主线程刷新：直接 invalidate（不经过事件循环排队）。"""
        handle = _FakeHandle()
        loop = _RecordingLoop()
        self.driver.attach(handle, loop)
        self.driver.refresh()
        self.assertEqual(handle.invalidations, 1)
        self.assertEqual(loop.calls, [])

    def test_worker_thread_refresh_goes_through_loop(self) -> None:
        """工作线程刷新：先排队，主线程排空后才真正 invalidate。"""
        handle = _FakeHandle()
        loop = _RecordingLoop()
        self.driver.attach(handle, loop)
        thread = threading.Thread(target=self.driver.refresh)
        thread.start()
        thread.join(5)
        self.assertEqual(handle.invalidations, 0, "工作线程不得直接重绘")
        self.assertEqual(len(loop.calls), 1)
        loop.drain()
        self.assertEqual(handle.invalidations, 1)

    def test_refresh_without_handle_is_noop(self) -> None:
        """未绑定句柄（降级/离线）时刷新是空操作，不抛异常。"""
        self.driver.refresh()


class ScreenReplFooterSnapshotTests(unittest.TestCase):
    """Footer 状态快照：一次锁内取完，不与工作线程写入交错。"""

    def test_footer_state_is_a_copy(self) -> None:
        app_module = importlib.import_module("cli.app")
        style = render.Style(enabled=False)
        driver = app_module._ScreenRepl(
            style, app_module.Session(10), app_module.command_module.CommandContext()
        )
        driver.state = "⠋ working"
        first = driver.footer_state()
        first["state"] = "被外部改掉"
        self.assertEqual(driver.footer_state()["state"], "⠋ working")
