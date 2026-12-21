"""第五轮 A7：按钮文字的写法变形（中文字间空格、零宽字符、aria-label/title 合并）。

先红后绿：这些测试在规范化与合并文本改动前的代码上必须失败。
测试直接执行源码里的 ``_JS_CLICK_INSPECT``（Node 子进程），不 mock 守卫。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from tools import _browser_policy as policy


def _node() -> str:
    candidate = shutil.which("node")
    if candidate:
        return candidate
    try:
        from tools import browser_tool

        found = browser_tool._find_node()
    except Exception:  # noqa: BLE001
        found = None
    if not found:
        raise AssertionError("本机没有可用的 Node，无法运行 A7 浏览器点击拦截测试")
    return str(found)


def _inspect(
    inner_text: str = "",
    attrs: dict[str, str] | None = None,
    value: str = "",
) -> dict:
    node = _node()
    attrs = attrs or {}
    script = (
        "const attrs = " + json.dumps(attrs, ensure_ascii=False) + ";\n"
        "const element = {tagName: 'BUTTON', type: 'button', "
        "innerText: " + json.dumps(inner_text, ensure_ascii=False) + ", "
        "textContent: '', value: " + json.dumps(value, ensure_ascii=False) + ", "
        "form: null, closest: () => null, "
        "getAttribute: (name) => (name in attrs ? attrs[name] : '')};\n"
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


class A7ButtonTextVariantTests(unittest.TestCase):
    def test_spaced_chinese_words_return_needs_human(self) -> None:
        for text in ("确 定", "提 交", "删\u3000除", "删\u200b除", "删\u200c除", "删\u200d除", "删\u2060除", "删\ufeff除"):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), True)
                self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_icon_button_aria_label_returns_needs_human(self) -> None:
        payload = _inspect("×", {"aria-label": "删除"})
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_icon_button_title_returns_needs_human(self) -> None:
        payload = _inspect("×", {"title": "删 除"})
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_value_returns_needs_human(self) -> None:
        payload = _inspect("", value="提交")
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_english_spacing_preserved(self) -> None:
        payload = _inspect("Pay now")
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_fourth_round_harmless_buttons_unchanged(self) -> None:
        for text in ("Next page", "Read more", "Saved items", "查看详情", "登录"):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), False)
                self.assertEqual(payload.get("reason"), "")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
