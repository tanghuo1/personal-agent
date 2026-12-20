"""M5 本地 DOCX/XLSX 子集验收：``read_office_document`` / ``write_office_document``。

全部夹具都在 ``tempfile`` 下现场合成，不读取真实用户文件、不依赖 Office、
不联网、不安装第三方库。覆盖：

- DOCX 段落与简单表格读取；写出新文件后立即读回，字段一致且不覆盖输入；
- XLSX 工作表名称、共享字符串、内联字符串、数字/布尔/公式缓存值读取；
- 写出新 XLSX 后立即读回，空单元格与空工作表保持可读；
- 路径边界：``..`` 穿越、根外绝对路径、符号链接；
- 输出已存在时拒绝覆盖，原文件哈希不变，不留下临时文件；
- 恶意 ZIP：条目穿越、绝对路径、过多条目、压缩比炸弹、单条目超限、
  总量超限、重复条目、符号链接条目、加密条目、宏、外部关系；
- XML DTD/XXE 一律拒绝；
- 所有成功读取都保持输入文件哈希不变，且结果可 JSON 序列化。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from agent import config
from tools import ooxml_tool

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def zip_bytes(
    entries: list[tuple[str, bytes]] | dict[str, bytes],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """把 (名称, 字节) 列表写成 ZIP；测试夹具专用。"""
    items = list(entries.items()) if isinstance(entries, dict) else list(entries)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in items:
            archive.writestr(name, data)
    return buffer.getvalue()


def docx_parts(document_xml: str) -> dict[str, bytes]:
    """最小 DOCX 包（读取端只要求 document.xml，其余用于真实性）。"""
    return {
        "[Content_Types].xml": (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Types xmlns="{CT_NS}">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/>'
            "</Types>"
        ).encode(),
        "_rels/.rels": (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{PKG_REL_NS}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ).encode(),
        "word/document.xml": document_xml.encode(),
        "word/_rels/document.xml.rels": (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{PKG_REL_NS}"></Relationships>'
        ).encode(),
    }


def docx_document(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
        f"<w:body>{body}</w:body></w:document>"
    )


def docx_fixture() -> bytes:
    body = (
        "<w:p><w:r><w:t>Hello</w:t></w:r>"
        '<w:r><w:t xml:space="preserve"> world</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Second</w:t></w:r></w:p>"
        "<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>"
        "<w:tr>"
        "<w:tc><w:p><w:r><w:t>H1</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>H2</w:t></w:r></w:p></w:tc>"
        "</w:tr>"
        "<w:tr>"
        "<w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc>"
        "</w:tr></w:tbl>"
        "<w:p><w:r><w:t>After</w:t></w:r></w:p>"
    )
    return zip_bytes(docx_parts(docx_document(body)))


def xlsx_fixture() -> bytes:
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{SS_NS}" xmlns:r="{R_NS}"><sheets>'
        '<sheet name="Data" sheetId="1" r:id="rId1"/>'
        '<sheet name="Empty" sheetId="2" r:id="rId2"/>'
        "</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{PKG_REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        "</Relationships>"
    )
    shared = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="{SS_NS}" count="2" uniqueCount="2">'
        "<si><t>alpha</t></si>"
        "<si><t>b&amp;c</t></si>"
        "</sst>"
    )
    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{SS_NS}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="s"><v>1</v></c>'
        '<c r="C1"><v>42</v></c>'
        '<c r="D1" t="b"><v>1</v></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>inline</t></is></c>'
        '<c r="C2"><v>3.5</v></c>'
        '<c r="D2" t="str"><v>cached</v></c>'
        "</row>"
        '<row r="4"><c r="B4" t="e"><v>#DIV/0!</v></c></row>'
        "</sheetData></worksheet>"
    )
    sheet2 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{SS_NS}"><sheetData></sheetData></worksheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{CT_NS}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    return zip_bytes(
        {
            "[Content_Types].xml": content_types.encode(),
            "_rels/.rels": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<Relationships xmlns="{PKG_REL_NS}">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships/officeDocument" Target="xl/workbook.xml"/>'
                "</Relationships>"
            ).encode(),
            "xl/workbook.xml": workbook.encode(),
            "xl/_rels/workbook.xml.rels": rels.encode(),
            "xl/sharedStrings.xml": shared.encode(),
            "xl/worksheets/sheet1.xml": sheet1.encode(),
            "xl/worksheets/sheet2.xml": sheet2.encode(),
        }
    )


def mark_encrypted(data: bytes) -> bytes:
    """把 ZIP 的本地头与中央目录加密标志置位（数据本身不解密）。"""
    out = bytearray(data)
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        position = 0
        while True:
            index = out.find(signature, position)
            if index < 0:
                break
            out[index + offset] |= 0x1
            position = index + 4
    return bytes(out)


class OfficeToolCase(unittest.TestCase):
    """把工作区根切到临时目录，所有读写都落在合成目录内。"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-m5-ooxml-"))
        self.outside = Path(tempfile.mkdtemp(prefix="agent-m5-outside-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.addCleanup(shutil.rmtree, str(self.outside), True)

        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "PERMISSION_MODE": "auto",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        root_patch = mock.patch.object(config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def assert_result(self, result: object, expected_ok: bool) -> dict:
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)
        json.dumps(result, ensure_ascii=False)
        return result

    def write_fixture(self, relative: str, data: bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def read_path(self, relative: str) -> dict:
        return ooxml_tool.read_office_document({"path": relative})

    def assert_temp_files_absent(self) -> None:
        leftovers = [
            path
            for path in self.root.rglob("*")
            if path.is_file() and path.name.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])


class DocxReadTests(OfficeToolCase):
    def test_reads_paragraphs_and_simple_table(self) -> None:
        fixture = self.write_fixture("sample.docx", docx_fixture())
        before = sha256_file(fixture)

        result = self.assert_result(self.read_path("sample.docx"), True)
        data = result["data"]
        self.assertEqual(data["format"], "docx")
        self.assertEqual(data["side_effect_state"], "none")
        self.assertEqual(
            data["paragraphs"], ["Hello world", "Second", "After"]
        )
        self.assertEqual(
            data["tables"], [[["H1", "H2"], ["A\nB", "C"]]]
        )
        self.assertFalse(data["truncated"])
        self.assertEqual(data["paragraph_count"], 3)
        self.assertEqual(data["table_count"], 1)
        self.assertEqual(before, sha256_file(fixture))

    def test_rejects_unsupported_extension(self) -> None:
        self.write_fixture("sample.doc", b"not office")
        result = self.assert_result(self.read_path("sample.doc"), False)
        self.assertEqual(result["data"]["error_code"], "unsupported_type")

    def test_containment_proofs_fail_closed(self) -> None:
        self.write_fixture("sample.docx", docx_fixture())
        cases = [
            (False, None),
            (None, False),
            (None, None),
        ]
        for identity, inside in cases:
            with (
                mock.patch.object(
                    ooxml_tool, "_same_file_identity", return_value=identity
                ),
                mock.patch.object(
                    ooxml_tool, "_opened_path_inside_root", return_value=inside
                ),
            ):
                result = self.assert_result(self.read_path("sample.docx"), False)
            self.assertEqual(result["data"]["error_code"], "containment_unverified")
            self.assertEqual(result["data"]["side_effect_state"], "none")


class XlsxReadTests(OfficeToolCase):
    def test_reads_sheet_names_and_cell_values(self) -> None:
        fixture = self.write_fixture("sample.xlsx", xlsx_fixture())
        before = sha256_file(fixture)

        result = self.assert_result(self.read_path("sample.xlsx"), True)
        data = result["data"]
        self.assertEqual(data["format"], "xlsx")
        self.assertEqual(data["sheet_names"], ["Data", "Empty"])
        self.assertEqual(data["sheet_count"], 2)

        rows = data["sheets"][0]["rows"]
        self.assertEqual(
            rows[0], ["alpha", "b&c", 42, True]
        )
        self.assertEqual(
            rows[1], ["inline", None, 3.5, "cached"]
        )
        self.assertEqual(rows[2], [None, None, None, None])
        self.assertEqual(rows[3], [None, "#DIV/0!", None, None])
        self.assertEqual(data["sheets"][0]["row_count"], 4)
        self.assertEqual(data["sheets"][0]["column_count"], 4)
        self.assertEqual(data["sheets"][1]["rows"], [])
        self.assertEqual(before, sha256_file(fixture))


class WriteReadBackTests(OfficeToolCase):
    def test_docx_write_read_back_and_no_overwrite(self) -> None:
        source = self.write_fixture("input.docx", docx_fixture())
        source_hash = sha256_file(source)

        result = self.assert_result(
            ooxml_tool.write_office_document(
                {
                    "path": "generated/out.docx",
                    "paragraphs": ["第一段", "第二段 <&>"],
                    "tables": [[["A", "B"], ["1", "2"]], [["only"]]],
                }
            ),
            True,
        )
        data = result["data"]
        self.assertEqual(data["format"], "docx")
        self.assertTrue(data["created"])
        self.assertEqual(data["side_effect_state"], "created")
        self.assertIn("path", data)
        self.assertTrue((self.root / "generated/out.docx").is_file())

        read_back = self.assert_result(self.read_path("generated/out.docx"), True)
        parsed = read_back["data"]
        self.assertEqual(parsed["paragraphs"], ["第一段", "第二段 <&>"])
        self.assertEqual(
            parsed["tables"],
            [[["A", "B"], ["1", "2"]], [["only"]]],
        )
        self.assertEqual(source_hash, sha256_file(source))
        self.assert_temp_files_absent()

        output = self.root / "generated/out.docx"
        output_hash = sha256_file(output)
        blocked = self.assert_result(
            ooxml_tool.write_office_document(
                {"path": "generated/out.docx", "paragraphs": ["overwrite"]}
            ),
            False,
        )
        self.assertEqual(blocked["data"]["error_code"], "output_exists")
        self.assertEqual(output_hash, sha256_file(output))
        self.assert_temp_files_absent()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: mklink 目录 junction")
    def test_real_junction_after_resolve_is_rejected_by_verify(self) -> None:
        parent = self.root / "race-real"
        outside_file = self.outside / "out.docx"
        original_build = ooxml_tool._build_docx
        created = {"value": False}

        def build_then_inject(paragraphs: list[str], tables: list[list[list[str]]]) -> dict:
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(parent), str(self.outside)],
                capture_output=True,
                check=False,
            )
            if completed.returncode == 0:
                created["value"] = True
            return original_build(paragraphs, tables)

        calls = {"value": 0}
        original_verify = ooxml_tool._verify_output_parent

        def counted_verify(target: Path, display: str) -> None:
            calls["value"] += 1
            original_verify(target, display)

        with (
            mock.patch.object(ooxml_tool, "_build_docx", side_effect=build_then_inject),
            mock.patch.object(ooxml_tool, "_verify_output_parent", side_effect=counted_verify),
        ):
            result = self.assert_result(
                ooxml_tool.write_office_document(
                    {"path": "race-real/out.docx", "paragraphs": ["escape?"]}
                ),
                False,
            )
        if not created["value"]:
            self.skipTest("当前环境无法创建目录 junction")
        self.assertGreater(calls["value"], 0, "必须实际执行输出父目录复核")
        self.assertEqual(result["data"]["error_code"], "link_rejected")
        self.assertFalse(outside_file.exists())
        self.assert_temp_files_absent()

    def test_hardlink_commit_never_overwrites_concurrent_target(self) -> None:
        target = self.root / "race.docx"

        def unavailable_link(_src: object, dst: object, *args: object, **kwargs: object) -> None:
            Path(dst).write_text("concurrent", encoding="utf-8")
            raise OSError("hard links unavailable")

        with mock.patch.object(ooxml_tool.os, "link", side_effect=unavailable_link):
            result = self.assert_result(
                ooxml_tool.write_office_document(
                    {"path": "race.docx", "paragraphs": ["must not overwrite"]}
                ),
                False,
            )
        self.assertEqual(result["data"]["error_code"], "write_failed")
        self.assertEqual(target.read_text(encoding="utf-8"), "concurrent")
        self.assert_temp_files_absent()

    def test_xlsx_write_read_back(self) -> None:
        result = self.assert_result(
            ooxml_tool.write_office_document(
                {
                    "path": "generated/out.xlsx",
                    "sheets": [
                        {
                            "name": "Data",
                            "rows": [
                                ["name", "n", "ok"],
                                [None, 3, True],
                                ["天&气", 2.5, False],
                            ],
                        },
                        {"name": "Empty", "rows": []},
                    ],
                }
            ),
            True,
        )
        self.assertEqual(result["data"]["format"], "xlsx")
        self.assertTrue((self.root / "generated/out.xlsx").is_file())

        read_back = self.assert_result(self.read_path("generated/out.xlsx"), True)
        data = read_back["data"]
        self.assertEqual(data["sheet_names"], ["Data", "Empty"])
        self.assertEqual(
            data["sheets"][0]["rows"],
            [
                ["name", "n", "ok"],
                [None, 3, True],
                ["天&气", 2.5, False],
            ],
        )
        self.assertEqual(data["sheets"][1]["rows"], [])
        self.assert_temp_files_absent()

    def test_write_rejects_bad_format_and_sheet_names(self) -> None:
        mismatch = self.assert_result(
            ooxml_tool.write_office_document(
                {"path": "x.docx", "format": "xlsx", "sheets": [{"rows": []}]}
            ),
            False,
        )
        self.assertEqual(mismatch["data"]["error_code"], "invalid_params")

        wrong_extension = self.assert_result(
            ooxml_tool.write_office_document(
                {"path": "x.txt", "format": "docx", "paragraphs": ["x"]}
            ),
            False,
        )
        self.assertEqual(wrong_extension["data"]["error_code"], "unsupported_type")

        bad_name = self.assert_result(
            ooxml_tool.write_office_document(
                {"path": "x.xlsx", "sheets": [{"name": "a/b", "rows": []}]}
            ),
            False,
        )
        self.assertEqual(bad_name["data"]["error_code"], "invalid_params")
        self.assertFalse((self.root / "x.xlsx").exists())
        self.assert_temp_files_absent()


