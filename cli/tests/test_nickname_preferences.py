"""称呼偏好：正例写入、命令句不误写，并在回复里给出确认。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from agent import graph
from agent.memory import load_history, load_preferences, save_preferences


class NicknameExtractionTests(unittest.TestCase):
    def test_explicit_nickname_phrases_are_recognized(self) -> None:
        cases = (
            ("我叫唐立彤", "唐立彤"),
            ("以后叫我老大", "老大"),
            ("我的名字叫小美", "小美"),
            ("你可以叫我阿玛", "阿玛"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                nickname, explicit = graph._extract_nickname(text)
                self.assertEqual(nickname, expected)
                self.assertTrue(explicit)

    def test_command_phrases_are_not_nicknames(self) -> None:
        cases = (
            "我叫你把这个文件读一下",
            "我叫你帮我看看",
            "我叫你把门关上",
            "你叫我别生气",
            "我叫读一下这个文件",
            "我叫打开这个文件",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(graph._extract_nickname(text), ("", False))


class NicknamePreferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-nickname-")
        self.addCleanup(self.temp.cleanup)
        environment = mock.patch.dict(os.environ, {"DATA_DIR": self.temp.name})
        environment.start()
        self.addCleanup(environment.stop)

    def test_repro_command_sentence_does_not_overwrite_name(self) -> None:
        """复现：发「我叫你把这个文件读一下」不得改写已有称呼。"""
        save_preferences({"name": "已有称呼"})
        updated = graph._maybe_update_preferences("我叫你把这个文件读一下")
        self.assertIsNone(updated)
        self.assertEqual(load_preferences()["name"], "已有称呼")

    def test_explicit_nickname_is_persisted(self) -> None:
        self.assertEqual(graph._maybe_update_preferences("我叫唐立彤"), "唐立彤")
        self.assertEqual(load_preferences()["name"], "唐立彤")

    def test_reply_node_confirms_nickname_change(self) -> None:
        result = graph.reply_node(
            {
                "user_input": "我叫唐立彤",
                "reply": "好的。",
                "persist_history": True,
            }
        )
        expected = "好的。\n以后我就叫你唐立彤了。"
        self.assertEqual(result["reply"], expected)
        entries = load_history(limit=10)
        self.assertEqual(entries[-1]["role"], "assistant")
        self.assertEqual(entries[-1]["content"], expected)

    def test_reply_node_adds_no_confirmation_without_nickname(self) -> None:
        result = graph.reply_node(
            {
                "user_input": "你好",
                "reply": "你好。",
                "persist_history": True,
            }
        )
        self.assertEqual(result["reply"], "你好。")


if __name__ == "__main__":
    unittest.main()
