"""技能包 2/3：本机排障工具测试。

全部用例只 mock 系统命令与系统接口，不真的执行 netstat / wmic / tasklist，
也不访问网络或修改注册表。
"""

from __future__ import annotations

import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from tools import triage_tools

DiskUsage = namedtuple("DiskUsage", "total used free")


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    """构造 subprocess.run 的返回值替身。"""
    return mock.Mock(
        stdout=stdout, stderr=stderr, returncode=returncode
    )


def _wmic_record(**fields) -> str:
    """拼一条 ``wmic /format:list`` 记录。"""
    return "\n".join(f"{key}={value}" for key, value in fields.items())


class TriageCase(unittest.TestCase):
    """提供按命令名分发的假命令执行器。"""

    def fake_run(self, outputs: dict[str, str]):
        """返回一个按 ``args[0]`` 取 stdout 的 subprocess.run 替身。"""

        def runner(args, **_kwargs):
            command = args[0]
            self.assertIn(command, outputs, f"未预期的命令：{args}")
            return _completed(outputs[command])

        return runner


class TriagePortTest(TriageCase):
    def test_parses_listening_pid_and_tasklist_name(self) -> None:
        netstat = (
            "  TCP    0.0.0.0:8080           0.0.0.0:0"
            "              LISTENING       4321\n"
            "  TCP    127.0.0.1:55000        0.0.0.0:0"
            "              LISTENING       999\n"
            "  TCP    [::]:8080              [::]:0"
            "                 LISTENING       4321\n"
            "  UDP    0.0.0.0:8080           *:*"
            "                                    1234\n"
        )
        tasklist = '"python.exe","4321","Console","1","12,345 K"\n'
        runner = self.fake_run({"netstat": netstat, "tasklist": tasklist})

        with mock.patch.object(triage_tools.subprocess, "run", runner):
            result = triage_tools.triage_port({"port": 8080})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertTrue(data["listening"])
        self.assertEqual(len(data["entries"]), 2)
        self.assertEqual({entry["pid"] for entry in data["entries"]}, {4321})
        for entry in data["entries"]:
            self.assertEqual(entry["name"], "python.exe")
        self.assertIn("python.exe", result["message"])

    def test_free_port_reports_not_listening(self) -> None:
        runner = self.fake_run({"netstat": "  TCP    0.0.0.0:80 0.0.0.0:0 LISTENING 4\n"})
        with mock.patch.object(triage_tools.subprocess, "run", runner):
            result = triage_tools.triage_port({"port": 8080})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["data"]["listening"])
        self.assertEqual(result["data"]["entries"], [])


class TriageProcessTest(TriageCase):
    def test_lists_two_processes_sorted_by_memory(self) -> None:
        first = _wmic_record(
            CreationDate="20261214083015.123456+480",
            KernelModeTime="10000000",
            Name="chrome.exe",
            ProcessId="100",
            UserModeTime="5000000",
            WorkingSetSize=str(200 * 1024 * 1024),
        )
        second = _wmic_record(
            CreationDate="20261214090000.000000+480",
            KernelModeTime="0",
            Name="python.exe",
            ProcessId="200",
            UserModeTime="10000000",
            WorkingSetSize=str(50 * 1024 * 1024),
        )
        runner = self.fake_run({"wmic": first + "\n\n" + second + "\n"})

        with mock.patch.object(triage_tools.subprocess, "run", runner):
            result = triage_tools.triage_process({"name": "chrome"})

        self.assertTrue(result["ok"], result)
        processes = result["data"]["processes"]
        self.assertEqual(len(processes), 1)
        self.assertEqual(processes[0]["pid"], 100)
        self.assertEqual(processes[0]["cpu"], 1.5)
        self.assertEqual(processes[0]["memory"], 200.0)
        self.assertEqual(processes[0]["created"], "2026-12-14 08:30:15")

        with mock.patch.object(triage_tools.subprocess, "run", runner):
            all_result = triage_tools.triage_process({})
        names = [row["name"] for row in all_result["data"]["processes"]]
        self.assertEqual(names, ["chrome.exe", "python.exe"])

    def test_command_failure_returns_readable_error(self) -> None:
        def runner(_args, **_kwargs):
            return _completed(stderr="'wmic' is not recognized", returncode=1)

        with mock.patch.object(triage_tools.subprocess, "run", runner):
            result = triage_tools.triage_process({})
        self.assertFalse(result["ok"])
        self.assertIn("wmic", result["message"])
        self.assertIn("执行失败", result["message"])


