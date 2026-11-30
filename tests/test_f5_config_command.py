"""F5 /config 验收：展示网关地址、掩码 Key、模型、日志级别、数据目录、历史上限。

说明：
- 走用户真实路径 ``cli.commands.dispatch_command("/config")``；
- 一律使用临时 ``DATA_DIR``，不污染仓库内 ``data/``；
- Key 掩码只断言「不出现完整 Key」+「出现掩码符号」，不绑定具体掩码格式。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

GATEWAY_URL = "http://127.0.0.1:3499/v1"
GATEWAY_KEY = "{{SECRET_su8l9tw5}}"
MODEL_NAME = "config-show-model"
LOG_LEVEL = "WARNING"
HISTORY_LIMIT = "7"

# 常见掩码形态：***、…、...
_MASK_PATTERN = re.compile(r"\*{2,}|…|\.{3}")

_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MAGPIE_BASE_URL",
    "MAGPIE_API_KEY",
    "MAGPIE_CALLER_ID",
    "DEFAULT_MODEL",
    "AGENT_MODEL",
    "DATA_DIR",
    "LOG_LEVEL",
    "HISTORY_LIMIT",
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
)


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class ConfigCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.commands = require_module(self, "cli.commands")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent_f5_cfg_"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ.update(
            {
                "DATA_DIR": str(self.tmp_dir),
                "NO_COLOR": "1",
                "MAGPIE_BASE_URL": GATEWAY_URL,
                "MAGPIE_API_KEY": GATEWAY_KEY,
                # 让「Key」无论取网关密钥还是旧 OPENAI 密钥，都必须被掩码。
                "OPENAI_API_KEY": GATEWAY_KEY,
                "DEFAULT_MODEL": MODEL_NAME,
                "LOG_LEVEL": LOG_LEVEL,
                "HISTORY_LIMIT": HISTORY_LIMIT,
            }
        )

    def _render(self) -> str:
        output = self.commands.dispatch_command("/config")
        self.assertIsInstance(output, str)
        self.assertNotIn(
            "未识别的命令",
            output,
            "/config 命令未注册：F5 未合并；当前输出为 " + repr(output),
        )
        return output

    def _set_env(self, **values: str | None) -> None:
        """在已隔离的环境上补充本次用例的覆盖值。"""
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_config_shows_gateway_and_masks_key(self) -> None:
        """F5：输出含网关地址，Key 为掩码（不含完整 Key 字符串）。"""
        output = self._render()

        self.assertIn(GATEWAY_URL, output, f"/config 未显示网关地址：\n{output}")
        self.assertNotIn(GATEWAY_KEY, output, f"/config 泄漏了完整 Key：\n{output}")
        self.assertRegex(output, _MASK_PATTERN, f"/config 未显示掩码 Key：\n{output}")

    def test_config_shows_model_log_level_data_dir_and_history_limit(self) -> None:
        """F5：输出含模型、日志级别、数据目录与历史上限。"""
        output = self._render()

        self.assertIn(MODEL_NAME, output, f"/config 未显示模型：\n{output}")
        self.assertIn(LOG_LEVEL, output, f"/config 未显示日志级别：\n{output}")
        self.assertIn(
            self.tmp_dir.name,
            output,
            f"/config 未显示数据目录 {self.tmp_dir.name!r}：\n{output}",
        )
        self.assertIn(
            HISTORY_LIMIT,
            output,
            f"/config 未显示历史上限 {HISTORY_LIMIT}：\n{output}",
        )

    def test_config_masks_short_key_entirely(self) -> None:
        """F5/4.5：短 Key 也不得全文展示，仍要出现掩码符号。"""
        short_key = "Zz9Qq"
        self._set_env(MAGPIE_API_KEY=short_key, OPENAI_API_KEY=short_key)

        output = self._render()

        self.assertNotIn(short_key, output, f"/config 泄漏了短 Key：\n{output}")
        self.assertRegex(output, _MASK_PATTERN, f"/config 未显示掩码：\n{output}")

    def test_config_masks_legacy_openai_key_only(self) -> None:
        """F5/4.5：只配旧 OPENAI_API_KEY 时输出同样脱敏。"""
        legacy_key = "{{SECRET_36xmu3iu}}"
        self._set_env(
            MAGPIE_API_KEY=None,
            OPENAI_API_KEY=legacy_key,
            MAGPIE_BASE_URL=GATEWAY_URL,
            DEFAULT_MODEL=MODEL_NAME,
        )

        output = self._render()

        self.assertNotIn(legacy_key, output, f"/config 泄漏了完整 Key：\n{output}")
        self.assertRegex(output, _MASK_PATTERN, f"/config 未显示掩码 Key：\n{output}")

    def test_config_without_any_key_is_readable(self) -> None:
        """F5/4.5：完全未配置 Key 时给可读占位，不崩溃、不抛堆栈。"""
        self._set_env(MAGPIE_API_KEY=None, OPENAI_API_KEY=None)

        output = self._render()

        self.assertTrue(output.strip(), "/config 输出为空")
        self.assertIn(GATEWAY_URL, output)
        self.assertNotIn("Traceback", output)

    def test_config_shows_current_and_default_model(self) -> None:
        """F5/4.5：同时展示当前（会话）模型与持久化默认模型。"""
        provider = require_module(self, "agent.provider")
        session_model = "session-override-model"
        self._set_env(DEFAULT_MODEL=MODEL_NAME, AGENT_MODEL="")

        with patch.object(provider, "get_active_model", return_value=session_model):
            output = self._render()

        self.assertIn(session_model, output, f"/config 未显示当前模型：\n{output}")
        self.assertIn(MODEL_NAME, output, f"/config 未显示默认模型：\n{output}")

    def test_help_lists_config_command(self) -> None:
        """F5/4.3：/help 与命令面板同源，新命令 /config 已注册。"""
        output = self.commands.dispatch_command("/help")

        self.assertIsInstance(output, str)
        self.assertIn("/config", output, f"/help 未列出 /config：\n{output}")


if __name__ == "__main__":
    unittest.main()
