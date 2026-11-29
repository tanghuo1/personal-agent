"""使用隔离 DATA_DIR 验收本地 JSON 记忆行为。"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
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

        self.config = importlib.import_module("agent.config")
        self.memory = importlib.import_module("agent.memory")
        self.temp_dir = tempfile.TemporaryDirectory(prefix="personal-agent-test-")
        self.addCleanup(self.temp_dir.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.temp_dir.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.reload_memory_modules)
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
