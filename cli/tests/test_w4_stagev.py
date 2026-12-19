"""W4 阶段 V 验收：后台任务 / 桌面通知 / 多会话（MASTER-PLAN P2 #14/#16/#18）。

覆盖范围与验收口径：

- **后台任务**（``agent/tasks.py`` + ``run_in_background`` 工具 + ``/tasks``）：
  真实命令跑完为 ``ok``；超时标 ``error``；并发不超过 ``BG_MAX_TASKS``；
  输出只留尾部 2000 字；权限口径（readonly 拒绝 / ask 真实审批 / auto 放行）；
- **桌面通知**（``cli/notify.py``）：``NOTIFY_DESKTOP`` 开关、Windows toast 脚本、
  macOS / Linux 分支、全部失败回退终端 bell；
- **多会话**（``cli/sessions.py`` + ``/session``）：new/list/switch、Transcript 与
  会话模型隔离、历史文件分离、``current_session.json`` 恢复、默认会话行为不变；
- **配置**（``agent/config.py``）：``BG_MAX_TASKS`` / ``BG_TIMEOUT`` /
  ``NOTIFY_DESKTOP`` / ``HISTORY_FILE`` 的解析与收敛。

只在临时 ``DATA_DIR`` 里读写，不碰仓库 ``data/``；命令一律用 ``sys.executable``
跑无副作用的小脚本。
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent import config
from agent import tasks as tasks_module
from cli import commands, notify, sessions


def _py(code: str) -> str:
    """构造一条用当前解释器执行 ``code`` 的命令（带引号，交给受控 shell 解析）。"""
    return f'"{sys.executable}" -c "{code}"'


def _wait_task(manager, task_id: str, timeout: float = 30) -> tasks_module.BackgroundTask:
    """等待任务结束并断言拿到了记录（类型收窄，供后续断言属性）。"""
    task = manager.wait(task_id, timeout)
    assert task is not None, f"没有找到后台任务 {task_id}"
    return task


class _TempDataMixin(unittest.TestCase):
    """每个用例独立的临时 ``DATA_DIR`` 与环境快照（兼作 TestCase 基类）。"""

    env: dict[str, str] = {}

    def setUp(self) -> None:  # noqa: D401 - unittest 约定
        self.root = Path(tempfile.mkdtemp(prefix="w4-stage-v-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        values = {"DATA_DIR": str(self.root / "data"), "NO_COLOR": "1"}
        values.update(self.env)
        patcher = patch.dict(os.environ, values, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(config.HISTORY_FILE_ENV, None)
        sessions.reset_manager()
        tasks_module.reset_manager()
        self.addCleanup(tasks_module.reset_manager)
        self.addCleanup(sessions.reset_manager)


# ---------------------------------------------------------------------------
# 1. 配置解析
# ---------------------------------------------------------------------------
class ConfigCase(_TempDataMixin):
    """BG_MAX_TASKS / BG_TIMEOUT / NOTIFY_DESKTOP / HISTORY_FILE。"""

    def test_bg_max_tasks_default_and_clamp(self) -> None:
        self.assertEqual(config.get_bg_max_tasks(), 3)
        with patch.dict(os.environ, {"BG_MAX_TASKS": "0"}):
            self.assertEqual(config.get_bg_max_tasks(), 1)
        with patch.dict(os.environ, {"BG_MAX_TASKS": "99"}):
            self.assertEqual(config.get_bg_max_tasks(), 10)
        with patch.dict(os.environ, {"BG_MAX_TASKS": "2"}):
            self.assertEqual(config.get_bg_max_tasks(), 2)
        with patch.dict(os.environ, {"BG_MAX_TASKS": "abc"}):
            self.assertEqual(config.get_bg_max_tasks(), 3)

    def test_bg_timeout_default_and_clamp(self) -> None:
        self.assertEqual(config.get_bg_timeout(), 600.0)
        with patch.dict(os.environ, {"BG_TIMEOUT": "0"}):
            self.assertEqual(config.get_bg_timeout(), 1.0)
        with patch.dict(os.environ, {"BG_TIMEOUT": "9999"}):
            self.assertEqual(config.get_bg_timeout(), 600.0)
        with patch.dict(os.environ, {"BG_TIMEOUT": "12.5"}):
            self.assertEqual(config.get_bg_timeout(), 12.5)

    def test_notify_desktop_switch(self) -> None:
        self.assertTrue(config.get_notify_desktop())
        for value in ("0", "false", "OFF", "no", "disabled"):
            with patch.dict(os.environ, {"NOTIFY_DESKTOP": value}):
                self.assertFalse(config.get_notify_desktop(), value)
        with patch.dict(os.environ, {"NOTIFY_DESKTOP": "1"}):
            self.assertTrue(config.get_notify_desktop())

    def test_settings_carry_new_fields(self) -> None:
        with patch.dict(
            os.environ,
            {"BG_MAX_TASKS": "2", "BG_TIMEOUT": "30", "NOTIFY_DESKTOP": "0"},
        ):
            settings = config.get_settings()
        self.assertEqual(settings.bg_max_tasks, 2)
        self.assertEqual(settings.bg_timeout, 30.0)
        self.assertFalse(settings.notify_desktop)
        # 未设置 HISTORY_FILE 时历史仍是 DATA_DIR/history.json（旧行为）。
        self.assertEqual(settings.history_file, settings.data_dir / "history.json")

    def test_history_file_override(self) -> None:
        target = self.root / "data" / "sessions" / "s1" / "history.json"
        with patch.dict(os.environ, {config.HISTORY_FILE_ENV: str(target)}):
            settings = config.get_settings()
        self.assertEqual(settings.history_file, target)


# ---------------------------------------------------------------------------
# 2. 后台任务管理器
# ---------------------------------------------------------------------------
class BackgroundTaskCase(_TempDataMixin):
    """线程池、超时、并发上限、输出尾部与完成监听。"""

    env = {"PERMISSION_MODE": "auto", "BG_MAX_TASKS": "3"}

    def _manager(self):
        return tasks_module.get_manager()

    def test_real_command_finishes_ok(self) -> None:
        manager = self._manager()
        task = manager.submit(_py("import time;time.sleep(0.2);print('done-42')"))
        self.assertIn(task.status, (tasks_module.STATUS_QUEUED, tasks_module.STATUS_RUNNING))
        finished = _wait_task(manager, task.id)
        self.assertEqual(finished.status, tasks_module.STATUS_OK)
        self.assertEqual(finished.exit_code, 0)
        self.assertIn("done-42", finished.output)
        self.assertGreaterEqual(finished.duration_s or 0, 0.2)
        self.assertIsNotNone(finished.ended_at)
        self.assertTrue(finished.finished)
        self.assertTrue(finished.ok)
        self.assertEqual(finished.status_label, "完成")

    def test_timeout_marks_error(self) -> None:
        with patch.dict(os.environ, {"BG_TIMEOUT": "1"}):
            tasks_module.reset_manager()
            manager = self._manager()
            self.assertEqual(manager.timeout_s, 1.0)
            task = manager.submit(_py("import time;time.sleep(5);print('late')"))
            finished = _wait_task(manager, task.id)
        self.assertEqual(finished.status, tasks_module.STATUS_ERROR)
        self.assertTrue(finished.timed_out)
        self.assertIn("超时", finished.error)
        self.assertEqual(finished.exit_code, 124)

    def test_concurrency_capped_by_max_tasks(self) -> None:
        with patch.dict(os.environ, {"BG_MAX_TASKS": "2"}):
            tasks_module.reset_manager()
            manager = self._manager()
            self.assertEqual(manager.max_tasks, 2)
            submitted = [
                manager.submit(_py("import time;time.sleep(0.6)")) for _ in range(4)
            ]
            peak = 0
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                peak = max(peak, manager.active_count)
                if manager.wait_all(0.05):
                    break
            self.assertLessEqual(peak, 2, "并发数不得超过 BG_MAX_TASKS")
            self.assertEqual(peak, 2, "四个任务应当有并发段")
            self.assertTrue(manager.wait_all(5))
            self.assertTrue(all(task.ok for task in manager.tasks()))
            self.assertEqual(len(submitted), 4)

    def test_output_keeps_only_tail(self) -> None:
        manager = self._manager()
        task = manager.submit(_py("print('A'*3000 + 'TAIL_MARK')"))
        finished = _wait_task(manager, task.id)
        self.assertIn("TAIL_MARK", finished.output)
        self.assertLessEqual(len(finished.output), tasks_module.OUTPUT_TAIL_CHARS + 80)
        self.assertIn("已截断", finished.output)

    def test_listener_receives_completion(self) -> None:
        manager = self._manager()
        seen = []
        manager.add_listener(seen.append)
        task = manager.submit(_py("print('x')"))
        _wait_task(manager, task.id)
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            time.sleep(0.02)
        manager.remove_listener(seen.append)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].id, task.id)
        self.assertEqual(
            tasks_module.completion_message(seen[0]), f"后台任务 {task.id} 已完成（ok）"
        )

    def test_empty_command_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._manager().submit("   ")

    def test_unknown_task_lookup(self) -> None:
        manager = self._manager()
        self.assertIsNone(manager.get("bg_missing"))
        self.assertIsNone(manager.wait("bg_missing", 0.1))


# ---------------------------------------------------------------------------
# 3. run_in_background 工具与 /tasks
# ---------------------------------------------------------------------------
class RunInBackgroundToolCase(_TempDataMixin):
    """权限口径 + 注册表闸门 + ``/tasks`` 输出。"""

    def test_readonly_rejected(self) -> None:
        with patch.dict(os.environ, {"PERMISSION_MODE": "readonly"}):
            result = tasks_module.run_in_background({"command": _py("print(1)")})
        self.assertFalse(result["ok"])
        self.assertIn("只读", result["message"])

    def test_ask_requires_confirm(self) -> None:
        from tools import registry

        with patch.dict(os.environ, {"PERMISSION_MODE": "ask"}):
            denied = tasks_module.run_in_background({"command": _py("print(1)")})
            self.assertFalse(denied["ok"])
            self.assertIn("审批", denied["message"])
            # 模型自带 confirm 不授权。
            model_confirm = tasks_module.run_in_background(
                {"command": _py("print(1)"), "confirm": True}
            )
            self.assertFalse(model_confirm["ok"])
            with registry.approved_tool_call("run_in_background"):
                allowed = tasks_module.run_in_background(
                    {"command": _py("print(9)")}
                )
            self.assertTrue(allowed["ok"], allowed)
            task_id = allowed["data"]["task_id"]
            finished = _wait_task(tasks_module.get_manager(), task_id)
        self.assertEqual(finished.status, tasks_module.STATUS_OK)
        self.assertIn("9", finished.output)

    def test_auto_allows_without_confirm(self) -> None:
        with patch.dict(os.environ, {"PERMISSION_MODE": "auto"}):
            result = tasks_module.run_in_background({"command": _py("print(7)")})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["data"]["max_tasks"], 3)
            self.assertTrue(result["data"]["task_id"].startswith("bg_"))
            finished = _wait_task(
                tasks_module.get_manager(), result["data"]["task_id"]
            )
        self.assertEqual(
            finished.status,
            tasks_module.STATUS_OK,
            f"task={finished.id} status={finished.status} exit_code={finished.exit_code} "
            f"timed_out={finished.timed_out} duration_s={finished.duration_s} "
            f"error(message)={finished.error!r} output={finished.output!r} "
            f"command={finished.command!r} env_mode={os.environ.get('PERMISSION_MODE')!r}",
        )

    def test_invalid_command(self) -> None:
        result = tasks_module.run_in_background({"command": "  "})
        self.assertFalse(result["ok"])
        self.assertIn("command", result["message"])

    def test_registry_permission_gate(self) -> None:
        params = {"command": "echo hi"}
        blocked = tools_check("run_in_background", params, permission_mode="readonly")
        assert blocked is not None
        self.assertEqual(blocked["data"]["permission_blocked"], "readonly")
        plan = tools_check(
            "run_in_background", params, permission_mode="auto", plan_mode=True
        )
        assert plan is not None
        self.assertEqual(plan["data"]["permission_blocked"], "plan")
        ask = tools_check("run_in_background", params, permission_mode="ask")
        assert ask is not None
        self.assertTrue(ask["data"]["needs_confirmation"])
        self.assertIsNone(
            tools_check(
                "run_in_background",
                {"command": "echo hi"},
                permission_mode="ask",
                approved=True,
            )
        )
        # 模型自带 confirm 不放行。
        self.assertIsNotNone(
            tools_check(
                "run_in_background",
                {"command": "echo hi", "confirm": True},
                permission_mode="ask",
            )
        )

    def test_schema_visibility(self) -> None:
        from tools.registry import get_tool_schemas

        names = [item["function"]["name"] for item in get_tool_schemas()]
        self.assertIn("run_in_background", names)
        plan_names = [item["function"]["name"] for item in get_tool_schemas("plan")]
        self.assertNotIn("run_in_background", plan_names)

    def test_tasks_command_lists_and_shows(self) -> None:
        with patch.dict(os.environ, {"PERMISSION_MODE": "auto"}):
            result = tasks_module.run_in_background(
                {"command": _py("print('TASKS_TAIL_MARK')")}
            )
        task_id = result["data"]["task_id"]
        _wait_task(tasks_module.get_manager(), task_id)
        ctx = commands.CommandContext()

        listing = commands.dispatch_command("/tasks", ctx)
        self.assertIn(task_id, listing)
        self.assertIn("完成", listing)
        self.assertIn("并发上限 3", listing)

        detail = commands.dispatch_command(f"/tasks show {task_id}", ctx)
        self.assertIn("TASKS_TAIL_MARK", detail)
        self.assertIn("退出码：0", detail)

        missing = commands.dispatch_command("/tasks show bg_missing", ctx)
        self.assertIn("没有找到后台任务 bg_missing", missing)

        usage = commands.dispatch_command("/tasks show", ctx)
        self.assertIn("/tasks show <id>", usage)

    def test_tasks_command_empty(self) -> None:
        output = commands.dispatch_command("/tasks", commands.CommandContext())
        self.assertIn("当前没有后台任务", output)

    def test_help_lists_new_commands(self) -> None:
        names = {name for name, _desc in commands.COMMAND_HELP}
        self.assertIn("tasks", names)
        self.assertIn("session", names)


def tools_check(name: str, params: dict, **kwargs) -> dict | None:
    """注册表权限闸门的小包装（避免每个用例重复导入）。"""
    from tools.registry import check_tool_permission

    return check_tool_permission(name, params, **kwargs)


# ---------------------------------------------------------------------------
# 4. 桌面通知
# ---------------------------------------------------------------------------
class NotifyCase(_TempDataMixin):
    """开关、平台分支、失败回退 bell。"""

    def test_disabled_short_circuits(self) -> None:
        with patch.dict(os.environ, {"NOTIFY_DESKTOP": "0"}):
            self.assertFalse(notify.desktop_notifications_enabled())
            with patch.object(
                notify, "notify_windows", side_effect=AssertionError("不应调用")
            ):
                self.assertFalse(notify.notify("标题", "正文"))

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 断言默认走 notify_windows 分支")
    def test_success_path_uses_platform(self) -> None:
        with patch.dict(os.environ, {"NOTIFY_DESKTOP": "1"}):
            with patch.object(notify, "notify_windows", return_value=True) as win:
                self.assertTrue(notify.notify("标题", "正文"))
        win.assert_called_once()
        self.assertEqual(win.call_args[0][0], "标题")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 断言 notify_windows 失败后回退 bell")
    def test_bell_fallback(self) -> None:
        buffer = io.StringIO()
        with patch.dict(os.environ, {"NOTIFY_DESKTOP": "1"}):
            with patch.object(notify, "notify_windows", return_value=False):
                with redirect_stdout(buffer):
                    ok = notify.notify("标题", "正文")
        self.assertTrue(ok)
        self.assertIn("\a", buffer.getvalue())

    def test_windows_script_shape(self) -> None:
        script = notify.windows_toast_script()
        self.assertIn("Windows.UI.Notifications", script)
        self.assertIn("CreateToastNotifier", script)
        self.assertIn(notify.WINDOWS_TOAST_APP_ID, script)
        self.assertIn("PA_NOTIFY_TITLE", script)
        # 单引号会被转义，避免自定义 AUMID 破坏 PowerShell 字符串。
        escaped = notify.windows_toast_script("a'b")
        self.assertIn("a''b", escaped)

    def test_windows_failure_modes(self) -> None:
        with patch.object(notify, "_spawn", return_value=None):
            self.assertFalse(notify.notify_windows("t", "b"))
        with patch.object(
            notify, "_spawn", return_value=SimpleNamespace(returncode=1, stderr="boom")
        ):
            self.assertFalse(notify.notify_windows("t", "b"))
        with patch.object(
            notify, "_spawn", return_value=SimpleNamespace(returncode=0, stderr="")
        ):
            self.assertTrue(notify.notify_windows("t", "b"))

    def test_macos_command(self) -> None:
        calls = []

        def fake_spawn(cmd, **_kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0)

        with patch.object(notify.shutil, "which", return_value="/usr/bin/osascript"):
            with patch.object(notify, "_spawn", side_effect=fake_spawn):
                self.assertTrue(notify.notify_macos('标"题', "正文"))
        self.assertEqual(calls[0][0], "osascript")
        joined = " ".join(calls[0])
        self.assertIn("display notification", joined)
        self.assertIn('\\"', joined)

    def test_linux_command(self) -> None:
        calls = []

        def fake_spawn(cmd, **_kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0)

        with patch.object(notify.shutil, "which", return_value="/usr/bin/notify-send"):
            with patch.object(notify, "_spawn", side_effect=fake_spawn):
                self.assertTrue(notify.notify_linux("标题", "正文"))
        self.assertEqual(calls[0], ["notify-send", "标题", "正文"])

    def test_linux_missing_binary(self) -> None:
        with patch.object(notify.shutil, "which", return_value=None):
            self.assertFalse(notify.notify_linux("标题", "正文"))
            self.assertFalse(notify.notify_macos("标题", "正文"))


# ---------------------------------------------------------------------------
# 5. 多会话
# ---------------------------------------------------------------------------
class SessionManagerCase(_TempDataMixin):
    """索引、切换、历史与会话模型隔离、指针持久化。"""

    def setUp(self) -> None:
        super().setUp()
        from agent import provider

        provider._active_model = None
        self.addCleanup(setattr, provider, "_active_model", None)
        self.manager = sessions.get_manager()
        self.data_dir = Path(os.environ["DATA_DIR"])

    def test_default_session_paths(self) -> None:
        chat = self.manager.restore()
        self.assertTrue(chat.is_default)
        self.assertEqual(chat.id, "default")
        self.assertEqual(chat.history_file, self.data_dir / "history.json")
        self.assertEqual(chat.data_dir, self.data_dir)
        self.assertIsNone(os.environ.get(config.HISTORY_FILE_ENV))
        self.assertEqual(len(self.manager.sessions()), 1)

    def test_create_new_and_switch(self) -> None:
        chat = self.manager.create("work")
        self.assertEqual(chat.id, "work")
        self.assertEqual(chat.name, "work")
        self.assertFalse(chat.is_default)
        self.assertEqual(
            chat.history_file, self.data_dir / "sessions" / "work" / "history.json"
        )
        # 新建不自动切换：必须显式 activate/switch。
        self.assertEqual(self.manager.current().id, "default")
        active = self.manager.switch("work")
        self.assertEqual(active.id, "work")
        self.assertEqual(self.manager.current().id, "work")
        self.assertEqual(
            os.environ.get(config.HISTORY_FILE_ENV), str(active.history_file)
        )
        self.assertEqual(config.get_settings().history_file, active.history_file)

    def test_ids_are_unique_and_safe(self) -> None:
        first = self.manager.create("工作")
        second = self.manager.create("工作")
        self.assertNotEqual(first.id, second.id)
        for chat in (first, second):
            self.assertRegex(chat.id, r"^[a-z0-9][a-z0-9_-]*$")
            self.assertEqual(chat.label, "工作")

    def test_switch_by_name_and_unknown(self) -> None:
        self.manager.create("研究")
        chat = self.manager.switch("研究")
        self.assertEqual(chat.label, "研究")
        with self.assertRaises(ValueError) as ctx:
            self.manager.switch("不存在的会话")
        self.assertIn("未找到会话", str(ctx.exception))

    def test_history_isolated_per_session(self) -> None:
        from agent import memory

        work = self.manager.switch("work" if self.manager.get("work") else self.manager.create("work").id)
        memory.append_history({"role": "user", "content": "工作会话内容"})
        self.assertTrue(work.history_file.exists())
        self.assertFalse((self.data_dir / "history.json").exists())
        self.assertIn(
            "工作会话内容",
            work.history_file.read_text(encoding="utf-8"),
        )
        self.assertEqual(self.manager.history_count(work), 1)

        default = self.manager.switch("default")
        self.assertIsNone(os.environ.get(config.HISTORY_FILE_ENV))
        memory.append_history({"role": "user", "content": "默认会话内容"})
        default_file = default.history_file
        self.assertIn("默认会话内容", default_file.read_text(encoding="utf-8"))
        # 默认会话历史里不包含工作会话内容（文件分开）。
        self.assertNotIn("工作会话内容", default_file.read_text(encoding="utf-8"))
        self.assertEqual(self.manager.history_count(work), 1)

    def test_current_session_pointer_persists(self) -> None:
        chat = self.manager.create("持久化")
        self.manager.activate(chat)
        pointer = self.data_dir / config.CURRENT_SESSION_FILENAME
        self.assertTrue(pointer.exists())
        self.assertIn(chat.id, pointer.read_text(encoding="utf-8"))

        # 模拟下次启动：丢弃单例后按指针文件恢复。
        sessions.reset_manager()
        fresh = sessions.get_manager()
        self.assertEqual(fresh.current().id, chat.id)
        restored = fresh.restore()
        self.assertEqual(restored.id, chat.id)
        self.assertEqual(
            os.environ.get(config.HISTORY_FILE_ENV), str(restored.history_file)
        )

    def test_active_model_isolated(self) -> None:
        from agent import provider

        a = self.manager.activate(self.manager.create("a"))
        provider.set_active_model("model-a")
        self.manager.switch("default")
        self.assertIsNone(provider.get_active_model())
        back = self.manager.switch(a.id)
        self.assertEqual(provider.get_active_model(), "model-a")
        self.assertEqual(back.active_model, "model-a")
        # 记录已落盘：新管理器也能看到会话模型。
        sessions.reset_manager()
        stored = sessions.get_manager().get(a.id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.active_model, "model-a")

    def test_default_session_model_round_trip(self) -> None:
        """默认会话的模型不落盘，但本次进程内切走再切回来要保留。"""
        from agent import provider

        provider.set_active_model("model-default")
        work = self.manager.activate(self.manager.create("w"))
        self.assertIsNone(provider.get_active_model())
        self.manager.switch("default")
        self.assertEqual(provider.get_active_model(), "model-default")
        self.manager.switch(work.id)
        self.assertIsNone(provider.get_active_model())

    def test_save_active_model_updates_index(self) -> None:
        chat = self.manager.activate(self.manager.create("m"))
        self.manager.save_active_model("model-b")
        stored = self.manager.get(chat.id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.active_model, "model-b")

    def test_transcripts_are_isolated(self) -> None:
        chat_a = self.manager.create("ta")
        chat_b = self.manager.create("tb")
        transcript_a = self.manager.transcript_for(chat_a)
        transcript_b = self.manager.transcript_for(chat_b)
        self.assertIsNot(transcript_a, transcript_b)
        from cli.messages import Message

        transcript_a.append(Message(role="system", text="a"))
        self.assertEqual(len(transcript_a), len(transcript_b) + 1)
        # 同一会话取回同一个对象（切走再切回来消息还在）。
        self.assertIs(self.manager.transcript_for(chat_a), transcript_a)

    def test_register_transcript(self) -> None:
        chat = self.manager.current()
        marker = object()
        self.manager.register_transcript(chat, marker)
        self.assertIs(self.manager.transcript_for(chat), marker)
        self.manager.forget_transcript(chat)
        self.assertIsNot(self.manager.transcript_for(chat), marker)


class SessionCommandCase(_TempDataMixin):
    """``/session`` 命令与 CLI 会话对象 / Footer 联动。"""

    def setUp(self) -> None:
        super().setUp()
        from agent import provider
        from cli.app import Session

        provider._active_model = None
        self.addCleanup(setattr, provider, "_active_model", None)
        self.manager = sessions.get_manager()
        self.manager.restore()
        self.session = Session(10)
        self.session.apply_chat_session(self.manager.current())
        self.switched: list = []
        self.ctx = commands.CommandContext(
            session=self.session,
            session_manager=self.manager,
            on_session_switch=self.switched.append,
        )

    def test_session_new_switches_and_notifies_hook(self) -> None:
        output = commands.dispatch_command("/session new 工作", self.ctx)
        self.assertIn("已新建并切换到会话", output)
        self.assertNotEqual(self.session.session_id, "default")
        self.assertEqual(self.session.session_name, "工作")
        self.assertEqual(len(self.switched), 1)
        self.assertEqual(self.switched[0].id, self.session.session_id)
        self.assertEqual(self.manager.current().id, self.session.session_id)

    def test_session_list_marks_current(self) -> None:
        commands.dispatch_command("/session new 研究", self.ctx)
        listing = commands.dispatch_command("/session list", self.ctx)
        self.assertIn("default", listing)
        self.assertIn("研究", listing)
        marked = [row for row in listing.splitlines() if row.startswith("* ")]
        self.assertEqual(len(marked), 1)
        self.assertIn("研究", marked[0])

    def test_session_switch_back(self) -> None:
        commands.dispatch_command("/session new 工作", self.ctx)
        created = self.session.session_id
        output = commands.dispatch_command("/session switch default", self.ctx)
        self.assertIn("已切换到会话 default", output)
        self.assertEqual(self.session.session_id, "default")
        output = commands.dispatch_command(f"/session switch {created}", self.ctx)
        self.assertIn(f"已切换到会话 {created}", output)
        self.assertEqual(self.session.session_id, created)

    def test_session_switch_unknown(self) -> None:
        output = commands.dispatch_command("/session switch nope", self.ctx)
        self.assertIn("未找到会话", output)
        self.assertEqual(self.session.session_id, "default")

    def test_session_usage_and_current(self) -> None:
        self.assertIn("/session new", commands.dispatch_command("/session", self.ctx))
        self.assertIn(
            "/session new", commands.dispatch_command("/session bogus", self.ctx)
        )
        self.assertIn(
            "/session switch <id", commands.dispatch_command("/session switch", self.ctx)
        )

    def test_footer_shows_session_name_only_after_switch(self) -> None:
        from cli import app as app_module

        self.assertEqual(app_module._session_breadcrumb(), "私人助理")
        commands.dispatch_command("/session new 工作", self.ctx)
        crumb = app_module._session_breadcrumb()
        self.assertIn("工作", crumb)
        self.assertIn("私人助理", crumb)
        commands.dispatch_command("/session switch default", self.ctx)
        self.assertEqual(app_module._session_breadcrumb(), "私人助理")

    def test_clear_keeps_session(self) -> None:
        commands.dispatch_command("/session new 工作", self.ctx)
        session_id = self.session.session_id
        commands.dispatch_command("/clear", self.ctx)
        self.assertEqual(self.session.session_id, session_id)

    def test_todos_shared_across_sessions(self) -> None:
        from agent import memory

        commands.dispatch_command("/session new 共享测试", self.ctx)
        memory.add_todo("共享待办")
        commands.dispatch_command("/session switch default", self.ctx)
        texts = [item.get("text") for item in memory.load_todos()]
        self.assertIn("共享待办", texts)


if __name__ == "__main__":  # pragma: no cover - 手工单跑
    unittest.main()
