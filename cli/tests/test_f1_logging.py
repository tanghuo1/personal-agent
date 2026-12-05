"""F1 日志验收：控制台只留 WARNING 以上，INFO/DEBUG 仅进日志文件。

说明：
- 一律使用临时 ``DATA_DIR``，日志写到 ``<tmp>/agent.log``，不触碰仓库内 ``data/``；
- 断言基于「实际输出文本」而非 handler 配置，避免绑定具体实现（级别或过滤器均可）；
- 每个用例前后保存/恢复根日志器 handler 与 ``logging_setup._INITIALIZED``，
  避免污染同进程内的其它测试。
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import logging
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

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
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
)

# 日志行形态：``%(asctime)s | %(levelname)s | %(name)s | %(message)s``
_LOG_LINE_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s*\|\s*(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\|"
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


class LoggingSplitTests(unittest.TestCase):
    """控制台 / 文件双通道的分流行为。"""

    def setUp(self) -> None:
        self.logging_setup = require_module(self, "agent.logging_setup")
        self.config = require_module(self, "agent.config")

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-f1-log-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)

        self.root = logging.getLogger()
        self._saved_handlers = list(self.root.handlers)
        self._saved_level = self.root.level
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
        self.addCleanup(self._restore_root_logger)

        # setup_logging 只在首次调用时生效，这里每次都重置该开关。
        initialized = patch.object(self.logging_setup, "_INITIALIZED", False)
        initialized.start()
        self.addCleanup(initialized.stop)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ.update({"DATA_DIR": str(self.tmp_dir), "NO_COLOR": "1"})

    def _restore_root_logger(self) -> None:
        """还原根日志器，避免临时 handler（含 StringIO 流）泄漏到其它测试。"""
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()
        for handler in self._saved_handlers:
            self.root.addHandler(handler)
        self.root.setLevel(self._saved_level)

    # -- 辅助 ---------------------------------------------------------------
    def _start(self, level: str) -> tuple[io.StringIO, logging.Logger]:
        """初始化日志并返回控制台 handler 的输出缓冲区。"""
        self.logging_setup.setup_logging(level)
        console = [
            handler
            for handler in self.root.handlers
            if isinstance(handler, logging.StreamHandler)
            and not isinstance(handler, logging.FileHandler)
        ]
        files = [
            handler for handler in self.root.handlers if isinstance(handler, logging.FileHandler)
        ]
        self.assertTrue(console, "未找到控制台 handler")
        self.assertTrue(files, f"未找到文件 handler（期望写入 {self.tmp_dir}）")

        buffer = io.StringIO()
        for handler in console:
            if hasattr(handler, "setStream"):
                handler.setStream(buffer)
            else:  # 自定义控制台 handler 的安兜
                handler.stream = buffer  # type: ignore[attr-defined]
        return buffer, logging.getLogger("agent.f1")

    def _emit(self, logger: logging.Logger, level: int, marker: str) -> None:
        """写入一条带唯一标记的日志并刷盘。"""
        logger.log(level, marker)
        for handler in self.root.handlers:
            with contextlib.suppress(Exception):
                handler.flush()

    def _log_file_text(self) -> str:
        log_file = self.config.get_settings().log_file
        if not log_file.is_file():
            return ""
        return log_file.read_text(encoding="utf-8", errors="replace")

    def _flush(self) -> None:
        """刷盘所有 handler，确保文件内容可读。"""
        for handler in self.root.handlers:
            with contextlib.suppress(Exception):
                handler.flush()

    # -- 用例 ---------------------------------------------------------------
    def test_info_goes_to_file_only(self) -> None:
        """F1：INFO 不进入控制台 handler，只进入文件 handler。"""
        buffer, logger = self._start("INFO")
        self._emit(logger, logging.INFO, "INFO-ONLY-MARKER")

        self.assertNotIn(
            "INFO-ONLY-MARKER",
            buffer.getvalue(),
            "INFO 日志出现在了控制台：F1 未合并",
        )
        self.assertIn(
            "INFO-ONLY-MARKER",
            self._log_file_text(),
            "INFO 日志未写入文件 handler",
        )

    def test_warning_goes_to_both(self) -> None:
        """F1：WARNING 同时进入控制台与文件。"""
        buffer, logger = self._start("INFO")
        self._emit(logger, logging.WARNING, "WARNING-MARKER")

        self.assertIn("WARNING-MARKER", buffer.getvalue(), "WARNING 未进入控制台")
        self.assertIn("WARNING-MARKER", self._log_file_text(), "WARNING 未写入文件")

    def test_debug_absent_from_console_when_disabled(self) -> None:
        """F1：DEBUG 开关关闭（LOG_LEVEL=INFO）时控制台没有 DEBUG。"""
        buffer, logger = self._start("INFO")
        self._emit(logger, logging.DEBUG, "DEBUG-DISABLED-MARKER")

        self.assertNotIn("DEBUG-DISABLED-MARKER", buffer.getvalue())

    def test_debug_captured_by_file_not_console(self) -> None:
        """F1：LOG_LEVEL=DEBUG 时 DEBUG 进文件，控制台仍然不显示 DEBUG。"""
        buffer, logger = self._start("DEBUG")
        self._emit(logger, logging.DEBUG, "DEBUG-FILE-MARKER")

        self.assertIn(
            "DEBUG-FILE-MARKER",
            self._log_file_text(),
            "LOG_LEVEL=DEBUG 时文件 handler 未记录 DEBUG",
        )
        self.assertNotIn(
            "DEBUG-FILE-MARKER",
            buffer.getvalue(),
            "控制台不应显示 DEBUG（控制台只留 WARNING 以上）",
        )

    def test_error_goes_to_console_and_file(self) -> None:
        """F1：ERROR 及以上仍进控制台（可读错误），同时保留到文件。"""
        buffer, logger = self._start("INFO")
        self._emit(logger, logging.ERROR, "ERROR-MARKER")
        self._emit(logger, logging.CRITICAL, "CRITICAL-MARKER")

        console = buffer.getvalue()
        log_file = self._log_file_text()
        self.assertIn("ERROR-MARKER", console, "ERROR 未进入控制台")
        self.assertIn("CRITICAL-MARKER", console, "CRITICAL 未进入控制台")
        self.assertIn("ERROR-MARKER", log_file, "ERROR 未写入文件")
        self.assertIn("CRITICAL-MARKER", log_file, "CRITICAL 未写入文件")

    def test_console_output_has_no_ansi_when_no_color(self) -> None:
        """F1/4.1 验收：NO_COLOR 下控制台输出不含 ANSI 转义。"""
        buffer, logger = self._start("INFO")
        self._emit(logger, logging.WARNING, "NO-ANSI-MARKER")

        console = buffer.getvalue()
        self.assertIn("NO-ANSI-MARKER", console)
        self.assertNotIn("\x1b[", console, "NO_COLOR 下控制台出现 ANSI 转义序列")

    def test_debug_flag_enabled_still_writes_debug_to_file(self) -> None:
        """F1/4.1：PERSONAL_AGENT_DEBUG=1 不破坏分流，DEBUG 仍完整进文件。"""
        os.environ["PERSONAL_AGENT_DEBUG"] = "1"
        buffer, logger = self._start("DEBUG")
        self._emit(logger, logging.DEBUG, "DEBUG-FLAG-MARKER")

        self.assertIn(
            "DEBUG-FLAG-MARKER",
            self._log_file_text(),
            "调试开关打开后 DEBUG 未写入文件",
        )
        # 规格允许调试开关在控制台显示细节，这里只要求不破坏文件记录。
        self.assertIsInstance(buffer.getvalue(), str)

    def test_mask_secret_hides_full_key(self) -> None:
        """F1/4.1：脱敏工具不得回带完整 Key（日志格式约定沿用）。"""
        secret = "sk-live-0123456789abcdef"
        masked = self.logging_setup.mask_secret(secret)

        self.assertTrue(masked, "mask_secret 返回空串")
        self.assertNotEqual(masked, secret, "mask_secret 未做任何脱敏")
        self.assertNotIn(secret, masked, "mask_secret 泄漏了完整 Key")
        self.assertTrue(
            self.logging_setup.mask_secret(""),
            "未配置 Key 时应返回可读占位文本",
        )


class ConversationConsoleTests(unittest.TestCase):
    """一条完整对话的控制台输出里不应夹带日志行。"""

    def setUp(self) -> None:
        self.logging_setup = require_module(self, "agent.logging_setup")
        self.cli_app = require_module(self, "cli.app")
        self.cli_render = require_module(self, "cli.render")
        self.config = require_module(self, "agent.config")

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-f1-talk-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)

        self.root = logging.getLogger()
        self._saved_handlers = list(self.root.handlers)
        self._saved_level = self.root.level
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
        self.addCleanup(self._restore_root_logger)

        initialized = patch.object(self.logging_setup, "_INITIALIZED", False)
        initialized.start()
        self.addCleanup(initialized.stop)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ.update(
            {
                "DATA_DIR": str(self.tmp_dir),
                "NO_COLOR": "1",
                "LOG_LEVEL": "INFO",
                "MAGPIE_BASE_URL": "http://127.0.0.1:3425/v1",
                "DEFAULT_MODEL": "f1-test-model",
                "PERSONAL_AGENT_DEBUG": "0",
            }
        )

    def _restore_root_logger(self) -> None:
        for handler in list(self.root.handlers):
            self.root.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()
        for handler in self._saved_handlers:
            self.root.addHandler(handler)
        self.root.setLevel(self._saved_level)

    def _flush(self) -> None:
        """刷盘所有 handler，确保文件内容可读。"""
        for handler in self.root.handlers:
            with contextlib.suppress(Exception):
                handler.flush()

    def _log_file_text(self) -> str:
        log_file = self.config.get_settings().log_file
        if not log_file.is_file():
            return ""
        return log_file.read_text(encoding="utf-8", errors="replace")

    def _run_conversation(self) -> tuple[int, str, str]:
        """跑一轮假对话，返回 (退出码, stdout, stderr)。"""
        kernel_logger = logging.getLogger("agent.graph")

        def fake_run_agent(
            text: str, *, approval_handler: Any = None, **_kwargs: Any
        ) -> str:
            del approval_handler
            kernel_logger.info("收到输入，长度=%d", len(text))
            kernel_logger.info("模型回复已生成")
            return "你好，我在。"

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.logging_setup.setup_logging("INFO")
            style = self.cli_render.Style(enabled=False)
            with patch.object(self.cli_app, "_is_configured", return_value=True), patch.object(
                self.cli_app, "run_agent", side_effect=fake_run_agent
            ), patch(
                "agent.memory.load_todos", return_value=[]
            ):
                exit_code = self.cli_app._run_once("你好", style)
        self._flush()
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_conversation_console_output_has_no_log_lines(self) -> None:
        """F1：完整一轮对话的控制台输出不含时间戳 / 模块名日志行。"""
        exit_code, stdout, stderr = self._run_conversation()

        console_text = stdout + stderr
        self.assertEqual(exit_code, 0)
        self.assertIn("你好，我在。", stdout, "回复未输出到控制台")

        match = _LOG_LINE_PATTERN.search(console_text)
        self.assertIsNone(
            match,
            "控制台出现日志行（时间戳 + 级别 + 模块名）：F1 未合并\n"
            f"匹配片段：{match.group(0) if match else ''!r}\n"
            "---\n" + console_text,
        )
        for marker in ("| INFO |", "| DEBUG |", "agent.graph |", "agent.graph", "cli |"):
            self.assertNotIn(marker, console_text, f"控制台出现日志格式片段：{marker}")
        self.assertNotIn("收到输入，长度", console_text, "INFO 日志内容泄漏到控制台")

    def test_conversation_console_has_no_ansi_codes(self) -> None:
        """F1/4.1 验收：关闭颜色后整轮对话输出不含 ANSI 转义。"""
        _exit_code, stdout, stderr = self._run_conversation()

        console_text = stdout + stderr
        self.assertNotIn("\x1b[", console_text, "NO_COLOR 下对话输出出现 ANSI 转义序列")

    def test_conversation_info_records_kept_in_log_file(self) -> None:
        """F1/4.1 验收：data/agent.log 完整保留这一轮的 INFO 记录。"""
        _exit_code, _stdout, _stderr = self._run_conversation()

        log_file = self._log_file_text()
        self.assertIn("收到输入，长度", log_file, "INFO 日志未进入日志文件")
        self.assertIn("模型回复已生成", log_file, "INFO 日志未完整进入日志文件")


if __name__ == "__main__":
    unittest.main()
