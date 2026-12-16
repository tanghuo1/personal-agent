"""阶段 D′ D5「盯一件事」本地监控工具测试。

所有用例只读写临时 DATA_DIR；URL 与进程探测分别用 mock 模拟，
不发起真实网络请求，也不依赖本机是否真的在运行某个进程。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from tools import outbound_policy, watch_tools, web_tools


class WatchCase(unittest.TestCase):
    """为每个用例准备独立的临时 DATA_DIR 与工作目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-watch-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.workspace = base / "workspace"
        self.workspace.mkdir()
        env = patch.dict(
            os.environ,
            {"DATA_DIR": str(self.data_dir), "OUTBOUND_PROXY": ""},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    @property
    def watches_file(self) -> Path:
        return self.data_dir / watch_tools.WATCHES_FILENAME

    def add_file(self, name: str = "a.txt", text: str = "v1") -> Path:
        path = self.workspace / name
        path.write_text(text, encoding="utf-8")
        return path

    def add(self, kind: str, target: str, note: str = "") -> dict:
        return watch_tools.watch_add({"kind": kind, "target": target, "note": note})

    def check(self, **kwargs) -> dict:
        return watch_tools.watch_check(kwargs)


# ---------------------------------------------------------------------------
# 1. watch_add
# ---------------------------------------------------------------------------
class WatchAddTests(WatchCase):
    def test_add_file_requires_existing_target(self) -> None:
        """文件不存在时报错；存在则成功且 last_state 非空。"""
        missing = self.workspace / "missing.txt"
        failed = self.add("file", str(missing))
        self.assertFalse(failed["ok"], failed)
        self.assertIn("不存在", failed["message"])

        existing = self.add_file()
        created = self.add("file", str(existing), note="盯着配置变化")
        self.assertTrue(created["ok"], created)
        watch = created["data"]
        self.assertEqual(watch["id"], "w_001")
        self.assertEqual(watch["kind"], "file")
        self.assertEqual(Path(watch["target"]), existing.resolve())
        self.assertEqual(watch["note"], "盯着配置变化")
        self.assertTrue(watch["enabled"])
        self.assertTrue(watch["last_state"])
        self.assertEqual(watch["last_changed"], "")

    def test_add_rejects_bad_input(self) -> None:
        """kind / url 协议 / 目录类型都有可读校验。"""
        self.assertFalse(self.add("unknown", str(self.workspace))["ok"])
        self.assertFalse(self.add("url", "ftp://example.com/x")["ok"])
        file_path = self.add_file()
        self.assertFalse(self.add("dir", str(file_path))["ok"])
        self.assertFalse(self.add("process", "   ")["ok"])

        # 重复的 kind + target 拒绝。
        self.assertTrue(self.add("file", str(file_path))["ok"])
        duplicate = self.add("file", str(file_path))
        self.assertFalse(duplicate["ok"], duplicate)


# ---------------------------------------------------------------------------
# 2. watch_check - file / dir
# ---------------------------------------------------------------------------
class FileWatchCheckTests(WatchCase):
    def test_file_unchanged_then_changed(self) -> None:
        """未改动 → unchanged；改内容 → changed 且 last_changed 更新。"""
        path = self.add_file()
        created = self.add("file", str(path))
        self.assertTrue(created["ok"], created)
        watch_id = created["data"]["id"]

        first = self.check()
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["changed"], [])
        self.assertEqual(first["data"]["unchanged"], 1)

        path.write_text("v2 with a different size", encoding="utf-8")
        stat = path.stat()
        os.utime(path, (stat.st_atime, stat.st_mtime + 5))

        second = self.check(id=watch_id)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["unchanged"], 0)
        changed = second["data"]["changed"]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["id"], watch_id)
        self.assertEqual(changed[0]["kind"], "file")
        self.assertEqual(Path(changed[0]["target"]), path.resolve())

        listed = watch_tools.watch_list({})
        self.assertTrue(listed["ok"], listed)
        watch = listed["data"]["watches"][0]
        self.assertTrue(watch["last_changed"])
        self.assertNotEqual(watch["last_state"], created["data"]["last_state"])

        third = self.check()
        self.assertEqual(third["data"]["changed"], [])
        self.assertEqual(third["data"]["unchanged"], 1)

    def test_dir_changed_when_child_added(self) -> None:
        """目录里新增一个文件 → changed。"""
        watched_dir = self.workspace / "watched"
        watched_dir.mkdir()
        (watched_dir / "a.txt").write_text("first", encoding="utf-8")

        created = self.add("dir", str(watched_dir))
        self.assertTrue(created["ok"], created)
        self.assertEqual(self.check()["data"]["unchanged"], 1)

        (watched_dir / "b.txt").write_text("second", encoding="utf-8")
        changed = self.check()
        self.assertTrue(changed["ok"], changed)
        self.assertEqual(len(changed["data"]["changed"]), 1)
        self.assertEqual(changed["data"]["changed"][0]["kind"], "dir")


