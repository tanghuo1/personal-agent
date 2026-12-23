"""R11：桌面端斜杠命令作用于当前会话。"""

from __future__ import annotations

import concurrent.futures
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent import provider
from agent.memory import history as history_module
from agent.memory import sessions as snapshot_module
from daemon.server import create_app


class DesktopCommandSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r11-commands-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "MAIL_ACCOUNTS": ""},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.token = self.daemon.token

    def post_command(self, text: str, session_id: str | None = None):
        body: dict[str, str] = {"text": text}
        if session_id is not None:
            body["sessionId"] = session_id
        return self.client.post(
            "/api/command",
            json=body,
            headers={"x-pa-token": self.token},
        )

    def create_session(self, session_id: str, model: str = "default-model") -> None:
        self.daemon.store.upsert_session(
            session_id,
            model=model,
            permission_mode="ask",
            mode="normal",
        )

    def history_path(self, session_id: str) -> Path:
        return self.data_dir / "sessions" / session_id / "history.json"

    def test_model_command_updates_only_current_session(self) -> None:
        self.create_session("sess-a", "model-a")
        self.create_session("sess-b", "model-b")
        active_before = provider.get_active_model()
        with mock.patch("agent.provider.list_models", return_value=[]):
            response = self.post_command("/model switched-model", "sess-a")
        self.assertEqual(response.status_code, 200)
        output = response.json()["output"]
        self.assertIn("已切换当前会话模型为：switched-model", output)
        self.assertEqual(
            self.daemon.store.get_session("sess-a")["model"], "switched-model"
        )
        self.assertEqual(self.daemon.store.get_session("sess-b")["model"], "model-b")
        # 进程级 active_model 不应被桌面会话命令改动（不泄漏到其它会话）。
        self.assertEqual(provider.get_active_model(), active_before)

    def test_plan_and_apply_update_only_current_session_mode(self) -> None:
        self.create_session("sess-a")
        self.create_session("sess-b")
        response = self.post_command("/plan", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已进入计划模式", response.json()["output"])
        self.assertEqual(self.daemon.store.get_session("sess-a")["mode"], "plan")
        self.assertEqual(self.daemon.store.get_session("sess-b")["mode"], "normal")

        response = self.post_command("/apply", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已退出计划模式", response.json()["output"])
        self.assertEqual(self.daemon.store.get_session("sess-a")["mode"], "normal")
        self.assertEqual(self.daemon.store.get_session("sess-b")["mode"], "normal")

    def test_clear_command_clears_only_current_session_history(self) -> None:
        self.create_session("sess-a")
        self.create_session("sess-b")
        history_module.write_history(
            [{"role": "user", "content": "a-question"}],
            path=self.history_path("sess-a"),
        )
        history_module.write_history(
            [{"role": "user", "content": "b-question"}],
            path=self.history_path("sess-b"),
        )
        response = self.post_command("/clear", "sess-a")
        self.assertEqual(response.status_code, 200)
        output = response.json()["output"]
        self.assertNotIn("当前没有可清空的会话上下文", output)
        self.assertIn("已清空", output)
        self.assertEqual(history_module.read_history(self.history_path("sess-a")), [])
        self.assertEqual(
            [item["content"] for item in history_module.read_history(self.history_path("sess-b"))],
            ["b-question"],
        )

    def test_clear_keeps_history_file_and_global_usage(self) -> None:
        self.create_session("sess-a")
        history = self.history_path("sess-a")
        history_module.write_history(
            [{"role": "user", "content": "keep-file"}], path=history
        )
        from agent import llm

        self.addCleanup(llm.reset_usage)
        llm._record_usage(
            {"usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}
        )
        before_usage = llm.get_session_usage()
        before_last = llm.get_last_usage()
        self.assertGreater(before_usage["total"], 0)

        response = self.post_command("/clear", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已清空", response.json()["output"])
        self.assertTrue(history.exists())
        self.assertEqual(llm.get_session_usage(), before_usage)
        self.assertEqual(llm.get_last_usage(), before_last)

    def test_clear_archives_previous_history_content(self) -> None:
        self.create_session("sess-a")
        history = self.history_path("sess-a")
        entries = [
            {"role": "user", "content": "before-clear"},
            {"role": "assistant", "content": "reply"},
        ]
        history_module.write_history(entries, path=history)
        original = history.read_bytes()

        response = self.post_command("/clear", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已清空", response.json()["output"])
        self.assertEqual(history_module.read_history(history), [])

        session_dir = self.data_dir / "sessions" / "sess-a"
        archives = sorted(session_dir.glob("history.cleared-*.json"))
        self.assertEqual(len(archives), 1)
        self.assertRegex(
            archives[0].name, r"^history\.cleared-\d{8}-\d{6}\.json$"
        )
        self.assertEqual(archives[0].read_bytes(), original)
        self.assertEqual(history_module.read_history(archives[0]), entries)

    def test_clear_same_second_archives_get_sequence_numbers(self) -> None:
        self.create_session("sess-a")
        history = self.history_path("sess-a")

        history_module.write_history(
            [{"role": "user", "content": "first"}], path=history
        )
        first_bytes = history.read_bytes()
        with mock.patch(
            "daemon.command_session._cleared_stamp", return_value="20261220-120000"
        ):
            self.assertEqual(self.post_command("/clear", "sess-a").status_code, 200)

            history_module.write_history(
                [{"role": "user", "content": "second"}], path=history
            )
            second_bytes = history.read_bytes()
            self.assertEqual(self.post_command("/clear", "sess-a").status_code, 200)

        session_dir = self.data_dir / "sessions" / "sess-a"
        first_archive = session_dir / "history.cleared-20261220-120000.json"
        second_archive = session_dir / "history.cleared-20261220-120000-1.json"
        self.assertTrue(first_archive.is_file())
        self.assertTrue(second_archive.is_file())
        self.assertEqual(first_archive.read_bytes(), first_bytes)
        self.assertEqual(second_archive.read_bytes(), second_bytes)

    def test_clear_25_same_second_keeps_latest_20_without_reusing_base_name(self) -> None:
        self.create_session("sess-a")
        session_dir = self.data_dir / "sessions" / "sess-a"
        history = self.history_path("sess-a")
        with mock.patch(
            "daemon.command_session._cleared_stamp", return_value="20261220-120000"
        ):
            for index in range(25):
                history_module.write_history(
                    [{"role": "user", "content": f"clear-{index}"}],
                    path=history,
                )
                response = self.post_command("/clear", "sess-a")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("已清空", response.json()["output"])

        archives = sorted(
            session_dir.glob("history.cleared-*.json"),
            key=lambda item: int(item.stem.rsplit("-", 1)[1]),
        )
        self.assertEqual(len(archives), 20)
        expected_names = [
            f"history.cleared-20261220-120000-{index}.json"
            for index in range(5, 25)
        ]
        self.assertEqual([archive.name for archive in archives], expected_names)
        self.assertFalse((session_dir / "history.cleared-20261220-120000.json").exists())
        for offset, archive in enumerate(archives):
            self.assertEqual(
                [item["content"] for item in history_module.read_history(archive)],
                [f"clear-{offset + 5}"],
            )

    def test_clear_prune_keeps_non_matching_prefixed_files(self) -> None:
        self.create_session("sess-a")
        session_dir = self.data_dir / "sessions" / "sess-a"
        history = self.history_path("sess-a")
        notes = session_dir / "history.cleared-notes.json"
        history_module.write_history(
            [{"role": "user", "content": "notes"}], path=notes
        )
        notes_bytes = notes.read_bytes()
        with mock.patch(
            "daemon.command_session._cleared_stamp", return_value="20261220-120000"
        ):
            for index in range(25):
                history_module.write_history(
                    [{"role": "user", "content": f"clear-{index}"}],
                    path=history,
                )
                response = self.post_command("/clear", "sess-a")
                self.assertEqual(response.status_code, 200, response.text)

        self.assertTrue(notes.is_file())
        self.assertEqual(notes.read_bytes(), notes_bytes)
        archives = sorted(
            session_dir.glob("history.cleared-*.json"),
            key=lambda item: item.name,
        )
        self.assertEqual(len(archives), 21)
        self.assertEqual(
            len([item for item in archives if item.name != "history.cleared-notes.json"]),
            20,
        )

    def test_session_new_and_switch_return_target_session_id(self) -> None:
        self.create_session("sess-a")
        self.create_session("sess-b")
        created = self.post_command("/session new 工作", "sess-a")
        self.assertEqual(created.status_code, 200)
        data = created.json()
        new_id = data.get("sessionId")
        self.assertIsInstance(new_id, str)
        self.assertTrue(new_id)
        self.assertNotEqual(new_id, "sess-a")
        self.assertIn(new_id, data["output"])
        self.assertIsNotNone(self.daemon.store.get_session(new_id))

        switched = self.post_command(f"/session switch {new_id}", "sess-b")
        self.assertEqual(switched.status_code, 200)
        self.assertEqual(switched.json().get("sessionId"), new_id)
        self.assertIn(new_id, switched.json()["output"])

    def test_secret_set_returns_hint_without_blocking_or_getpass(self) -> None:
        self.create_session("sess-a")
        with mock.patch(
            "getpass.getpass",
            side_effect=AssertionError("desktop /secret set must not call getpass"),
        ):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.post_command, "/secret set mail/qq", "sess-a")
                response = future.result(timeout=10)
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "请在 设置 → 添加邮箱 中填写授权码，其他密钥请在 CLI 用 /secret set",
            response.json()["output"],
        )

    def test_chat_save_and_resume_use_current_session_data(self) -> None:
        self.create_session("sess-a", "model-a")
        self.create_session("sess-b", "model-b")
        history_module.write_history(
            [
                {"role": "user", "content": "save-me"},
                {"role": "assistant", "content": "saved"},
            ],
            path=self.history_path("sess-a"),
        )
        response = self.post_command("/chat save snap11", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已保存会话快照", response.json()["output"])
        snapshot = snapshot_module.load_session("snap11")
        self.assertEqual(
            [item["content"] for item in snapshot["history"]],
            ["save-me", "saved"],
        )
        self.assertEqual(snapshot["model"], "model-a")

        # 修改当前会话后恢复快照，只影响 sess-a。
        self.daemon.store.update_session_config(
            "sess-a", model="changed", model_set=True
        )
        history_module.write_history(
            [{"role": "user", "content": "changed"}],
            path=self.history_path("sess-a"),
        )
        with mock.patch("agent.provider.list_models", return_value=[]):
            response = self.post_command("/resume snap11", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("已恢复会话快照", response.json()["output"])
        self.assertEqual(
            [item["content"] for item in history_module.read_history(self.history_path("sess-a"))],
            ["save-me", "saved"],
        )
        self.assertEqual(self.daemon.store.get_session("sess-a")["model"], "model-a")
        self.assertEqual(self.daemon.store.get_session("sess-b")["model"], "model-b")

    def test_session_command_reports_current_desktop_session(self) -> None:
        self.create_session("sess-a")
        self.create_session("sess-b")
        response = self.post_command("/session", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("sess-a", response.json()["output"])

        listing = self.post_command("/session list", "sess-a")
        self.assertEqual(listing.status_code, 200)
        text = listing.json()["output"]
        self.assertIn("sess-a", text)
        self.assertIn("sess-b", text)

    def test_commands_list_hides_cli_only_exit(self) -> None:
        payload = self.client.get("/api/commands").json()
        names = {item["name"] for item in payload}
        self.assertNotIn("exit", names)
        self.assertIn("model", names)

        response = self.post_command("/exit", "sess-a")
        self.assertEqual(response.status_code, 200)
        self.assertIn("仅在 CLI 可用", response.json()["output"])

    def test_invalid_session_id_is_rejected(self) -> None:
        response = self.client.post(
            "/api/command",
            json={"text": "/clear", "sessionId": "../escape"},
            headers={"x-pa-token": self.token},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())


if __name__ == "__main__":
    unittest.main()
