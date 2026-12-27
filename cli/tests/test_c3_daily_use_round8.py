"""第八轮 C3：docs/DAILY-USE.md 覆盖 mail_draft、一致性白名单、首次冲突与通知直达。"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DAILY_USE = REPO_ROOT / "docs" / "DAILY-USE.md"


class DailyUseRound8DocTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = DAILY_USE.read_text(encoding="utf-8")

    def test_mail_draft_section(self) -> None:
        self.assertIn("让助手起草", self.text)
        self.assertIn("助手起草", self.text)
        self.assertIn("先别发", self.text)
        self.assertIn("保存到 replies/", self.text)
        self.assertIn("5", self.text)
        self.assertIn("20", self.text)
        self.assertIn("mail_draft", self.text)

    def test_consistency_whitelist_and_html_incomplete(self) -> None:
        self.assertIn("一致性白名单", self.text)
        self.assertIn("简单纯文字", self.text)
        self.assertIn("htmlAnalysisIncomplete", self.text)
        self.assertIn("分析未完成", self.text)

    def test_conflict_only_first_occurrence(self) -> None:
        self.assertIn("首次发生", self.text)
        self.assertIn("BY", self.text)

    def test_notification_direct_jump(self) -> None:
        self.assertIn("通知直达", self.text)
        self.assertIn("高亮 3 秒", self.text)
        self.assertIn("该事项已处理", self.text)

    def test_daily_verdict_includes_draft_chain_and_reject_list_kept(self) -> None:
        self.assertIn("起草 → 待批准 → 改完再批 → 发送", self.text)
        self.assertIn("## 什么情况一定点拒绝", self.text)


if __name__ == "__main__":
    unittest.main()
