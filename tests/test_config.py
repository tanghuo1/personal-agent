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
    "LOG_LEVEL",
    "DATA_DIR",
)

MAGPIE_ENV_VARS = ("MAGPIE_BASE_URL", "MAGPIE_API_KEY", "DEFAULT_MODEL")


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
        settings = self.config.get_settings()
        self.assertIsInstance(settings, self.config.Settings)
        self.assertEqual(settings.api_key, "")
        self.assertEqual(settings.base_url, self.config.DEFAULT_BASE_URL)
        self.assertEqual(settings.base_url, "https://api.openai.com/v1")
        self.assertEqual(settings.model, self.config.DEFAULT_MODEL)
        self.assertEqual(settings.model, "gpt-4o-mini")
        self.assertEqual(settings.temperature, self.config.DEFAULT_TEMPERATURE)
        self.assertEqual(settings.temperature, 0.7)
        self.assertEqual(settings.max_tokens, self.config.DEFAULT_MAX_TOKENS)
        self.assertEqual(settings.max_tokens, 1024)
        self.assertEqual(settings.history_limit, self.config.DEFAULT_HISTORY_LIMIT)
        self.assertEqual(settings.history_limit, 10)
        self.assertEqual(settings.tool_call_limit, self.config.DEFAULT_TOOL_CALL_LIMIT)
        self.assertEqual(settings.tool_call_limit, 3)
        self.assertEqual(
            settings.request_timeout, self.config.DEFAULT_REQUEST_TIMEOUT
        )
        self.assertEqual(settings.request_timeout, 30.0)
        self.assertEqual(settings.log_level, self.config.DEFAULT_LOG_LEVEL)
        self.assertEqual(settings.log_level, "INFO")
        self.assertIsInstance(settings.data_dir, Path)
        self.assertEqual(
            settings.data_dir, Path(__file__).resolve().parents[1] / "data"
        )
        # G1/P2-4：Magpie 地址与占位 Key 都有默认值，默认配置即视为已配置；
        # 未配置态的判定见 test_g1_provider.IsConfiguredTests（显式空快照）。
        self.assertTrue(settings.is_configured)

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
                "LOG_LEVEL": "DEBUG",
                "DATA_DIR": "custom-test-data",
            },
        ):
            settings = self.config.get_settings()
            self.assertEqual(settings.api_key, os.environ["OPENAI_API_KEY"])
            self.assertEqual(settings.base_url, "https://example.invalid/v1")
            self.assertEqual(settings.model, "test-model")
            self.assertEqual(settings.temperature, 0.25)
            self.assertEqual(settings.max_tokens, 222)
            self.assertEqual(settings.history_limit, 4)
            self.assertEqual(settings.tool_call_limit, 7)
            self.assertEqual(settings.request_timeout, 12.0)
            self.assertEqual(settings.log_level, "DEBUG")
            self.assertEqual(
                settings.data_dir,
                (Path(__file__).resolve().parents[1] / "custom-test-data").resolve(),
            )
            self.assertTrue(settings.is_configured)
            self.assertEqual(settings.preferences_file, settings.data_dir / "preferences.json")
            self.assertEqual(settings.todos_file, settings.data_dir / "todos.json")
            self.assertEqual(settings.history_file, settings.data_dir / "history.json")


class MagpieConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(self)
        self.environment = patch.dict(os.environ, {}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.dotenv = patch("dotenv.load_dotenv")
        self.dotenv.start()
        self.addCleanup(self.dotenv.stop)
        for name in MAGPIE_ENV_VARS:
            os.environ.pop(name, None)
        self.config = importlib.reload(self.config)
        settings = self.config.get_settings()
        if not all(
            hasattr(settings, name)
            for name in ("magpie_base_url", "magpie_api_key", "default_model")
        ):
            self.skipTest("CLI v2 Magpie 配置尚未合并")

    def test_magpie_config_defaults_and_environment_overrides(self) -> None:
        """覆盖规格 4.2：Magpie URL、占位 Key 与 DEFAULT_MODEL 缺省/覆盖。"""
        settings = self.config.get_settings()
        self.assertEqual(settings.magpie_base_url, "http://127.0.0.1:3425/v1")
        self.assertEqual(settings.magpie_api_key, "magpie-local-placeholder")
        self.assertEqual(settings.default_model, "")
        with patch.dict(
            os.environ,
            {
                "MAGPIE_BASE_URL": "http://localhost:3425/v1",
                "MAGPIE_API_KEY": "test-magpie-placeholder",
                "DEFAULT_MODEL": "configured-model",
            },
        ):
            settings = self.config.get_settings()
        self.assertEqual(settings.magpie_base_url, "http://localhost:3425/v1")
        self.assertEqual(settings.magpie_api_key, "test-magpie-placeholder")
        self.assertEqual(settings.default_model, "configured-model")


if __name__ == "__main__":
    unittest.main()
