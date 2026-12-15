"""M9 早报成文测试：模型版 narrative / top_actions，异常与超时退回模板。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent import memory
from tools import briefing_tools, calendar_tools


MESSAGES = [
    {"role": "system", "content": "system"},
    {"role": "user", "content": "user"},
]


class BriefingNarrativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-briefing-narrative-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self._tmp.name,
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        memory.save_todos(
            [
                {
                    "id": "todo_001",
                    "text": "写周报",
                    "created_at": "2026-12-01T08:00:00",
                    "status": "pending",
                }
            ]
        )
        calendar_tools.calendar_add(
            {"title": "项目周会", "start": "2026-12-15T09:00"}
        )
        mail_patcher = patch(
            "tools.briefing_tools.mail_list",
            return_value={
                "ok": True,
                "data": {"account": "test", "count": 0, "messages": []},
                "message": "ok",
            },
        )
        mail_patcher.start()
        self.addCleanup(mail_patcher.stop)

    def _briefing(self) -> dict:
        result = briefing_tools.daily_briefing({"date": "2026-12-15"})
        self.assertTrue(result["ok"], result)
        return result["data"]

    def test_model_paragraph_is_used_as_narrative_and_actions(self) -> None:
        paragraph = (
            "今天是 12 月 15 日，你有一项待办和一项目程，"
            "建议先完成周报再准备上午的会议。\n"
            "今天最该做的：\n"
            "- 写周报\n"
            "- 准备项目周会"
        )
        chat = MagicMock(return_value=SimpleNamespace(content=paragraph))
        with patch("agent.llm.chat", chat):
            data = self._briefing()

        self.assertEqual(data["narrative"], paragraph)
        actions = data["top_actions"]
        self.assertTrue(1 <= len(actions) <= 3, actions)
        self.assertIn("写周报", actions)
        # 模型调用走 agent.llm.chat 且带 20 秒超时。
        chat.assert_called_once()
        self.assertEqual(chat.call_args.kwargs.get("timeout"), 20.0)
        # text 仍保留模板版。
        self.assertIn("待办（1 件）", data["text"])

    def test_model_json_output_is_parsed(self) -> None:
        payload = {
            "narrative": "今天先把周报写完，再准备下午的项目周会。",
            "top_actions": ["写周报", "准备项目周会"],
        }
        with patch(
            "agent.llm.chat",
            return_value=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
        ):
            data = self._briefing()
        self.assertEqual(data["narrative"], payload["narrative"])
        self.assertEqual(data["top_actions"], payload["top_actions"])

    def test_chat_exception_falls_back_to_template(self) -> None:
        with patch("agent.llm.chat", side_effect=RuntimeError("gateway down")):
            data = self._briefing()
        self.assertEqual(data["narrative"], data["text"])
        self.assertTrue(1 <= len(data["top_actions"]) <= 3)
        self.assertIn("写周报", data["top_actions"])

    def test_chat_timeout_falls_back_to_template(self) -> None:
        def slow_chat(*args, **kwargs):
            time.sleep(0.5)
            return SimpleNamespace(content="太晚了")

        with patch("agent.llm.chat", side_effect=slow_chat), patch.object(
            briefing_tools, "BRIEFING_LLM_TIMEOUT", 0.05
        ):
            data = self._briefing()
        self.assertEqual(data["narrative"], data["text"])
        self.assertTrue(1 <= len(data["top_actions"]) <= 3)


if __name__ == "__main__":
    unittest.main()
