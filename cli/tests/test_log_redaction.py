"""S6：日志轮转与全局脱敏测试。

- 超过 30MB 后目录里最多 6 个日志文件（当前 + 5 个备份）；
- Bearer / x-pa-token / 已登记密钥落盘为 ***；
- 轮转时 PermissionError 被捕获，日志继续写。
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config
from agent import logging_setup
from agent import secrets

_ENV_KEYS = ("DATA_DIR", "LOG_LEVEL", "PERSONAL_AGENT_DEBUG", "NO_COLOR")


class LogRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-s6-log-"))
        self.addCleanup(self._cleanup_tmp)

        self.root = logging.getLogger()
        self._saved_handlers = list(self.root.handlers)
        self._saved_level = self.root.level
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
        self.addCleanup(self._restore_root)

        self._saved_initialized = logging_setup._INITIALIZED
        logging_setup._INITIALIZED = False
        self.addCleanup(self._restore_initialized)

        self._saved_known = set(secrets._KNOWN_VALUES)
        self.addCleanup(self._restore_known)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ.update({"DATA_DIR": str(self.tmp_dir), "NO_COLOR": "1"})

    def _cleanup_tmp(self) -> None:
        import shutil

        shutil.rmtree(str(self.tmp_dir), ignore_errors=True)

    def _restore_initialized(self) -> None:
        logging_setup._INITIALIZED = self._saved_initialized

    def _restore_known(self) -> None:
        secrets._KNOWN_VALUES.clear()
        secrets._KNOWN_VALUES.update(self._saved_known)

    def _restore_root(self) -> None:
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()
        for handler in self._saved_handlers:
            self.root.addHandler(handler)
        self.root.setLevel(self._saved_level)

    def _flush_all(self) -> None:
        for handler in self.root.handlers:
            with contextlib.suppress(Exception):
                handler.flush()

    def _log_file(self) -> Path:
        return config.get_settings().log_file

    def test_rotation_keeps_at_most_six_files(self) -> None:
        """写入超过 30MB 后目录里最多 6 个日志文件（5 备份 + 当前）。"""
        logging_setup.setup_logging("INFO")
        logger = logging.getLogger("agent.s6.rotate")
        chunk = "R" * (1024 * 1024)
        for index in range(32):
            logger.info("chunk-%d %s", index, chunk)
        self._flush_all()
        for handler in self.root.handlers:
            with contextlib.suppress(Exception):
                handler.close()

        files = [path for path in self.tmp_dir.iterdir() if path.name.startswith("agent.log")]
        self.assertGreaterEqual(len(files), 1)
        self.assertLessEqual(len(files), 6, f"轮转文件过多：{[p.name for p in files]}")

    def test_redacts_tokens_and_registered_secret(self) -> None:
        """Bearer / x-pa-token / 已登记密钥落盘后全部是 ***。"""
        logging_setup.setup_logging("INFO")
        logger = logging.getLogger("agent.s6.redact")

        bearer = "tok" + "enABCDEF123"
        xpa = "secret" + "XPA98765"
        sk_key = "sk-" + "A" * 24
        ghp_key = "ghp_" + "b" * 32
        tvly_key = "tvly-" + "c" * 12
        known = "known-" + "secret-value-42"
        secrets.register_secret_value(known)

        logger.warning(
            "probe Bearer %s x-pa-token: %s sk=%s gh=%s tv=%s known=%s",
            bearer,
            xpa,
            sk_key,
            ghp_key,
            tvly_key,
            known,
        )
        self._flush_all()

        text = self._log_file().read_text(encoding="utf-8")
        self.assertIn("probe", text)
        for raw in (bearer, xpa, sk_key, ghp_key, tvly_key, known):
            self.assertNotIn(raw, text, f"日志泄漏了敏感值：{raw[:6]}…")
        self.assertIn("***", text)

    def test_permission_error_during_rollover_keeps_writing(self) -> None:
        """轮转 rename 抛 PermissionError 时不崩溃，后续日志继续落盘。"""
        logging_setup.setup_logging("INFO")
        logger = logging.getLogger("agent.s6.permission")
        handlers = [
            handler
            for handler in self.root.handlers
            if isinstance(handler, logging.FileHandler)
        ]
        self.assertTrue(handlers, "未找到文件 handler")
        log_path = self._log_file()
        handlers[0].maxBytes = 200

        logger.warning("seed " + "S" * 250)
        with patch("os.rename", side_effect=PermissionError("locked by another process")):
            logger.warning("AFTER-ROTATE-MARKER")
        self._flush_all()

        text = log_path.read_text(encoding="utf-8")
        self.assertIn("AFTER-ROTATE-MARKER", text)
        self.assertIn("seed", text)


if __name__ == "__main__":
    unittest.main()
