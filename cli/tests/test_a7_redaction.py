"""A7（F11）：操作记录与日志脱敏补全。

覆盖 mysql/mysqldump/mariadb/psql 的 ``-p<密码>``、密钥键值对、
AKIA、sk- 与 URL 中的 ``user:pass@``；``find . -print`` 不得被改动。
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent.graph  # noqa: F401,E402 - 按生产入口先导入 graph
from agent import config  # noqa: E402
from agent import logging_setup  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon.schedule import default_db_path  # noqa: E402
from tools import registry  # noqa: E402

_AKIA_KEY = "AKIA" + "1234567890ABCDEF"
_SK_KEY = "sk-" + "A" * 24
_KV_SECRET = "kv" + "-secret-value-42"
_URL_USER = "alice"
_URL_PASS = "Url" + "Secret6"
_PW_MYSQL = "Hunter" + "2Pass"
_PW_DUMP = "Dump" + "Pass9"
_PW_MARIA = "Maria" + "Pass7"
_PW_PG = "Pg" + "Secret5"

# (标签, 命令/文本, 不得出现的原值)
_SECRET_CASES = (
    ("mysql-p", f"mysql -u root -p{_PW_MYSQL} db", (_PW_MYSQL,)),
    (
        "mysqldump-p",
        f"mysqldump -u root -p{_PW_DUMP} mydb > dump.sql",
        (_PW_DUMP,),
    ),
    ("mariadb-p", f"mariadb -u root -p{_PW_MARIA} db", (_PW_MARIA,)),
    ("psql-p", f"psql -U admin -p{_PW_PG} db", (_PW_PG,)),
    (
        "key-value",
        "export API_KEY=" + _KV_SECRET,
        (_KV_SECRET,),
    ),
    (
        "aws-access-key",
        f"aws configure set aws_access_key_id {_AKIA_KEY}",
        (_AKIA_KEY,),
    ),
    (
        "sk-key",
        f"curl --key {_SK_KEY} https://api.example.com",
        (_SK_KEY,),
    ),
    (
        "url-credentials",
        f"curl https://{_URL_USER}:{_URL_PASS}@example.com/private",
        (_URL_USER, _URL_PASS),
    ),
)


def _ok_handler(params: dict) -> dict:
    return {"ok": True, "data": {}, "message": "ok"}


class A7RedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a7-redact-")
        self.addCleanup(self.temp.cleanup)
        self.root_dir = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root_dir / "data"),
                "LOG_LEVEL": "INFO",
                "PERSONAL_AGENT_DEBUG": "",
                "NO_COLOR": "1",
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def _invoke(self, name: str, params: dict) -> dict:
        spec = registry.TOOL_REGISTRY[name]
        patched = dataclasses.replace(spec, handler=_ok_handler)
        with mock.patch.dict(registry.TOOL_REGISTRY, {name: patched}):
            fn = registry.get_handler(name)
            assert fn is not None
            return fn(params)

    def test_redact_text_covers_each_secret_shape(self) -> None:
        for label, text, raw_values in _SECRET_CASES:
            with self.subTest(shape=label):
                redacted = logging_setup.redact_text(text)
                for raw in raw_values:
                    self.assertNotIn(raw, redacted)
                self.assertIn("***", redacted)

    def test_find_print_is_not_redacted(self) -> None:
        command = "find . -print"
        self.assertEqual(logging_setup.redact_text(command), command)

    def test_action_summary_and_target_hide_each_secret_shape(self) -> None:
        with registry.action_context(session_id="sess-a7"):
            for _label, command, _raw_values in _SECRET_CASES:
                self._invoke("run_shell", {"command": command})

        rows = actions_store.list_actions()
        self.assertEqual(len(rows), len(_SECRET_CASES))
        for label, _command, raw_values in _SECRET_CASES:
            with self.subTest(shape=label):
                for row in rows:
                    for raw in raw_values:
                        self.assertNotIn(raw, row["summary"])
                        self.assertNotIn(raw, row["target"])

        db = sqlite3.connect(str(default_db_path()))
        try:
            raw_rows = db.execute("SELECT * FROM actions").fetchall()
        finally:
            db.close()
        flat = repr(raw_rows)
        for label, _command, raw_values in _SECRET_CASES:
            with self.subTest(shape=label, where="sqlite"):
                for raw in raw_values:
                    self.assertNotIn(raw, flat)

    def test_log_file_hides_each_secret_shape(self) -> None:
        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        saved_level = root_logger.level
        saved_initialized = logging_setup._INITIALIZED
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        logging_setup._INITIALIZED = False

        def restore() -> None:
            for agent_handler in list(root_logger.handlers):
                root_logger.removeHandler(agent_handler)
                with contextlib.suppress(Exception):
                    agent_handler.close()
            for agent_handler in saved_handlers:
                root_logger.addHandler(agent_handler)
            root_logger.setLevel(saved_level)
            logging_setup._INITIALIZED = saved_initialized

        self.addCleanup(restore)

        logging_setup.setup_logging("INFO")
        logger = logging.getLogger("agent.a7.redact")
        for _label, text, _raw_values in _SECRET_CASES:
            logger.warning("probe %s", text)
        for agent_handler in root_logger.handlers:
            with contextlib.suppress(Exception):
                agent_handler.flush()

        log_text = config.get_settings().log_file.read_text(encoding="utf-8")
        self.assertIn("probe", log_text)
        for label, _text, raw_values in _SECRET_CASES:
            with self.subTest(shape=label):
                for raw in raw_values:
                    self.assertNotIn(raw, log_text)


if __name__ == "__main__":
    unittest.main()
