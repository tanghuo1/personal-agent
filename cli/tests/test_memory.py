"""使用隔离 DATA_DIR 验收本地 JSON 记忆行为。"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MEMORY_MODULES = ("paths", "preferences", "todos", "history")


class IsolatedMemoryCase(unittest.TestCase):
    def setUp(self) -> None:
        try:
            available = importlib.util.find_spec("agent.memory") is not None
        except ModuleNotFoundError:
            available = False
        if not available:
            self.skipTest("agent.memory 尚未合并")

        self.temp_dir = tempfile.TemporaryDirectory(prefix="personal-agent-test-")
        self.addCleanup(self.temp_dir.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.temp_dir.name})
        self.env.start()
        self.config = importlib.import_module("agent.config")
        self.memory = importlib.import_module("agent.memory")
        self.addCleanup(self.reload_memory_modules)
        self.addCleanup(self.env.stop)
        self.reload_memory_modules()

    def reload_memory_modules(self) -> None:
        importlib.reload(self.config)
        if hasattr(self.memory, "__path__"):
            for name in MEMORY_MODULES:
                try:
                    module = importlib.import_module(f"agent.memory.{name}")
                except ModuleNotFoundError as error:
                    if error.name != f"agent.memory.{name}":
                        raise
                    continue
                importlib.reload(module)
        importlib.reload(self.memory)

    @property
    def data_dir(self) -> Path:
        return Path(self.temp_dir.name)


class MemoryTests(IsolatedMemoryCase):
    def require_memory_package(self) -> Path:
        """取得按阶段 2 规格拆分的记忆包目录。"""
        package_dir = Path(__file__).resolve().parents[1] / "agent" / "memory"
        self.assertTrue(package_dir.is_dir(), "阶段 2 应将 agent.memory 拆分为包")
        return package_dir

    def test_atomic_preferences_write(self) -> None:
        """覆盖规格 3.1.3：偏好通过原子替换写入有效 JSON。"""
        with patch("os.replace", wraps=os.replace) as replace:
            self.memory.save_preferences(
                {"name": "测试用户", "tone": "简洁", "extra": {}}
            )

        self.assertTrue(replace.called, "偏好文件应使用原子替换写入")
        target = self.data_dir / "preferences.json"
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8"))["name"], "测试用户"
        )

    def test_missing_memory_files_return_empty_structures(self) -> None:
        """覆盖规格 3.1.3：文件不存在时返回默认偏好及空列表。"""
        preferences = self.memory.load_preferences()
        self.assertEqual(preferences["name"], "老大")
        self.assertEqual(preferences["tone"], "简洁直接，像私人助理一样回应")
        self.assertEqual(preferences["extra"], {})
        self.assertEqual(self.memory.load_todos(), [])
        self.assertEqual(self.memory.load_history(limit=10), [])

    def test_companion_preferences_fields_persist(self) -> None:
        """覆盖 CLI v2 5.4、5.6：陪伴人设偏好字段保存后可完整读取。"""
        preferences = {
            "name": "熟人称呼",
            "persona": "companion",
            "tone": "自然轻松",
            "reply_length": "concise",
            "structure": "conclusion-first",
            "extra": {"avoid": "夸张赞美"},
            "parkUnconfirmedActions": True,
        }
        self.memory.save_preferences(preferences)
        self.assertEqual(self.memory.load_preferences(), preferences)

    def test_memory_package_re_exports_legacy_functions(self) -> None:
        """覆盖规格 3.2.3：拆包后保留原有导入接口。"""
        package_dir = self.require_memory_package()
        spec = importlib.util.find_spec("agent.memory")
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.submodule_search_locations, "agent.memory 应为包")
        for module_name in ("__init__", "paths", "preferences", "todos", "history"):
            with self.subTest(module=module_name):
                self.assertTrue((package_dir / f"{module_name}.py").is_file())

        from agent.memory import (
            add_todo,
            append_history,
            load_history,
            load_preferences,
            load_todos,
            save_preferences,
            save_todos,
        )

        for function in (
            add_todo,
            append_history,
            load_history,
            load_preferences,
            load_todos,
            save_preferences,
            save_todos,
        ):
            with self.subTest(function=function.__name__):
                self.assertTrue(callable(function))

    def test_three_json_files_survive_process_restart(self) -> None:
        """覆盖规格 3.2.3、3.2.5 第 4 条：分离记忆跨进程保留。"""
        package_dir = self.require_memory_package()
        for module_name in ("__init__", "paths", "preferences", "todos", "history"):
            with self.subTest(module=module_name):
                self.assertTrue((package_dir / f"{module_name}.py").is_file())
        package_spec = importlib.util.find_spec("agent.memory")
        self.assertIsNotNone(package_spec)
        self.assertIsNotNone(package_spec.submodule_search_locations, "agent.memory 应为包")
        from agent.memory import add_todo, append_history, save_preferences

        preferences = {
            "name": "持久化测试用户",
            "tone": "重启后仍保持此语气",
            "extra": {"test": "phase2"},
        }
        save_preferences(preferences)
        todo = add_todo("重启后仍保留的待办")
        append_history({"role": "user", "content": "重启后仍保留的对话"})

        expected_files = ("preferences.json", "todos.json", "history.json")
        for name in expected_files:
            with self.subTest(file=name):
                self.assertTrue((self.data_dir / name).is_file())

        env = os.environ.copy()
        env["DATA_DIR"] = str(self.data_dir)
        env["OPENAI_API_KEY"] = ""
        env["PYTHONIOENCODING"] = "utf-8"
        reader = "\n".join(
            (
                "import json",
                "from agent.memory import load_history, load_preferences, load_todos",
                "print(json.dumps({",
                "  'preferences': load_preferences(),",
                "  'todos': load_todos(),",
                "  'history': load_history(limit=10),",
                "}, ensure_ascii=False))",
            )
        )
        completed = subprocess.run(
            [sys.executable, "-c", reader],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"新进程读取记忆失败：\n{completed.stdout}\n{completed.stderr}",
        )
        loaded = json.loads(completed.stdout)
        for key, value in preferences.items():
            self.assertEqual(loaded["preferences"][key], value)
        self.assertEqual(loaded["preferences"]["persona"], "companion")
        self.assertEqual(loaded["preferences"]["reply_length"], "concise")
        self.assertEqual(loaded["preferences"]["structure"], "conclusion-first")
        self.assertEqual(loaded["todos"], [todo])
        self.assertEqual(loaded["history"][0]["content"], "重启后仍保留的对话")

    def test_corrupt_json_degrades_without_raising(self) -> None:
        """覆盖规格 3.1.3：损坏 JSON 降级且不抛异常。"""
        (self.data_dir / "preferences.json").write_text("{broken", encoding="utf-8")
        (self.data_dir / "todos.json").write_text("{broken", encoding="utf-8")
        (self.data_dir / "history.json").write_text("{broken", encoding="utf-8")

        self.assertEqual(self.memory.load_preferences()["name"], "老大")
        self.assertEqual(self.memory.load_todos(), [])
        self.assertEqual(self.memory.load_history(limit=10), [])


if __name__ == "__main__":
    unittest.main()
