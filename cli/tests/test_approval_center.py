"""D6 审批中心（/approvals）命令测试。

每个用例都使用独立的临时 ``DATA_DIR``；daemon registry 查找被 patch 为 None，
统一走 ``DATA_DIR/approvals.json`` 文件存储，不依赖任何在线服务。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli.commands import CommandContext, cmd_approvals, cmd_help


def _approval(
    approval_id: str,
    tool: str,
    params: dict,
    *,
    session: str = "s1",
    risk: str | None = "high",
    status: str = "pending",
) -> dict:
    item = {
        "id": approval_id,
        "tool": tool,
        "session_id": session,
        "params": params,
        "status": status,
    }
    if risk is not None:
        item["risk"] = risk
    return item


class ApprovalCenterCase(unittest.TestCase):
    """准备临时 DATA_DIR 与 approvals.json。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-approvals-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        # 测试环境没有同进程 daemon，固定走 JSON 文件存储。
        registry = patch("cli.commands._daemon_approval_registry", return_value=None)
        registry.start()
        self.addCleanup(registry.stop)

    @property
    def approvals_file(self) -> Path:
        return self.root / "approvals.json"

    def seed(self, items: list[dict]) -> None:
        self.approvals_file.write_text(
            json.dumps({"approvals": items}, ensure_ascii=False), encoding="utf-8"
        )

    def stored(self) -> list[dict]:
        payload = json.loads(self.approvals_file.read_text(encoding="utf-8"))
        return payload["approvals"]

    def run_command(self, args: str = "") -> str:
        return cmd_approvals(CommandContext(), args).output


# ---------------------------------------------------------------------------
# 1. 没有待审批
# ---------------------------------------------------------------------------
class EmptyApprovalTests(ApprovalCenterCase):
    def test_missing_file_shows_nothing_pending(self) -> None:
        self.assertFalse(self.approvals_file.exists())
        self.assertIn("没有待审批的操作", self.run_command())

    def test_only_resolved_records_shows_nothing_pending(self) -> None:
        self.seed(
            [
                _approval(
                    "a1b2c3",
                    "run_shell",
                    {"command": "dir"},
                    status="allowed",
                )
            ]
        )
        self.assertIn("没有待审批的操作", self.run_command())


# ---------------------------------------------------------------------------
# 2. 两条待审批
# ---------------------------------------------------------------------------
class ListApprovalTests(ApprovalCenterCase):
    def test_lists_two_pending_items(self) -> None:
        self.seed(
            [
                _approval(
                    "a1b2c3",
                    "run_shell",
                    {"command": "del /f /s /q D:\\tmp\\*"},
                    session="s1",
                    risk="high",
                ),
                _approval(
                    "d4e5f6",
                    "write_file",
                    {"path": "D:\\proj\\a.py"},
                    session="s2",
                    risk="medium",
                ),
            ]
        )

        output = self.run_command()
        self.assertIn("待审批 2 项", output)
        self.assertIn("[1] a1b2c3", output)
        self.assertIn("[2] d4e5f6", output)
        self.assertIn("run_shell", output)
        self.assertIn("write_file", output)
        self.assertIn("命令：del /f /s /q D:\\tmp\\*", output)
        self.assertIn("路径：D:\\proj\\a.py", output)

    def test_missing_risk_shows_unknown(self) -> None:
        self.seed([_approval("a1b2c3", "write_file", {"path": "x.txt"}, risk=None)])
        self.assertIn("风险 unknown", self.run_command())


# ---------------------------------------------------------------------------
# 3. allow 按序号 / 4. deny 按 id
# ---------------------------------------------------------------------------
class ResolveApprovalTests(ApprovalCenterCase):
    def seed_two(self) -> None:
        self.seed(
            [
                _approval("a1b2c3", "run_shell", {"command": "dir"}),
                _approval("d4e5f6", "write_file", {"path": "a.py"}),
            ]
        )

    def test_allow_by_index(self) -> None:
        self.seed_two()
        output = self.run_command("allow 1")
        self.assertIn("已批准 a1b2c3", output)

        stored = {item["id"]: item for item in self.stored()}
        self.assertEqual(stored["a1b2c3"]["status"], "allowed")
        # 未操作的另一条仍是 pending。
        self.assertEqual(stored["d4e5f6"]["status"], "pending")

    def test_deny_by_id(self) -> None:
        self.seed_two()
        output = self.run_command("deny d4e5f6")
        self.assertIn("已拒绝 d4e5f6", output)

        stored = {item["id"]: item for item in self.stored()}
        self.assertEqual(stored["d4e5f6"]["status"], "denied")
        self.assertEqual(stored["a1b2c3"]["status"], "pending")

    def test_allow_unknown_id(self) -> None:
        self.seed_two()
        self.assertIn("没有这个审批项", self.run_command("allow nope"))

    def test_allow_out_of_range_index(self) -> None:
        self.seed_two()
        self.assertIn("没有这个审批项", self.run_command("allow 9"))

    def test_resolved_item_cannot_be_resolved_again(self) -> None:
        self.seed(
            [_approval("a1b2c3", "run_shell", {"command": "dir"}, status="allowed")]
        )
        self.assertIn("没有这个审批项", self.run_command("allow a1b2c3"))


# ---------------------------------------------------------------------------
# 5. clear
# ---------------------------------------------------------------------------
class ClearApprovalTests(ApprovalCenterCase):
    def test_clear_removes_resolved_keeps_pending(self) -> None:
        self.seed(
            [
                _approval("a1b2c3", "run_shell", {"command": "dir"}, status="allowed"),
                _approval("d4e5f6", "write_file", {"path": "a.py"}, status="pending"),
                _approval("e7f8g9", "run_shell", {"command": "pwd"}, status="denied"),
            ]
        )

        output = self.run_command("clear")
        self.assertIn("已清理 2 条", output)

        remaining = self.stored()
        self.assertEqual([item["id"] for item in remaining], ["d4e5f6"])
        self.assertEqual(remaining[0]["status"], "pending")

    def test_clear_with_nothing_resolved(self) -> None:
        self.seed([_approval("d4e5f6", "write_file", {"path": "a.py"})])
        self.assertIn("已清理 0 条", self.run_command("clear"))


# ---------------------------------------------------------------------------
# 6. /help 与未知子命令
# ---------------------------------------------------------------------------
class HelpAndUsageTests(ApprovalCenterCase):
    def test_help_mentions_approvals(self) -> None:
        output = cmd_help(CommandContext()).output
        self.assertIn("/approvals", output)
        self.assertIn("查看/处理待审批操作", output)

    def test_unknown_subcommand_shows_usage(self) -> None:
        self.assertIn("用法：/approvals", self.run_command("bogus"))


if __name__ == "__main__":
    unittest.main()