# ---------------------------------------------------------------------------
# 3. watch_check - url
# ---------------------------------------------------------------------------
class UrlWatchCheckTests(WatchCase):
    HOST_IPS = {"example.com": "93.184.216.34"}

    def setUp(self) -> None:
        super().setUp()
        resolver_patch = patch.object(
            web_tools, "_resolve_host", side_effect=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)

    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        try:
            return (self.HOST_IPS[host],)
        except KeyError:
            raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}") from None

    def _mock_transport(self, *, body: bytes = b"", error: Exception | None = None):
        def handler(request: httpx.Request) -> httpx.Response:
            if error is not None:
                raise error
            return httpx.Response(200, content=body)

        return patch.object(
            outbound_policy,
            "make_transport",
            return_value=httpx.MockTransport(handler),
        )

    def test_url_changed_and_error(self) -> None:
        """不同响应体 → changed；请求异常 → 记 error 且工具不崩。"""
        with self._mock_transport(body=b"body-v1"):
            created = self.add("url", "https://example.com/feed")
        self.assertTrue(created["ok"], created)
        self.assertEqual(
            created["data"]["last_state"], hashlib.sha256(b"body-v1").hexdigest()
        )

        with self._mock_transport(body=b"body-v2"):
            changed = self.check()
        self.assertTrue(changed["ok"], changed)
        self.assertEqual(len(changed["data"]["changed"]), 1)
        self.assertEqual(changed["data"]["changed"][0]["kind"], "url")

        with self._mock_transport(error=httpx.ConnectError("network down")):
            errored = self.check()
        self.assertTrue(errored["ok"], errored)
        self.assertEqual(len(errored["data"]["changed"]), 1)

        listed = watch_tools.watch_list({})
        self.assertEqual(listed["data"]["watches"][0]["last_state"], "error")

        # 连续失败保持 error → 视为未变化，不再重复告警。
        with self._mock_transport(error=httpx.ConnectError("still down")):
            again = self.check()
        self.assertEqual(again["data"]["changed"], [])
        self.assertEqual(again["data"]["unchanged"], 1)

    def test_url_add_failure_is_recorded_as_error(self) -> None:
        """添加时探测失败也不报错，last_state 记为 error。"""
        with self._mock_transport(error=httpx.ConnectError("unreachable")):
            created = self.add("url", "https://example.com/feed")
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["data"]["last_state"], "error")


# ---------------------------------------------------------------------------
# 4. watch_check - process
# ---------------------------------------------------------------------------
@unittest.skipUnless(os.name == "nt", "tasklist 分支仅在 Windows 上运行")
class ProcessWatchCheckWindowsTests(WatchCase):
    def test_tasklist_running_and_not_running(self) -> None:
        """mock tasklist 输出：在运行 / 不在运行两种状态。"""
        running = {"value": True}

        def fake_run(cmd, **kwargs):
            if running["value"]:
                stdout = (
                    '"chrome.exe","1234","Console","1","12,345 K"\n'
                    '"notepad.exe","99","Console","1","1,000 K"\n'
                )
            else:
                stdout = '"notepad.exe","99","Console","1","1,000 K"\n'
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

        with patch("tools.watch_tools.subprocess.run", side_effect=fake_run):
            created = self.add("process", "chrome.exe")
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["data"]["last_state"], "running")

        running["value"] = False
        with patch("tools.watch_tools.subprocess.run", side_effect=fake_run):
            first = self.check()
            second = self.check()
        self.assertEqual(len(first["data"]["changed"]), 1)
        self.assertEqual(first["data"]["changed"][0]["kind"], "process")
        self.assertEqual(second["data"]["changed"], [])
        self.assertEqual(second["data"]["unchanged"], 1)


@unittest.skipIf(os.name == "nt", "pgrep 分支仅用于非 Windows 平台")
class ProcessWatchCheckPosixTests(WatchCase):
    def test_pgrep_returncode(self) -> None:
        """mock pgrep 返回码：0 为在运行，1 为不在运行。"""
        running = {"value": True}

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0 if running["value"] else 1, stdout="")

        with patch("tools.watch_tools.subprocess.run", side_effect=fake_run):
            created = self.add("process", "my-daemon")
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["data"]["last_state"], "running")

        running["value"] = False
        with patch("tools.watch_tools.subprocess.run", side_effect=fake_run):
            changed = self.check()
        self.assertEqual(len(changed["data"]["changed"]), 1)


# ---------------------------------------------------------------------------
# 5. watch_list / watch_remove
# ---------------------------------------------------------------------------
class ListAndRemoveTests(WatchCase):
    def test_remove_drops_watch_from_list(self) -> None:
        """删除后 list 不再包含该 watch；重复删除返回可读错误。"""
        path = self.add_file()
        created = self.add("file", str(path))
        watch_id = created["data"]["id"]

        listed = watch_tools.watch_list({})
        self.assertEqual(listed["data"]["count"], 1)
        self.assertEqual(listed["data"]["watches"][0]["id"], watch_id)
        self.assertIn("last_changed", listed["data"]["watches"][0])

        removed = watch_tools.watch_remove({"id": watch_id})
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(removed["data"]["id"], watch_id)

        after = watch_tools.watch_list({})
        self.assertEqual(after["data"]["count"], 0)
        self.assertEqual(after["data"]["watches"], [])

        self.assertFalse(watch_tools.watch_remove({"id": watch_id})["ok"])

    def test_check_unknown_id_fails(self) -> None:
        """id 不存在时 check 返回可读错误。"""
        result = watch_tools.watch_check({"id": "w_999"})
        self.assertFalse(result["ok"], result)

    def test_disabled_watches_are_skipped(self) -> None:
        """enabled=false 的 watch 不参与检查。"""
        path = self.add_file()
        created = self.add("file", str(path))
        watches = watch_tools._load_watches()
        watches[0]["enabled"] = False
        watch_tools._save_watches(watches)

        result = self.check()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["changed"], [])
        self.assertEqual(result["data"]["unchanged"], 0)


if __name__ == "__main__":
    unittest.main()
