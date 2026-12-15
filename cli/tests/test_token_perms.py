"""L6 token 文件权限：mock icacls 调用参数与非 Windows 跳过。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from daemon import token_perms


class TokenPermissionsTests(unittest.TestCase):
    def test_windows_icacls_arguments(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        target = Path(tempfile.gettempdir()) / "pa-token-test" / "token"
        with mock.patch.object(token_perms, "IS_WINDOWS", True), mock.patch.object(
            token_perms.subprocess, "run", return_value=completed
        ) as run:
            ok = token_perms.restrict_token_file(target, user="alice")

        self.assertTrue(ok)
        run.assert_called_once()
        args, kwargs = run.call_args
        command = args[0]
        self.assertEqual(command[0], "icacls")
        self.assertEqual(command[1], str(target))
        self.assertIn("/inheritance:r", command)
        self.assertIn("/grant:r", command)
        grant_index = command.index("/grant:r")
        self.assertEqual(command[grant_index + 1], "alice:F")
        self.assertEqual(len(command), 5)
        self.assertTrue(kwargs.get("check") is False)
        self.assertTrue(kwargs.get("capture_output"))
        self.assertEqual(kwargs.get("timeout"), 10.0)

    def test_uses_current_user_when_not_supplied(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(token_perms, "IS_WINDOWS", True), mock.patch.dict(
            token_perms.os.environ, {"USERNAME": "bob"}, clear=False
        ), mock.patch.object(
            token_perms.subprocess, "run", return_value=completed
        ) as run:
            ok = token_perms.restrict_token_file("/tmp/token")

        self.assertTrue(ok)
        command = run.call_args.args[0]
        self.assertIn("bob:F", command)

    def test_non_windows_skips_icacls(self) -> None:
        with mock.patch.object(token_perms, "IS_WINDOWS", False), mock.patch.object(
            token_perms.subprocess, "run"
        ) as run:
            ok = token_perms.restrict_token_file("/tmp/token", user="alice")

        self.assertFalse(ok)
        run.assert_not_called()

    def test_failure_only_warns_and_returns_false(self) -> None:
        completed = SimpleNamespace(returncode=5, stdout="", stderr="access denied")
        with mock.patch.object(token_perms, "IS_WINDOWS", True), mock.patch.object(
            token_perms.subprocess, "run", return_value=completed
        ), self.assertLogs(token_perms.logger, level="WARNING") as logs:
            ok = token_perms.restrict_token_file("/tmp/token", user="alice")

        self.assertFalse(ok)
        self.assertTrue(any("icacls" in line for line in logs.output))

    def test_exception_only_warns_and_returns_false(self) -> None:
        with mock.patch.object(token_perms, "IS_WINDOWS", True), mock.patch.object(
            token_perms.subprocess, "run", side_effect=OSError("icacls missing")
        ), self.assertLogs(token_perms.logger, level="WARNING") as logs:
            ok = token_perms.restrict_token_file("/tmp/token", user="alice")

        self.assertFalse(ok)
        self.assertTrue(any("收紧 token 文件权限失败" in line for line in logs.output))

    def test_daemon_token_and_mobile_token_apply_restriction(self) -> None:
        from daemon import mobile, server

        with tempfile.TemporaryDirectory(prefix="pa-token-perms-") as tmp:
            root = Path(tmp)
            with mock.patch.object(server, "restrict_token_file") as restrict:
                token = server._load_or_create_token(root, None)
            self.assertTrue(token)
            restrict.assert_called_once_with(root / "token")

            with mock.patch.object(
                token_perms, "restrict_token_file"
            ) as mobile_restrict:
                mobile_token = mobile.load_or_create_mobile_token(
                    root, main_token=token
                )
            self.assertTrue(mobile_token)
            mobile_restrict.assert_called_once_with(root / mobile.MOBILE_TOKEN_FILENAME)


if __name__ == "__main__":
    unittest.main()
