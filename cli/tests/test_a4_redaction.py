"""A4：脱敏改成通用规则。

覆盖通用键值（含引号包裹、带空格的值）、带 ``-``/``_`` 的 ``sk-`` 密钥、
命令行凭据（curl -u/--user、sshpass -p、mysql/psql 引号 -p）、
HTTP 头（X-Api-Key、Authorization: Basic）；并确认非密钥片段不被改动。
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

_SK_PROJ = "sk-proj-AbCdEf0123456789_-xyzQ"
_SK_ANT = "sk-ant-api03-AbCdEf0123456789_-xyzQ"
_BASIC = "QTRBdXRoNDI6cGFzcw=="

# (标签, 命令/文本, 不得出现的原值)
_SECRET_CASES = (
    ("json-api-key", '{"api_key": "A4JsonSecret99"}', ("A4JsonSecret99",)),
    ("sk-proj", f"probe {_SK_PROJ}", (_SK_PROJ,)),
    ("sk-ant", f"probe {_SK_ANT}", (_SK_ANT,)),
    (
        "curl-u",
        "curl -u admin:A4CurlPass42 https://example.com",
        ("A4CurlPass42",),
    ),
    (
        "curl-user-long",
        "curl --user admin:A4LongPass42 https://example.com",
        ("A4LongPass42",),
    ),
    (
        "x-api-key-header",
        'curl -H "X-Api-Key: A4HeaderKey42" https://example.com',
        ("A4HeaderKey42",),
    ),
    (
        "authorization-basic",
        f"Authorization: Basic {_BASIC}",
        (_BASIC,),
    ),
    ("sshpass-p", "sshpass -p A4SshPass42 ssh user@host", ("A4SshPass42",)),
    ("db-pass", "DB_PASS=A4DbPass42 ./app", ("A4DbPass42",)),
    ("secret-key-colon", "secret_key: A4SecretKey42", ("A4SecretKey42",)),
    (
        "quoted-space-password",
        '{"password": "Hunter 2"}',
        ("Hunter 2", "Hunter"),
    ),
    (
        "mysql-quoted-space",
        "mysql -u root -p'Hunter 2' db",
        ("Hunter 2", "Hunter"),
    ),
    (
        "psql-quoted-space",
        "psql -U admin -p 'Pg Hunter 2' db",
        ("Hunter 2", "Hunter"),
    ),
)

_GENERIC_HITS = (
    ("DB_PASS", "DB_PASS=A4Val42x"),
    ("db.pass", "db.pass=A4Val42x"),
    ("db_pwd", "db_pwd=A4Val42x"),
    ("secret_key", "secret_key=A4Val42x"),
    ("quoted api_key", '"api_key": "A4Val42x"'),
    ("apiKey", "apiKey=A4Val42x"),
    ("client_secret", "client_secret: A4Val42x"),
    ("access_token", "access_token=A4Val42x"),
)

_UNCHANGED = (
    "find . -print",
    "tokens: 1186",
    "max_tokens=1024",
    "bypass_proxy=true",
    "pass_rate: 0.95",
    "token_count: 1186",
    "max_token=4096",
    "PWD=/home/u/proj",
    "OLDPWD=/tmp",
    "passenger=abcdefg",
    "pass_count=12",
    "bypass=true",
)


def _ok_handler(params: dict) -> dict:
    return {"ok": True, "data": {}, "message": "ok"}


class A4RedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a4-redact-")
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

    def test_generic_key_value_hits(self) -> None:
        for label, text in _GENERIC_HITS:
            with self.subTest(key=label):
                redacted = logging_setup.redact_text(text)
                self.assertNotIn("A4Val42x", redacted)
                self.assertIn("***", redacted)

    def test_non_secret_shapes_are_unchanged(self) -> None:
        for text in _UNCHANGED:
            with self.subTest(text=text):
                self.assertEqual(logging_setup.redact_text(text), text)

    def test_action_summary_and_target_hide_each_secret_shape(self) -> None:
        with registry.action_context(session_id="sess-a4"):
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
        logger = logging.getLogger("agent.a4.redact")
        for _label, text, _raw_values in _SECRET_CASES:
            logger.warning("a4 probe %s", text)
        for agent_handler in root_logger.handlers:
            with contextlib.suppress(Exception):
                agent_handler.flush()

        log_text = config.get_settings().log_file.read_text(encoding="utf-8")
        self.assertIn("a4 probe", log_text)
        for label, _text, raw_values in _SECRET_CASES:
            with self.subTest(shape=label):
                for raw in raw_values:
                    self.assertNotIn(raw, log_text)


if __name__ == "__main__":
    unittest.main()