class PathSecurityTests(OfficeToolCase):
    def test_rejects_traversal_and_outside_paths(self) -> None:
        self.assertEqual(
            self.read_path("../outside.docx")["data"]["error_code"],
            "path_traversal",
        )
        outside_file = self.outside / "outside.docx"
        outside_file.write_bytes(docx_fixture())
        absolute = str(outside_file)
        self.assertEqual(
            self.read_path(absolute)["data"]["error_code"],
            "outside_workspace",
        )
        write_result = ooxml_tool.write_office_document(
            {"path": "../escape.docx", "paragraphs": ["x"]}
        )
        self.assertFalse(write_result["ok"])
        self.assertEqual(write_result["data"]["error_code"], "path_traversal")
        self.assertFalse((self.outside / "escape.docx").exists())

    def test_rejects_colon_data_stream_paths_all_platforms(self) -> None:
        from tools import _ooxml_base

        for raw_path in (
            "AGENTS.md::$DATA",
            "sub/a:b",
            "sub/a:b.docx",
            "C:/x/a:b",
        ):
            with self.subTest(raw_path=raw_path):
                with self.assertRaises(_ooxml_base._OfficeError) as ctx:
                    _ooxml_base._resolve_in_root(raw_path)
                self.assertEqual(ctx.exception.code, "invalid_path")
                self.assertIn("冒号", ctx.exception.message)

        for raw_path in ("sub/a:b.docx", "out/a:b.xlsx"):
            with self.subTest(tool_path=raw_path):
                params = (
                    {"path": raw_path, "paragraphs": ["x"]}
                    if raw_path.endswith(".docx")
                    else {"path": raw_path, "sheets": [{"name": "s", "rows": []}]}
                )
                result = ooxml_tool.write_office_document(params)
                self.assertFalse(result["ok"])
                self.assertEqual(result["data"]["error_code"], "invalid_path")
                self.assertIn("冒号", result["message"])

        read_result = self.read_path("sub/a:b.docx")
        self.assertFalse(read_result["ok"])
        self.assertEqual(read_result["data"]["error_code"], "invalid_path")
        self.assertIn("冒号", read_result["message"])

        # C:/x/a.txt 不应因冒号被拒（在 Linux 上可能解析为工作区内相对路径）。
        try:
            _ooxml_base._resolve_in_root("C:/x/a.txt")
        except _ooxml_base._OfficeError as exc:
            self.assertNotIn("冒号", exc.message)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 创建符号链接验证拒绝路径")
    def test_rejects_symlink_input(self) -> None:
        real = self.write_fixture("real.docx", docx_fixture())
        link = self.root / "link.docx"
        try:
            os.symlink(real, link)
            result = self.read_path("link.docx")
        except (OSError, NotImplementedError):
            # Windows 默认不允许普通用户创建符号链接；用同一判定入口验证拒绝路径。
            with mock.patch.object(ooxml_tool, "_is_link_like", return_value=True):
                result = self.read_path("link.docx")
        self.assertFalse(result["ok"])
        self.assertEqual(result["data"]["error_code"], "link_rejected")


