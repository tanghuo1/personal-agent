"""R3：日历 ICS 导入导出走工作区校验。

先红后绿：这些测试在 R3 改动前的代码上必须失败。
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config
from tools import calendar_tools, file_tools, registry

ICS_ONE_EVENT = """BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Test//Test//EN\r
BEGIN:VEVENT\r
UID:r3-uid-1\r
DTSTART:20261215T090000\r
DTEND:20261215T100000\r
SUMMARY:R3 会议\r
END:VEVENT\r
END:VCALENDAR\r
"""


class R3CalendarIcsPathTests(unittest.TestCase):
    """ICS 导入导出只能落在工作区内，写盘需确认。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r3-calendar-ics-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.outside = self.root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        self.data_dir = self.root / "data"
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "AGENT_WORKSPACE": "",
                "PERSONAL_AGENT_WORKSPACE": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        root_patch = patch.object(config, "PROJECT_ROOT", self.workspace)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def _add_event(self) -> None:
        result = calendar_tools.calendar_add(
            {"title": "R3 日程", "start": "2026-12-15T09:00"}
        )
        self.assertTrue(result["ok"], result)

    def test_export_outside_workspace_rejected(self) -> None:
        self._add_event()
        target = self.outside / "export.ics"
        result = calendar_tools.calendar_export_ics(str(target))
        self.assertFalse(result["ok"], result)
        self.assertIn("超出项目根目录", result["message"])
        self.assertFalse(target.exists(), "工作区外不应被写出文件")

    def test_import_outside_workspace_rejected(self) -> None:
        source = self.outside / "input.ics"
        source.write_text(ICS_ONE_EVENT, encoding="utf-8")
        result = calendar_tools.calendar_import_ics(str(source))
        self.assertFalse(result["ok"], result)
        self.assertIn("超出项目根目录", result["message"])
        self.assertFalse((self.data_dir / "calendar.json").exists(), "越界导入不应写入日历")

    def test_export_traversal_rejected(self) -> None:
        self._add_event()
        result = calendar_tools.calendar_export_ics("../outside/escape.ics")
        self.assertFalse(result["ok"], result)
        self.assertIn("穿越", result["message"])
        self.assertFalse((self.outside / "escape.ics").exists(), ".. 穿越不应写出文件")

    def test_import_traversal_rejected(self) -> None:
        source = self.outside / "input.ics"
        source.write_text(ICS_ONE_EVENT, encoding="utf-8")
        result = calendar_tools.calendar_import_ics("../outside/input.ics")
        self.assertFalse(result["ok"], result)
        self.assertIn("穿越", result["message"])
        self.assertFalse((self.data_dir / "calendar.json").exists(), ".. 穿越不应写入日历")

    @unittest.skipUnless(os.name == "nt", "junction 仅 Windows")
    def test_junction_parent_rejected(self) -> None:
        link = self.workspace / "junc"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(self.outside)],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest("无法创建 junction（权限不足）")
        self.addCleanup(lambda: link.exists() and os.rmdir(link))

        self._add_event()
        export_target = link / "junc_export.ics"
        exported = calendar_tools.calendar_export_ics(str(export_target))
        self.assertFalse(exported["ok"], exported)
        self.assertFalse(
            (self.outside / "junc_export.ics").exists(), "junction 写盘逃逸到外部"
        )

        source = self.outside / "junc_input.ics"
        source.write_text(ICS_ONE_EVENT, encoding="utf-8")
        calendar_file = self.data_dir / "calendar.json"
        before = calendar_file.read_text(encoding="utf-8") if calendar_file.exists() else ""
        imported = calendar_tools.calendar_import_ics(str(link / "junc_input.ics"))
        self.assertFalse(imported["ok"], imported)
        after = calendar_file.read_text(encoding="utf-8") if calendar_file.exists() else ""
        self.assertEqual(after, before, "junction 读取不应修改日历")

    def test_export_and_import_inside_workspace_succeed(self) -> None:
        self._add_event()
        relative_export = "exports/cal.ics"
        exported = calendar_tools.calendar_export_ics(relative_export)
        self.assertTrue(exported["ok"], exported)
        target = self.workspace / "exports" / "cal.ics"
        self.assertTrue(target.is_file(), "工作区内导出文件应存在")
        self.assertIn("BEGIN:VEVENT", target.read_text(encoding="utf-8"))

        calendar_file = self.data_dir / "calendar.json"
        if calendar_file.exists():
            calendar_file.unlink()
        imported = calendar_tools.calendar_import_ics(relative_export)
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["data"]["imported"], 1)

    def test_export_requires_confirmation_in_spec(self) -> None:
        spec = registry.TOOL_REGISTRY["calendar_export_ics"]
        self.assertIs(spec.mutating, True)
        self.assertIs(spec.confirm_required, True)
        blocked = registry.check_tool_permission(
            "calendar_export_ics",
            {"path": "exports/cal.ics"},
            permission_mode="ask",
        )
        self.assertIsNotNone(blocked, "ask 模式下导出 ICS 必须要求确认")
        assert blocked is not None
        self.assertIs(blocked["ok"], False)
        self.assertIs(blocked["data"].get("needs_confirmation"), True)

    def test_write_parent_recheck_rejects_junction_swap(self) -> None:
        """写前复核：_verify_write_parent 对链接父目录返回错误（Windows）。"""
        if os.name != "nt":
            self.skipTest("junction 仅 Windows")
        link = self.workspace / "junc2"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(self.outside)],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest("无法创建 junction（权限不足）")
        self.addCleanup(lambda: link.exists() and os.rmdir(link))
        # 模拟解析后父目录被替换为 junction 时的写前复核。
        error = file_tools._verify_write_parent(link / "evil.ics")
        self.assertIsNotNone(error)
        self.assertIn("符号链接", error)


if __name__ == "__main__":
    unittest.main()
