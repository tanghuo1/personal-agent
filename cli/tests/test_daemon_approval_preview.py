"""审批预览：daemon 事件/请求与协议校验。

只测内存与临时目录，不启动真实网络或模型。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from daemon import protocol
from daemon.approvals import ApprovalRegistry
from daemon.events import EventHub
from daemon.runtime import Runtime
from daemon.store import Store

from agent import config
from tools import patch_tool, registry

PREVIEW = {
    "kind": "apply_patch",
    "fileCount": 1,
    "additions": 1,
    "deletions": 1,
    "hunks": 1,
    "files": [
        {
            "path": "a.py",
            "hunks": 1,
            "additions": 1,
            "deletions": 1,
            "beforeSha256": "a" * 64,
            "afterSha256": "b" * 64,
        }
    ],
    "diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
    "diffTruncated": False,
}


class ApprovalPreviewProtocolTest(unittest.TestCase):
    """线上形状：preview 可选，类型必须正确。"""

    def test_approval_request_carries_preview(self) -> None:
        message = protocol.approval_request(
            "a1",
            "apply_patch",
            {"patch": "x"},
            risk="medium",
            session_id="s1",
            preview=PREVIEW,
        )
        self.assertEqual(message["preview"], PREVIEW)
        self.assertIs(protocol.validate_server_message(message), message)
        self.assertEqual(protocol.loads(protocol.dumps(message))["preview"], PREVIEW)

    def test_approval_request_without_preview_is_still_valid(self) -> None:
        message = protocol.approval_request("a1", "run_shell", {"command": "ls"})
        self.assertNotIn("preview", message)
        self.assertIs(protocol.validate_server_message(message), message)

    def test_approval_request_rejects_non_object_preview(self) -> None:
        message = protocol.approval_request("a1", "apply_patch", {"patch": "x"})
        message["preview"] = "not-an-object"
        with self.assertRaises(protocol.ProtocolError):
            protocol.validate_server_message(message)

    def test_pending_approval_snapshot_includes_preview(self) -> None:
        registry = ApprovalRegistry()
        registry.create("apply_patch", {"patch": "x"}, {}, preview=PREVIEW)
        pending = registry.pending()
        self.assertEqual(pending[0]["preview"], PREVIEW)


class RuntimeApprovalPreviewTest(unittest.TestCase):
    """runtime 生成的审批事件与 pending 快照都携带同一个 preview。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.events = EventHub(self.store)
        self.runtime = Runtime(
            self.store,
            self.events,
            ApprovalRegistry(),
            data_dir=self.data_dir,
            approval_timeout=5.0,
        )
        self.addCleanup(self.runtime.close)

    def _wait_for_approval(self) -> dict:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            pending = self.runtime.approvals.pending()
            if pending:
                return pending[0]
            time.sleep(0.005)
        raise AssertionError("no approval was requested")

    def _wait_for_idle(self) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not self.runtime.is_streaming("s1"):
                lock = self.runtime._session_lock("s1")
                if lock.acquire(blocking=False):
                    lock.release()
                    return
            time.sleep(0.005)
        raise AssertionError("session did not become idle")

    def test_event_and_pending_include_preview(self) -> None:
        def fake_agent(text, **kwargs):
            del text
            return kwargs["approval_handler"](
                "apply_patch", {"patch": "x"}, {"message": "confirm"}
            )

        with (
            mock.patch("daemon.runtime.run_agent", side_effect=fake_agent),
            mock.patch("daemon.runtime._approval_preview", return_value=PREVIEW),
        ):
            self.runtime.start_turn("s1", "r1", "apply")
            approval = self._wait_for_approval()
            self.assertEqual(approval["preview"], PREVIEW)
            self.runtime.approvals.resolve(
                approval["id"], protocol.APPROVAL_ALLOW_ONCE
            )
            self._wait_for_idle()

        requests = [
            event
            for event in self.events.replay("s1", 0)
            if event["name"] == protocol.EVENT_APPROVAL_REQUEST
        ]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["data"]["preview"], PREVIEW)

    def _fixture(self) -> tuple[Path, str, str]:
        root = Path(self.temp.name) / "repo"
        root.mkdir()
        target = root / "calc.py"
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        patch = (
            "--- a/calc.py\n+++ b/calc.py\n"
            "@@ -1,1 +1,1 @@\n-x = 1\n+x = 9\n"
        )
        return root, str(target), patch

    def test_preview_generated_before_approval_is_consumed_by_apply(self) -> None:
        root, target_name, patch = self._fixture()
        target = Path(target_name)
        results: list[dict] = []

        tokens: list[str] = []

        def fake_agent(text, **kwargs):
            del text
            decision = kwargs["approval_handler"](
                "apply_patch",
                {"patch": patch},
                {"data": {"needs_confirmation": True}},
            )
            if not isinstance(decision, dict):
                return "denied"
            if decision.get("decision") != protocol.APPROVAL_ALLOW_ONCE:
                return "denied"
            token = decision.get("approvalToken")
            if not isinstance(token, str) or not token:
                return "denied-without-token"
            tokens.append(token)
            with registry.approved_tool_call("apply_patch", token):
                results.append(patch_tool.apply_patch({"patch": patch}))
            return "done"

        with (
            mock.patch.object(config, "workspace_root", return_value=root),
            mock.patch("daemon.runtime.run_agent", side_effect=fake_agent),
        ):
            self.runtime.start_turn("s1", "r1", "apply", permission_mode="ask")
            approval = self._wait_for_approval()
            self.assertIn("preview", approval)
            self.assertEqual(approval["preview"]["files"][0]["path"], "calc.py")
            self.assertNotIn("approvalToken", approval["preview"])
            self.runtime.approvals.resolve(
                approval["id"], protocol.APPROVAL_ALLOW_ONCE
            )
            self._wait_for_idle()

        self.assertEqual(len(results), 1)
        self.assertIs(results[0]["ok"], True, results[0].get("message"))
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = 2\n")
        self.assertEqual(len(tokens), 1)
        events = self.events.replay("s1", 0)
        self.assertNotIn(tokens[0], str(events))
        requests = [
            event
            for event in events
            if event["name"] == protocol.EVENT_APPROVAL_REQUEST
        ]
        self.assertEqual(len(requests), 1)
        self.assertNotIn("approvalToken", requests[0]["data"]["preview"])

    def test_concurrent_change_after_approval_is_rejected(self) -> None:
        root, target_name, patch = self._fixture()
        target = Path(target_name)
        results: list[dict] = []

        def fake_agent(text, **kwargs):
            del text
            decision = kwargs["approval_handler"](
                "apply_patch",
                {"patch": patch},
                {"data": {"needs_confirmation": True}},
            )
            if not isinstance(decision, dict):
                return "denied"
            if decision.get("decision") != protocol.APPROVAL_ALLOW_ONCE:
                return "denied"
            token = decision.get("approvalToken")
            if not isinstance(token, str) or not token:
                return "denied-without-token"
            # 用户批准之后、真正写盘之前，文件被外部改动（hunk 之外）。
            target.write_text("x = 1\ny = changed\n", encoding="utf-8")
            with registry.approved_tool_call("apply_patch", token):
                results.append(patch_tool.apply_patch({"patch": patch}))
            return "done"

        with (
            mock.patch.object(config, "workspace_root", return_value=root),
            mock.patch("daemon.runtime.run_agent", side_effect=fake_agent),
        ):
            self.runtime.start_turn("s1", "r1", "apply", permission_mode="ask")
            approval = self._wait_for_approval()
            self.runtime.approvals.resolve(
                approval["id"], protocol.APPROVAL_ALLOW_ONCE
            )
            self._wait_for_idle()

        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "approval_snapshot_changed")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(
            target.read_text(encoding="utf-8"), "x = 1\ny = changed\n"
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
