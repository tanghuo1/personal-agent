"""配置默认值和环境变量覆盖验收。"""

from __future__ import annotations

import importlib
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch


CONFIG_ENV_VARS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "AGENT_MODEL",
    "AGENT_TEMPERATURE",
    "AGENT_MAX_TOKENS",
    "HISTORY_LIMIT",
    "TOOL_CALL_LIMIT",
    "REQUEST_TIMEOUT",
    "DATA_DIR",
)


def load_config(test_case: unittest.TestCase):
    """加载应用配置；骨架尚无配置模块时跳过依赖实现的测试。"""
    try:
        available = importlib.util.find_spec("agent.config") is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest("agent.config 尚未合并")
    return importlib.import_module("agent.config")


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        if not (Path(__file__).resolve().parents[1] / "agent" / "config.py").is_file():
            self.skipTest("agent.config 尚未合并")
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in CONFIG_ENV_VARS:
            os.environ.pop(name, None)
        self.load_dotenv = patch("dotenv.load_dotenv")
        self.load_dotenv.start()
        self.addCleanup(self.load_dotenv.stop)
        self.config = load_config(self)
        self.addCleanup(importlib.reload, self.config)
        importlib.reload(self.config)

    def test_defaults_match_spec(self) -> None:
        """覆盖规格 3.1.1、4.1：配置缺省值和项目数据目录。"""
        self.assertEqual(self.config.OPENAI_BASE_URL, "https://api.openai.com/v1")
        self.assertEqual(self.config.AGENT_MODEL, "gpt-4o-mini")
        self.assertEqual(self.config.AGENT_TEMPERATURE, 0.7)
        self.assertEqual(self.config.AGENT_MAX_TOKENS, 1024)
        self.assertEqual(self.config.HISTORY_LIMIT, 10)
        self.assertEqual(self.config.TOOL_CALL_LIMIT, 3)
        self.assertEqual(self.config.REQUEST_TIMEOUT, 30)
        self.assertIsInstance(self.config.DATA_DIR, Path)
        self.assertEqual(
            self.config.DATA_DIR, Path(__file__).resolve().parents[1] / "data"
        )

    def test_environment_variables_override_defaults(self) -> None:
        """覆盖规格 3.1.1、3.4.4 第 1 条：环境变量生效。"""
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "unit-test-key",
                "OPENAI_BASE_URL": "https://example.invalid/v1",
                "AGENT_MODEL": "test-model",
                "AGENT_TEMPERATURE": "0.25",
                "AGENT_MAX_TOKENS": "222",
                "HISTORY_LIMIT": "4",
                "TOOL_CALL_LIMIT": "7",
                "REQUEST_TIMEOUT": "12",
                "DATA_DIR": "custom-test-data",
            },
        ):
            importlib.reload(self.config)
            self.assertEqual(
                self.config.OPENAI_API_KEY, os.environ["OPENAI_API_KEY"]
            )
            self.assertEqual(self.config.OPENAI_BASE_URL, "https://example.invalid/v1")
            self.assertEqual(self.config.AGENT_MODEL, "test-model")
            self.assertEqual(self.config.AGENT_TEMPERATURE, 0.25)
            self.assertEqual(self.config.AGENT_MAX_TOKENS, 222)
            self.assertEqual(self.config.HISTORY_LIMIT, 4)
            self.assertEqual(self.config.TOOL_CALL_LIMIT, 7)
            self.assertEqual(self.config.REQUEST_TIMEOUT, 12)
            self.assertEqual(
                Path(self.config.DATA_DIR).resolve(), Path("custom-test-data").resolve()
            )


if __name__ == "__main__":
    unittest.main()
