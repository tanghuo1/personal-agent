"""A7：提交按钮词表补全（save/确定/发布/删除/转账/delete/publish/transfer）与 NFKC 规范化。

先红后绿：这些测试在词表与 NFKC 规范化改动前的代码上必须失败。
测试直接执行源码里的 ``_JS_CLICK_INSPECT``（Node 子进程），不 mock 守卫。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from tools import _browser_policy as policy


def _node() -> str | None:
    candidate = shutil.which("node")
    if candidate:
        return candidate
    try:
        from tools import browser_tool

        found = browser_tool._find_node()
    except Exception:  # noqa: BLE001 - 没有 node 时跳过 JS 层断言
        return None
    return str(found) if found else None


def _inspect(button_text: str) -> dict:
    node = _node()
    if node is None:
        raise unittest.SkipTest("本机没有可用的 Node，跳过 JS 层断言")
    script = (
        "const element = {tagName: 'BUTTON', type: 'button', "
        "innerText: " + json.dumps(button_text, ensure_ascii=False) + ", "
        "textContent: '', value: '', form: null, "
        "closest: () => null, getAttribute: () => ''};\n"
        "globalThis.document = { querySelector: () => element };\n"
        "const res = " + (policy._JS_CLICK_INSPECT % json.dumps("#submit-btn")) + ";\n"
        "process.stdout.write(JSON.stringify(res));\n"
    )
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class A7SubmitWordListTests(unittest.TestCase):
    def test_new_words_return_needs_human(self) -> None:
        for text in (
            "保存",
            "保存更改",
            "确定",
            "发布",
            "删除",
            "转账",
            "Save",
            "Save changes",
            "DELETE",
            "Delete account",
            "Publish",
            "Publish now",
            "Transfer",
            "Transfer funds",
        ):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), True)
                self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_fullwidth_forms_return_needs_human(self) -> None:
        for text in (
            "Ｓｅｎｄ",
            "Ｓｕｂｍｉｔ",
            "Ｓａｖｅ",
            "Ｃｏｎｆｉｒｍ",
            "Ｄｅｌｅｔｅ",
            "Ｐｕｂｌｉｓｈ",
            "Ｔｒａｎｓｆｅｒ",
            "发送",
        ):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), True)
                self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_existing_words_still_return_needs_human(self) -> None:
        for text in ("发送", "确认", "提交", "立即支付", "Send", "Confirm", "Submit", "Checkout"):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), True)
                self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_harmless_buttons_not_flagged(self) -> None:
        for text in ("Next page", "Read more", "Saved items", "查看详情", "登录"):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), False)
                self.assertEqual(payload.get("reason"), "")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
