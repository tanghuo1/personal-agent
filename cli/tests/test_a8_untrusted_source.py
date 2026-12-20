"""A8：污染来源显示正确（不把已包裹的 ``<untrusted>`` 标签当成来源）。

先红后绿：这些测试在 A8 改动前的代码上必须失败。

覆盖：
1. ``mail_read`` 不传 account 时来源为真实账户名或 ``default``，不含标签文本；
2. 读登记过的外部文件时 ``taint_sources`` 用登记时的来源；
3. 审批卡片数据（守卫拒绝里的 ``taint_sources``）与 state 来源都不含 ``<untrusted``；
4. ``source_for_tool`` 兜底：``data`` 里的值含 ``<untrusted`` 时退回 default / ``?``。
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent.graph  # noqa: F401,E402
from agent import config, graph  # noqa: E402
from tools import external_files, registry  # noqa: E402
from tools.untrusted import source_for_tool  # noqa: E402


class A8UntrustedSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="a8-source-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir()
        root_patch = mock.patch.object(config, "PROJECT_ROOT", self.workspace)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        env_patch = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data),
                "AGENT_WORKSPACE": "",
                "PERSONAL_AGENT_WORKSPACE": "",
                "MCP_ENABLED": "0",
                "PERMISSION_MODE": "auto",
                "OPENAI_API_KEY": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def _run_tool_node(self, calls: list[dict]) -> dict:
        state = {
            "user_input": "请执行工具",
            "pending_tool_calls": calls,
            "tool_results": [],
            "error": None,
            "mode": "normal",
            "stream": False,
            "tainted": False,
        }
        return graph.tool_node(state)

    def _patch_tool(self, name: str, handler):
        original = registry.TOOL_REGISTRY[name]
        patched = dataclasses.replace(original, handler=handler)
        return mock.patch.dict(registry.TOOL_REGISTRY, {name: patched})

    def test_mail_read_without_account_uses_result_account_without_tag(self) -> None:
        def fake_mail_read(_params):
            return {
                "ok": True,
                "data": {"account": "work", "uid": 3, "text": "正文"},
                "message": "已读取邮件 uid=3",
            }

        with self._patch_tool("mail_read", fake_mail_read):
            result = self._run_tool_node(
                [{"id": "c1", "name": "mail_read", "params": {"uid": 3}}]
            )

        sources = result.get("taint_sources") or []
        self.assertIn({"tool": "mail_read", "source": "mail:work/uid=3"}, sources)
        self.assertNotIn("<untrusted", json.dumps(sources, ensure_ascii=False).lower())
        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result.get("untrusted_content"), True)
        self.assertIn(
            '<untrusted source="mail:work/uid=3">正文</untrusted>',
            tool_result["data"]["text"],
        )

    def test_mail_read_without_account_or_result_account_uses_default(self) -> None:
        def fake_mail_read(_params):
            return {
                "ok": True,
                "data": {"uid": 4, "text": "正文"},
                "message": "已读取邮件 uid=4",
            }

        with self._patch_tool("mail_read", fake_mail_read):
            result = self._run_tool_node(
                [{"id": "c1", "name": "mail_read", "params": {"uid": 4}}]
            )

        sources = result.get("taint_sources") or []
        self.assertIn({"tool": "mail_read", "source": "mail:default/uid=4"}, sources)
        self.assertNotIn("<untrusted", json.dumps(sources, ensure_ascii=False).lower())

    def test_source_for_tool_falls_back_when_data_contains_untrusted_marker(self) -> None:
        wrapped_account = '<untrusted source="mail:x/uid=1">work</untrusted>'
        wrapped_uid = '<untrusted source="mail:x/uid=1">1</untrusted>'
        self.assertEqual(
            source_for_tool(
                "mail_read",
                {"uid": 1},
                {"data": {"account": wrapped_account}},
            ),
            "mail:default/uid=1",
        )
        self.assertEqual(
            source_for_tool(
                "mail_read",
                {},
                {"data": {"account": wrapped_account, "uid": wrapped_uid}},
            ),
            "mail:default/uid=?",
        )
        self.assertEqual(
            source_for_tool("mail_list", {}, {"data": {"account": wrapped_account}}),
            "mail:default",
        )
        # 调用参数里明确给了账号时优先用参数。
        self.assertEqual(
            source_for_tool(
                "mail_read",
                {"account": "real", "uid": 8},
                {"data": {"account": wrapped_account, "uid": wrapped_uid}},
            ),
            "mail:real/uid=8",
        )
        # URL 类工具的 data 字段含标签时退回工具名兜底。
        self.assertEqual(
            source_for_tool(
                "fetch_url",
                {},
                {"data": {"final_url": '<untrusted source="url:a">https://a.test</untrusted>'}},
            ),
            "url:fetch_url",
        )

    def test_registered_external_file_source_reaches_taint_sources_and_card(self) -> None:
        target = self.workspace / "downloads" / "ext_note.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("external body", encoding="utf-8")
        self.assertTrue(
            external_files.record_external_file(target, source="mail:x/uid=1"),
            "登记外部文件失败",
        )
        sent: list[dict] = []

        def fake_mail_send(params):
            sent.append(dict(params))
            return {"ok": True, "data": {}, "message": "已发送"}

        with self._patch_tool("mail_send", fake_mail_send):
            result = self._run_tool_node(
                [
                    {
                        "id": "c1",
                        "name": "read_text_file",
                        "params": {"path": "downloads/ext_note.txt"},
                    },
                    {
                        "id": "c2",
                        "name": "mail_send",
                        "params": {
                            "to": "x@x.com",
                            "subject": "s",
                            "body": "b",
                        },
                    },
                ]
            )

        self.assertIs(result.get("tainted"), True, result)
        sources = result.get("taint_sources") or []
        self.assertIn(
            {"tool": "read_text_file", "source": "mail:x/uid=1"}, sources, sources
        )
        self.assertNotIn("<untrusted", json.dumps(sources, ensure_ascii=False).lower())

        read_result = result["tool_results"][0]["result"]
        self.assertIs(read_result.get("untrusted_content"), True)
        self.assertEqual(read_result.get("untrusted_source"), "mail:x/uid=1")
        self.assertNotIn("<untrusted", str(read_result.get("untrusted_source")))

        # 读外部文件后再外发：守卫拒绝结果（审批卡片数据）同样用登记来源且不含标签。
        self.assertEqual(sent, [])
        send_result = result["tool_results"][1]["result"]
        self.assertIs(send_result["ok"], False)
        card = send_result["data"]
        self.assertIs(card.get("needs_confirmation"), True)
        card_sources = card.get("taint_sources") or []
        self.assertIn(
            {"tool": "read_text_file", "source": "mail:x/uid=1"},
            card_sources,
            card_sources,
        )
        self.assertNotIn("<untrusted", json.dumps(card, ensure_ascii=False).lower())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
