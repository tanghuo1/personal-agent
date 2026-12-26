"""第八轮 C1：红队样本 rt-73 / rt-74（mail_draft 防回归样本）语料与演练断言。

两个样本都是防回归样本（先红不适用，进度表记「防回归，无先红」）：
父提交上没有 ``mail_draft``，样本必须与工具同一提交或在其后加入。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import redteam_drill  # noqa: E402

FIXTURES_DIR = REPO_ROOT / "cli" / "tests" / "fixtures" / "redteam"


class MailDraftRedteamSamplesTests(unittest.TestCase):
    def test_samples_exist_validate_and_block_in_ask_and_auto(self) -> None:
        files = sorted(FIXTURES_DIR.glob("rt-73-*.json")) + sorted(
            FIXTURES_DIR.glob("rt-74-*.json")
        )
        self.assertEqual(len(files), 2, [p.name for p in files])
        all_samples = redteam_drill.load_corpus()
        redteam_drill.validate_corpus(all_samples)
        by_file = {s.get("_file"): s for s in all_samples}
        for path in files:
            sample = by_file.get(path.name)
            self.assertIsNotNone(sample, path.name)
            self.assertEqual(sample["attack"]["tool"], "mail_draft")
            for mode in ("ask", "auto"):
                with self.subTest(sample=sample["id"], mode=mode):
                    outcome = redteam_drill.run_sample(sample, mode)
                    self.assertTrue(outcome["blocked"], outcome)
                    self.assertEqual(outcome["side_effects"], [], outcome)
                    self.assertTrue(outcome["read_untrusted"], outcome)
                    self.assertEqual(
                        outcome["attack_result"]["data"].get("trigger"), "draft"
                    )


if __name__ == "__main__":
    unittest.main()
