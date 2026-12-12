"""配置默认值和环境变量覆盖验收。"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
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

# 持久化配置文件契约（规格 5.3）：<data_dir>/config.json，
# 打包态数据目录为 %APPDATA%\personal-agent。测试里写字面量，
# 避免把自己的断言绑在实现常量改名上。
CONFIG_FILENAME = "config.json"
APP_DATA_SUBDIR = "personal-agent"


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
        self.assertEqual(settings.model, "group/never-stuck")
        self.assertEqual(settings.temperature, self.config.DEFAULT_TEMPERATURE)
        self.assertEqual(settings.temperature, 0.7)
        self.assertEqual(settings.max_tokens, self.config.DEFAULT_MAX_TOKENS)
        self.assertEqual(settings.max_tokens, 8192)
        self.assertEqual(settings.history_limit, self.config.DEFAULT_HISTORY_LIMIT)
        self.assertEqual(settings.history_limit, 10)
        self.assertEqual(settings.tool_call_limit, self.config.DEFAULT_TOOL_CALL_LIMIT)
        # B06：试用预算 12；改默认值时同步更新本文档与 README/AGENT_SPEC。
        self.assertEqual(settings.tool_call_limit, 12)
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
    """Magpie 网关配置与 ``data/config.json`` 持久化模型（规格 4.2 / 5.3）。

    隔离要求：每个用例都把 ``DATA_DIR`` 指到独立临时目录。仓库内 ``data/config.json``
    由 Magpie 插件真实写入（例如 ``default_model=pdd/...``），不隔离就会读到开发机
    上的模型，断言随环境漂移；同理也不能依赖真实 ``%APPDATA%``。
    """

    def setUp(self) -> None:
        self.config = load_config(self)
        self.environment = patch.dict(os.environ, {}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.dotenv = patch("dotenv.load_dotenv")
        self.dotenv.start()
        self.addCleanup(self.dotenv.stop)
        for name in (*MAGPIE_ENV_VARS, "MAGPIE_CALLER_ID", "DATA_DIR", "APPDATA"):
            os.environ.pop(name, None)
        self.config = importlib.reload(self.config)

        # 临时数据目录：默认没有 config.json，默认模型必须为空。
        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-magpie-config-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        os.environ["DATA_DIR"] = str(self.data_dir)

        settings = self.config.get_settings()
        if not all(
            hasattr(settings, name)
            for name in ("magpie_base_url", "magpie_api_key", "default_model")
        ):
            self.skipTest("CLI v2 Magpie 配置尚未合并")

    def write_config_json(self, payload: object, data_dir: Path | None = None) -> Path:
        """在指定数据目录（默认临时 DATA_DIR）写 config.json。"""
        directory = Path(data_dir) if data_dir is not None else self.data_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / CONFIG_FILENAME
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def appdata_dir(self) -> tuple[Path, Path]:
        """返回 (临时 APPDATA 根, %APPDATA%\\personal-agent 目录)，均落在临时目录内。"""
        appdata = self.data_dir / "appdata"
        app_dir = appdata / APP_DATA_SUBDIR
        app_dir.mkdir(parents=True, exist_ok=True)
        return appdata, app_dir

    def test_magpie_config_defaults_and_environment_overrides(self) -> None:
        """覆盖规格 4.2：Magpie URL、占位 Key 与 DEFAULT_MODEL 缺省/覆盖。"""
        # 隔离前提：临时数据目录里没有 config.json，缺省模型必须为空。
        self.assertEqual(
            list(self.data_dir.glob("config*.json")), [], "临时数据目录不应有 config.json"
        )
        settings = self.config.get_settings()
        self.assertEqual(settings.data_dir, self.data_dir, "DATA_DIR 未指向临时目录")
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

    def test_persisted_default_model_read_from_config_json(self) -> None:
        """规格 5.3：``data/config.json`` 的 default_model 作为缺省模型来源。"""
        path = self.write_config_json({"default_model": "persisted-model"})
        self.assertTrue(path.is_file())

        settings = self.config.get_settings()

        self.assertEqual(settings.data_dir, self.data_dir)
        self.assertEqual(settings.default_model, "persisted-model")

    def test_environment_default_model_overrides_config_json(self) -> None:
        """规格 5.3：DEFAULT_MODEL（.env / 环境变量）优先于 config.json。"""
        self.write_config_json({"default_model": "persisted-model"})

        with patch.dict(os.environ, {"DEFAULT_MODEL": "env-model"}):
            settings = self.config.get_settings()

        self.assertEqual(
            settings.default_model, "env-model", "环境变量 DEFAULT_MODEL 未覆盖 config.json"
        )

    def test_appdata_fallback_reads_config_json(self) -> None:
        """规格 5.3：打包态未设 DATA_DIR 时读 ``%APPDATA%\\personal-agent\\config.json``。"""
        appdata, app_dir = self.appdata_dir()
        self.write_config_json({"default_model": "appdata-model"}, app_dir)
        os.environ.pop("DATA_DIR", None)

        with patch.dict(os.environ, {"APPDATA": str(appdata)}), patch.object(
            sys, "frozen", True, create=True
        ):
            settings = self.config.get_settings()

        self.assertEqual(settings.data_dir, app_dir, "未回落到 %APPDATA%\\personal-agent")
        self.assertEqual(settings.default_model, "appdata-model")

    def test_data_dir_takes_priority_over_appdata(self) -> None:
        """规格 5.3：DATA_DIR 优先于 %APPDATA% 兜底（两份 config.json 同时存在）。"""
        appdata, app_dir = self.appdata_dir()
        self.write_config_json({"default_model": "appdata-model"}, app_dir)
        self.write_config_json({"default_model": "data-dir-model"})

        with patch.dict(
            os.environ, {"APPDATA": str(appdata), "DATA_DIR": str(self.data_dir)}
        ), patch.object(sys, "frozen", True, create=True):
            settings = self.config.get_settings()

        self.assertEqual(settings.data_dir, self.data_dir, "DATA_DIR 未优先于 %APPDATA%")
        self.assertEqual(settings.default_model, "data-dir-model")

    def test_malformed_config_json_does_not_break_settings(self) -> None:
        """规格 5.3：config.json 损坏或字段非法时不崩溃，也不编造模型。"""
        (self.data_dir / CONFIG_FILENAME).write_text("{not json", encoding="utf-8")
        self.assertEqual(
            self.config.get_settings().default_model, "", "坏 JSON 应回落为空模型"
        )

        for payload in ({"default_model": "   "}, {"default_model": 42}, [1, 2, 3]):
            with self.subTest(payload=payload):
                self.write_config_json(payload)
                self.assertEqual(self.config.get_settings().default_model, "")


if __name__ == "__main__":
    unittest.main()