class MaliciousZipTests(OfficeToolCase):
    def _read_bytes(self, relative: str, data: bytes) -> dict:
        self.write_fixture(relative, data)
        return self.read_path(relative)

    def _assert_code(self, result: dict, code: str) -> None:
        self.assertFalse(result["ok"])
        self.assertEqual(result["data"]["error_code"], code)

    def test_rejects_zip_traversal_and_absolute_entries(self) -> None:
        traversal = zip_bytes([("../word/document.xml", b"<x/>")])
        self._assert_code(
            self._read_bytes("traversal.docx", traversal), "zip_traversal"
        )

        absolute = zip_bytes([("/word/document.xml", b"<x/>")])
        self._assert_code(
            self._read_bytes("absolute.docx", absolute), "zip_absolute_entry"
        )

        drive = zip_bytes([("C:/word/document.xml", b"<x/>")])
        self._assert_code(
            self._read_bytes("drive.docx", drive), "zip_absolute_entry"
        )

        # zipfile 在读写两侧都会把反斜杠归一化，因此直接验证名称校验器。
        with self.assertRaises(ooxml_tool._OfficeError) as caught:
            ooxml_tool._validate_zip_name("word\\document.xml")
        self.assertEqual(caught.exception.code, "zip_traversal")

    def test_rejects_too_many_entries(self) -> None:
        entries = [(f"f{index}.xml", b"") for index in range(
            ooxml_tool.MAX_ZIP_ENTRIES + 1
        )]
        self._assert_code(
            self._read_bytes("many.docx", zip_bytes(entries)),
            "zip_too_many_entries",
        )

    def test_rejects_compression_ratio_bomb(self) -> None:
        bomb = b"A" * (2 * 1024 * 1024)
        self._assert_code(
            self._read_bytes(
                "ratio.docx", zip_bytes([("word/document.xml", bomb)])
            ),
            "zip_ratio_exceeded",
        )

    def test_rejects_oversized_entry(self) -> None:
        oversized = b"<x>" + b"A" * ooxml_tool.MAX_ENTRY_UNCOMPRESSED
        self._assert_code(
            self._read_bytes(
                "oversized.docx", zip_bytes([("word/document.xml", oversized)])
            ),
            "zip_entry_too_large",
        )

    def test_rejects_total_uncompressed_limit(self) -> None:
        data = zip_bytes(
            [("a.xml", b"A" * 600), ("b.xml", b"B" * 600)],
            compression=zipfile.ZIP_STORED,
        )
        with mock.patch.object(
            ooxml_tool, "MAX_TOTAL_UNCOMPRESSED", 1000
        ):
            self._assert_code(
                self._read_bytes("total.docx", data), "zip_total_too_large"
            )

    def test_rejects_duplicate_symlink_and_encrypted_entries(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = zip_bytes(
                [
                    ("word/document.xml", b"<x/>"),
                    ("word/document.xml", b"<y/>"),
                ]
            )
        self._assert_code(
            self._read_bytes("duplicate.docx", duplicate),
            "zip_duplicate_entry",
        )

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            info = zipfile.ZipInfo("word/document.xml")
            info.external_attr = 0o120777 << 16
            archive.writestr(info, b"")
        self._assert_code(
            self._read_bytes("symlink.docx", buffer.getvalue()), "zip_symlink"
        )

        encrypted = mark_encrypted(zip_bytes(docx_parts(docx_document("<w:p/>"))))
        self._assert_code(
            self._read_bytes("encrypted.docx", encrypted), "zip_encrypted"
        )

    def test_rejects_macro_and_external_relationship(self) -> None:
        macro_parts = docx_parts(docx_document("<w:p/>"))
        macro_parts["word/vbaProject.bin"] = b"macro"
        self._assert_code(
            self._read_bytes("macro.docx", zip_bytes(macro_parts)),
            "macro_rejected",
        )

        parts = docx_parts(docx_document("<w:p/>"))
        parts["word/_rels/document.xml.rels"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{PKG_REL_NS}">'
            '<Relationship Id="rId9" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/hyperlink" Target="https://example.com/x" '
            'TargetMode="External"/>'
            "</Relationships>"
        ).encode()
        self._assert_code(
            self._read_bytes("external.docx", zip_bytes(parts)),
            "external_relationship",
        )

    def test_rejects_dtd_and_xxe(self) -> None:
        dtd = (
            "<!DOCTYPE foo [<!ENTITY xxe SYSTEM \"file:///etc/passwd\">]>"
            f'<w:document xmlns:w="{W_NS}"><w:body>'
            "<w:p><w:r><w:t>&xxe;</w:t></w:r></w:p>"
            "</w:body></w:document>"
        )
        self._assert_code(
            self._read_bytes(
                "xxe.docx", zip_bytes(docx_parts(dtd))
            ),
            "xml_dtd_rejected",
        )

    def test_rejects_invalid_zip(self) -> None:
        self._assert_code(
            self._read_bytes("bad.docx", b"not a zip file"), "invalid_zip"
        )

    def test_rejects_missing_document_part(self) -> None:
        self._assert_code(
            self._read_bytes(
                "missing.docx", zip_bytes([("[Content_Types].xml", b"<Types/>")])
            ),
            "missing_part",
        )


class OoxmlSourceTest(unittest.TestCase):
    def test_source_contains_no_os_replace_call(self) -> None:
        source = Path(ooxml_tool.__file__).read_text(encoding="utf-8")
        self.assertNotIn("os.replace", source)


if __name__ == "__main__":
    unittest.main()
