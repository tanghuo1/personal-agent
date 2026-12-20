"""第四轮 B3：附件文件名清洗收尾。

先红后绿：这些测试在 B3 改动前的代码上必须失败。
"""

from __future__ import annotations

import unittest


class B3FilenameSanitizeTests(unittest.TestCase):
    def test_removes_unicode_format_characters(self) -> None:
        from tools._mail_attach import _sanitize_attachment_filename

        # 方向符 U+202E 用来伪装成 invoiceexe.txt；零宽字符不可见。
        self.assertEqual(
            _sanitize_attachment_filename("invoice‮txt.exe"),
            "invoicetxt.exe",
        )
        self.assertEqual(
            _sanitize_attachment_filename("a​‍⁦b⁩.txt"),
            "ab.txt",
        )
        self.assertEqual(
            _sanitize_attachment_filename("report­﻿.pdf"),
            "report.pdf",
        )
        # 只剩格式字符/空白时回退默认名。
        self.assertEqual(_sanitize_attachment_filename("‮​"), "attachment")

    def test_truncates_by_utf8_bytes_to_200(self) -> None:
        from tools._mail_attach import _sanitize_attachment_filename

        # 250 个汉字 = 750 字节；按字符截成 200 会有 600 字节。
        cleaned = _sanitize_attachment_filename("汉" * 250)
        self.assertLessEqual(len(cleaned.encode("utf-8")), 200)
        self.assertEqual(cleaned, "汉" * 66)

        # 保留扩展名，主名按剩余字节截断且不切断多字节字符。
        with_ext = _sanitize_attachment_filename("汉" * 250 + ".pdf")
        self.assertTrue(with_ext.endswith(".pdf"), with_ext)
        self.assertLessEqual(len(with_ext.encode("utf-8")), 200)
        self.assertEqual(with_ext, "汉" * 65 + ".pdf")
        self.assertNotIn("�", with_ext)

        # 2 字节字符恰好落在边界上，不能出现半个字符。
        two_byte = _sanitize_attachment_filename("é" * 150)
        self.assertLessEqual(len(two_byte.encode("utf-8")), 200)
        self.assertEqual(two_byte, "é" * 100)

    def test_strips_trailing_space_and_dot_after_truncation(self) -> None:
        from tools._mail_attach import _sanitize_attachment_filename

        # 截断边界落在空格上。
        space_case = _sanitize_attachment_filename("a" * 199 + " bcd")
        self.assertEqual(space_case, "a" * 199)
        self.assertFalse(space_case.endswith((" ", ".")))
        self.assertLessEqual(len(space_case.encode("utf-8")), 200)

        # 截断边界落在点上（扩展名过长不保留，整体截断）。
        dot_case = _sanitize_attachment_filename("a" * 199 + "." + "b" * 30)
        self.assertEqual(dot_case, "a" * 199)
        self.assertFalse(dot_case.endswith((" ", ".")))

        # 保留扩展名时，主名截断后尾随空格也要去掉。
        ext_case = _sanitize_attachment_filename("a" * 195 + " " + "b" * 20 + ".txt")
        self.assertEqual(ext_case, "a" * 195 + ".txt")
        self.assertLessEqual(len(ext_case.encode("utf-8")), 200)

    def test_windows_reserved_names_include_superscript_and_console_devices(
        self,
    ) -> None:
        from tools._mail_attach import _sanitize_attachment_filename

        cases = {
            "COM¹.txt": "_COM¹.txt",
            "com²": "_com²",
            "COM³.log": "_COM³.log",
            "LPT¹.txt": "_LPT¹.txt",
            "lpt².dat": "_lpt².dat",
            "LPT³": "_LPT³",
            "CONIN$": "_CONIN$",
            "conout$.txt": "_conout$.txt",
            "CONIN$ .txt": "_CONIN$ .txt",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_sanitize_attachment_filename(raw), expected)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
