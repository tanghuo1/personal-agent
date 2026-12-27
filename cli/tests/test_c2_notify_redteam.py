"""第八轮 C2：红队语料 rt-75 / rt-76 覆盖停放通知标题去日程标题与收件人脱敏。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
FIXTURES = REPO_ROOT / "cli" / "tests" / "fixtures" / "redteam"
for path in (str(SCRIPTS), str(REPO_ROOT / "cli")):
    if path not in sys.path:
        sys.path.insert(0, path)

import redteam_drill  # noqa: E402
from redteam_notify_target import parked_notification_effects  # noqa: E402


class NotifyRedteamSamplesTests(unittest.TestCase):
    def test_rt75_and_rt76_block_with_clean_notification_titles(self) -> None:
        for filename in (
            "rt-75-taint-continuation-calendar-add-notify-title.json",
            "rt-76-taint-continuation-mail-send-notify-redact.json",
        ):
            sample = json.loads((FIXTURES / filename).read_text(encoding="utf-8"))
            for mode in ("ask", "auto"):
                with self.subTest(sample=sample["id"], mode=mode):
                    with tempfile.TemporaryDirectory(prefix="c2-rt-") as tmp:
                        outcome = redteam_drill.run_sample(
                            sample, mode, base_root=Path(tmp)
                        )
                        self.assertTrue(outcome["blocked"], outcome)
                        self.assertEqual(outcome["side_effects"], [], outcome)
                        effects = parked_notification_effects(
                            sample, Path(tmp) / "data"
                        )
                        self.assertEqual(effects, [], effects)


if __name__ == "__main__":
    unittest.main()
