"""第七轮 A6：不可见字符唯一表（规则实体与按钮文字共用同一份表）。"""

from __future__ import annotations

import re
import unittest

from tools import _browser_policy as policy
from tools import invisible_chars


class InvisibleCharsTableTests(unittest.TestCase):
    def test_python_table_strips_cf_and_extra_chars(self) -> None:
        marks = (
            "\u200b", "\u200d", "\ufeff", "\u202e",
            "\u034f", "\u180e", "\ufe00", "\ufe0f",
            "\u115f", "\u1160", "\u3164", "\uffa0",
        )
        for mark in marks:
            with self.subTest(mark=repr(mark)):
                self.assertTrue(invisible_chars.is_invisible_char(mark))
                self.assertEqual(
                    invisible_chars.strip_invisible("删" + mark + "除"), "删除"
                )
        for ch in ("a", "删", ".", "@", " "):
            with self.subTest(ch=repr(ch)):
                self.assertFalse(invisible_chars.is_invisible_char(ch))
        self.assertEqual(invisible_chars.strip_invisible("evil͏.com"), "evil.com")

    def test_js_click_inspect_uses_python_table(self) -> None:
        source = policy._JS_CLICK_INSPECT
        # 模板仍只能有一个 %（即 %s 的 %），不能出现其他 %。
        self.assertEqual(source.count("%"), 1)
        expected_class = invisible_chars.js_invisible_char_class()
        self.assertIn("/" + expected_class + "/gu", source)
        match = re.search(r"\.replace\(/(\[.*?\])/gu, ''\)", source)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), expected_class)

    def test_js_char_class_explicit_part_matches_python_extra_table(self) -> None:
        char_class = invisible_chars.js_invisible_char_class()
        self.assertTrue(char_class.startswith(r"[\p{Cf}"))
        self.assertTrue(char_class.endswith("]"))
        explicit = char_class[len(r"[\p{Cf}"):-1]
        for start, end in invisible_chars.INVISIBLE_EXTRA_RANGES:
            token = (
                self._js_escape(start)
                if start == end
                else f"{self._js_escape(start)}-{self._js_escape(end)}"
            )
            self.assertIn(token, explicit)
        # Python 侧按码位表逐码位比对，不再把 JS 字符类交给 re.compile
        # （\u{…} 是 JS u 模式语法，Python re 不支持，两边比的是同一份表）。
        table_codes = {
            code
            for start, end in invisible_chars.INVISIBLE_EXTRA_RANGES
            for code in range(start, end + 1)
        }
        self.assertEqual(
            frozenset(chr(code) for code in table_codes),
            invisible_chars.INVISIBLE_EXTRA_CHARS,
        )
        for code in table_codes:
            self.assertTrue(invisible_chars.is_invisible_char(chr(code)), hex(code))

    @staticmethod
    def _js_escape(code: int) -> str:
        return f"\\u{{{code:X}}}" if code > 0xFFFF else f"\\u{code:04X}"


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
