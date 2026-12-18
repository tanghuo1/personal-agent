"""A8：F6 提交按钮词表补全（发送 / 确认 / 保存 / send / confirm）。

先红后绿：这些测试在词表补全前的代码上必须失败。
测试直接读源码里的 ``_JS_CLICK_INSPECT`` 正则串，不 mock 守卫。
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest

from tools import _browser_policy as policy


def _submit_like_pattern() -> re.Pattern[str]:
    """从 _JS_CLICK_INSPECT 源码取出 submitLike 正则（转成 Python 可用的）。"""
    source = policy._JS_CLICK_INSPECT
    match = re.search(r"const submitLike = /(.+)/i\.test\(text\);", source)
    if match is None:
        raise AssertionError("_JS_CLICK_INSPECT 里找不到 submitLike 正则")
    return re.compile(match.group(1), re.IGNORECASE)


def _node() -> str | None:
    try:
        from tools import browser_tool

        found = browser_tool._find_node()
    except Exception:  # noqa: BLE001 - 没有 node 时退回纯正则断言
        return None
    return str(found) if found else None


class A8SubmitWordListTests(unittest.TestCase):
    def test_new_submit_words_match_submit_like(self) -> None:
        pattern = _submit_like_pattern()
        for text in ("发送", "确认", "保存", "Send", "Confirm", "发送邮件", "确认并提交"):
            with self.subTest(text=text):
                self.assertIsNotNone(pattern.search(text))

    def test_existing_words_still_match(self) -> None:
        pattern = _submit_like_pattern()
        for text in ("提交", "立即支付", "Submit", "Buy now", "Checkout"):
            with self.subTest(text=text):
                self.assertIsNotNone(pattern.search(text))

    def test_plain_browse_text_not_flagged(self) -> None:
        pattern = _submit_like_pattern()
        for text in ("下一页", "查看详情", "返回首页", "Next", "More info"):
            with self.subTest(text=text):
                self.assertIsNone(pattern.search(text))

    def test_js_inspect_returns_needs_human_for_new_words(self) -> None:
        node = _node()
        if node is None:
            self.skipTest("本机没有可用的 Node，跳过 JS 层断言")
        for text in ("发送", "确认", "保存", "Send", "Confirm"):
            with self.subTest(text=text):
                script = (
                    "const element = {tagName: 'BUTTON', type: 'button', "
                    "innerText: " + json.dumps(text) + ", textContent: '', value: '', "
                    "form: null, closest: () => null, getAttribute: () => ''};\n"
                    "globalThis.document = { querySelector: () => element };\n"
                    "const res = " + (policy._JS_CLICK_INSPECT % json.dumps("#submit-btn")) + ";\n"
                    "process.stdout.write(JSON.stringify(res));\n"
                )
                proc = subprocess.run(
                    [node, "-e", script], capture_output=True, text=True,
                    encoding="utf-8", timeout=60
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertIs(payload.get("needsHuman"), True)
                self.assertEqual(payload.get("reason"), "submit_like_text")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