class TriageProxyTest(unittest.TestCase):
    def test_only_7892_is_reachable(self) -> None:
        def fake_connect(address, timeout=None):
            _host, port = address
            if port == 7892:
                return mock.MagicMock()
            raise ConnectionRefusedError("refused")

        fake_proxy = {
            "enabled": True,
            "server": "127.0.0.1:7892",
            "bypass": "",
            "error": None,
        }
        with (
            mock.patch.object(
                triage_tools.socket, "create_connection", fake_connect
            ),
            mock.patch.object(
                triage_tools, "_read_system_proxy", return_value=fake_proxy
            ),
        ):
            result = triage_tools.triage_proxy({})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        status = {item["port"]: item["open"] for item in data["ports"]}
        self.assertEqual(status, {7890: False, 7892: True, 7897: False})
        self.assertFalse(data["direct"]["open"])
        self.assertIn("直连也不通", data["advice"])


class TriageDiskTest(TriageCase):
    def test_low_space_drive_is_marked(self) -> None:
        total = 100 * 1024**3
        usage = DiskUsage(total=total, used=91 * 1024**3, free=9 * 1024**3)

        with tempfile.TemporaryDirectory(prefix="agent-triage-") as tmp:
            large = Path(tmp) / "big.log"
            large.write_bytes(b"x" * 2048)
            with (
                mock.patch.object(
                    triage_tools, "_drive_roots", return_value=["C:\\"]
                ),
                mock.patch.object(
                    triage_tools.shutil, "disk_usage", return_value=usage
                ),
                mock.patch.object(
                    triage_tools, "_default_data_dir", return_value=Path(tmp)
                ),
            ):
                result = triage_tools.triage_disk({})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(len(data["drives"]), 1)
        drive = data["drives"][0]
        self.assertEqual(drive["drive"], "C:")
        self.assertEqual(drive["free_percent"], 9.0)
        self.assertTrue(drive["low_space"])
        self.assertEqual(data["large_files"][0]["path"], str(large))
        self.assertIn("C:", result["message"])
        self.assertIn("不足", result["message"])


class TriageWindowsTest(TriageCase):
    def test_windows_sorted_by_creation_desc(self) -> None:
        older = _wmic_record(
            CreationDate="20261214080000.000000+480",
            Name="cmd.exe",
            ProcessId="10",
        )
        newer = _wmic_record(
            CreationDate="20261214100000.000000+480",
            Name="powershell.exe",
            ProcessId="20",
        )
        other = _wmic_record(
            CreationDate="20261214110000.000000+480",
            Name="chrome.exe",
            ProcessId="30",
        )
        runner = self.fake_run({"wmic": "\n\n".join((older, other, newer))})

        with mock.patch.object(triage_tools.subprocess, "run", runner):
            result = triage_tools.triage_windows({"limit": 10})

        self.assertTrue(result["ok"], result)
        processes = result["data"]["processes"]
        self.assertEqual([row["pid"] for row in processes], [20, 10])
        self.assertEqual(processes[0]["name"], "powershell.exe")
        self.assertEqual(processes[0]["created"], "2026-12-14 10:00:00")
        self.assertIn("taskkill", result["data"]["hint"])


if __name__ == "__main__":
    unittest.main()
