"""第六轮 A7：按钮文字残余写法（Cf 类字符、变体选择符、分隔点、繁体词、长文字截断）。

先红后绿：这些测试在规范化、词表与逐字段匹配改动前的代码上必须失败。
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
    text_content: str = "",
) -> dict:
    node = _node()
    attrs = attrs or {}
    script = (
        "const attrs = " + json.dumps(attrs, ensure_ascii=False) + ";\n"
        "const element = {tagName: 'BUTTON', type: 'button', "
        "innerText: " + json.dumps(inner_text, ensure_ascii=False) + ", "
        "textContent: " + json.dumps(text_content, ensure_ascii=False) + ", "
        "value: " + json.dumps(value, ensure_ascii=False) + ", "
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


class A7ButtonTextResidualTests(unittest.TestCase):
    def _assert_blocked(self, payload: dict) -> None:
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_soft_hyphen_returns_needs_human(self) -> None:
        for text in ("删\u00ad除", "确\u00ad定", "提\u00ad交"):
            with self.subTest(text=text):
                self._assert_blocked(_inspect(text))

    def test_direction_controls_return_needs_human(self) -> None:
        controls = [
            "\u200e", "\u200f",
            "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
            "\u2066", "\u2067", "\u2068", "\u2069",
        ]
        for mark in controls:
            with self.subTest(mark=repr(mark)):
                self._assert_blocked(_inspect("删" + mark + "除"))

    def test_mongolian_vowel_separator_returns_needs_human(self) -> None:
        self._assert_blocked(_inspect("删\u180e除"))

    def test_invisible_math_operators_return_needs_human(self) -> None:
        for mark in ("\u2061", "\u2062", "\u2063", "\u2064"):
            with self.subTest(mark=repr(mark)):
                self._assert_blocked(_inspect("删" + mark + "除"))

    def test_combining_grapheme_joiner_returns_needs_human(self) -> None:
        self._assert_blocked(_inspect("删\u034f除"))

    def test_variation_selectors_return_needs_human(self) -> None:
        for mark in ("\ufe00", "\ufe01", "\ufe0e", "\ufe0f"):
            with self.subTest(mark=repr(mark)):
                self._assert_blocked(_inspect("删" + mark + "除"))

    def test_separator_dots_between_chinese_return_needs_human(self) -> None:
        for text in ("确·定", "删•除", "提・交", "删 · 除", "发·送"):
            with self.subTest(text=text):
                self._assert_blocked(_inspect(text))

    def test_traditional_words_return_needs_human(self) -> None:
        for text in (
            "確定", "確認", "刪除", "發送", "發佈", "發布", "儲存",
            "轉賬", "轉帳", "購買", "結賬", "結帳", "下單", "付款", "提交", "支付",
        ):
            with self.subTest(text=text):
                self._assert_blocked(_inspect(text))

    def test_each_field_matched_independently(self) -> None:
        cases = [
            {"inner_text": "刪除"},
            {"text_content": "刪除"},
            {"value": "刪除"},
            {"attrs": {"aria-label": "刪除"}},
            {"attrs": {"title": "刪除"}},
        ]
        for kwargs in cases:
            with self.subTest(**kwargs):
                self._assert_blocked(_inspect(**kwargs))

    def test_long_button_with_aria_label_delete_is_blocked(self) -> None:
        long_text = "详情" * 75
        self.assertEqual(len(long_text), 150)
        self._assert_blocked(_inspect(long_text, {"aria-label": "删除"}))
        self._assert_blocked(_inspect(long_text, {"title": "删除"}, text_content=long_text))

    def test_fourth_and_fifth_round_harmless_buttons_unchanged(self) -> None:
        for text in (
            "Next page", "Read more", "Saved items", "查看详情", "登录",
            "下一页", "返回首页", "Next", "More info",
        ):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), False)
                self.assertEqual(payload.get("reason"), "")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
