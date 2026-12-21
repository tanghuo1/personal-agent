"""A3：配置面豁免按数据目录逐个判断。

布局：app_data_dir() = A，DATA_DIR = A/data，工作区 = A/data。
工作区是 A 的严格子目录，但等于 DATA_DIR 本身；因此 A/data 内的
user_rules.md、mcp.json 不能因「工作区在数据目录内」而被整体豁免。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from agent.memory import paths as memory_paths  # noqa: E402
from tools import registry  # noqa: E402


class ExemptPerDirectoryTest(unittest.TestCase):
    """A3：工作区等于其中一个数据目录时，该目录内的配置面照常敏感。"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-a3-exempt-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        # app_data_dir() = A（APPDATA/<APP_NAME>）。
        self.app_data = self.root / "appdata" / "personal-agent"
        self.data_dir = self.app_data / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        env = mock.patch.dict(
            os.environ,
            {
                "APPDATA": str(self.root / "appdata"),
                "DATA_DIR": str(self.data_dir),
                "PERMISSION_MODE": "auto",
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        root_patch = mock.patch.object(config, "PROJECT_ROOT", self.data_dir)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def test_layout_uses_real_data_dirs(self) -> None:
        self.assertEqual(config.app_data_dir().resolve(), self.app_data.resolve())
        self.assertEqual(memory_paths.data_dir().resolve(), self.data_dir.resolve())
        self.assertEqual(
            config.workspace_base().resolve(), self.data_dir.resolve()
        )

    def test_data_dir_config_files_are_sensitive_with_persist(self) -> None:
        from tools.specs import base as specs_base

        for target in ("user_rules.md", "mcp.json"):
            with self.subTest(target=target):
                self.assertEqual(
                    specs_base.write_capabilities_for_path(target),
                    frozenset({"write_workspace", "persist"}),
                )
                self.assertTrue(specs_base.is_sensitive_write_path(target))
                self.assertEqual(
                    specs_base.sensitive_write_capabilities_for_path(target),
                    frozenset({"write_workspace", "persist"}),
                )

    def test_auto_tainted_write_to_data_dir_config_files_needs_confirmation(
        self,
    ) -> None:
        spec = registry.TOOL_REGISTRY["write_file"]
        handler = registry.get_handler("write_file")
        assert handler is not None
        for target in ("user_rules.md", "mcp.json"):
            with self.subTest(target=target):
                params = {"path": target, "content": "x"}
                caps = registry.effective_capabilities(spec, params)
                self.assertEqual(
                    frozenset(caps),
                    frozenset({"write_workspace", "persist"}),
                )
                with registry.tainted_scope(True):
                    result = handler(params)
                self.assertIs(result["ok"], False, result)
                self.assertIs(result["data"].get("needs_confirmation"), True, result)
                self.assertEqual(result["data"].get("reason"), "tainted", result)
                self.assertFalse(
                    (self.data_dir / target).exists(),
                    f"数据目录配置面不应被写入：{target}",
                )


if __name__ == "__main__":
    unittest.main()
