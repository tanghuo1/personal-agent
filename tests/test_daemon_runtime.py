"""daemon 运行时边界：会话 id 校验与事件字段。"""

from __future__ import annotations

import unittest

from daemon.runtime import validate_session_id


class SessionIdValidationTest(unittest.TestCase):
    def test_accepts_normal_ids(self) -> None:
        for value in ("s1", "default", "A-b_9", "x" * 64):
            self.assertEqual(validate_session_id(value), value)

    def test_rejects_traversal_and_reserved_names(self) -> None:
        for value in ("", ".", "..", "../x", "a/b", "con", "NUL", "COM1", "x" * 65):
            with self.assertRaises(ValueError, msg=value):
                validate_session_id(value)


if __name__ == "__main__":
    unittest.main()
