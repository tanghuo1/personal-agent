"""B13 安全子集验收：本地附件只读读取 ``read_attachment``。

全部夹具都在 ``tempfile`` 下生成/写入，不触碰真实用户文件；每次调用前后
对工作区做哈希快照，并把 ``socket.socket`` 替换为 mock，断言既没有写盘也
没有联网。覆盖：

- CSV/TSV 正常解析、公式单元格按字面量返回、严格解析拒绝坏引号；
- 5 MiB 大小上限、1000 行上限、``max_chars`` 上限与截断标记；
- 单句柄有界读取：验证后替换路径（TOCTOU）与验证后增长文件都被拒绝；
  身份与最终路径证明都不可得时 fail-closed（``containment_unverified``）；
- PDF 解压炸弹：单流 2 MiB、总量 8 MiB、流数量 64 的硬上限；
- ``..`` 穿越、根外绝对路径、符号链接与 Windows junction 均拒绝；
- 自生成的简单 PDF（未压缩/FlateDecode）抽取 ``Tj``/``TJ`` 文本；
  加密、损坏、扫描件无可抽取文本时如实失败（``pdf_text_unsupported``）；
- PNG/JPEG/GIF/BMP/WebP 文件头宽高；坏图与扩展名不符返回 ``invalid_image``；
- 未知类型/可执行文件返回 ``unsupported_type`` 且不转储内容；
- 所有结果都带 ``format``/``bytes``/``truncated``/``side_effect_state=none``。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import zlib
from pathlib import Path
from unittest import mock

from agent import config
from tools import attachment_tool


def sha256_bytes(data: bytes) -> str:
    """返回字节内容的十六进制 sha256。"""
    return hashlib.sha256(data).hexdigest()


def _is_link_like(path: Path) -> bool:
    """判断目录项是否为符号链接或 Windows 重解析点（junction）。"""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    import stat as stat_module

    if stat_module.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def tree_hashes(root: Path) -> dict[str, str]:
    """递归记录普通文件相对路径 → sha256；不跟随链接/junction。"""
    result: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames if not _is_link_like(base / name)
        ]
        for name in filenames:
            path = base / name
            if _is_link_like(path):
                continue
            result[path.relative_to(root).as_posix()] = sha256_bytes(path.read_bytes())
    return result


def make_dir_link(link: Path, target: Path) -> bool:
    """创建指向目录的符号链接/Windows junction；失败返回 False。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return completed.returncode == 0


def remove_dir_link(link: Path) -> None:
    """删除目录链接（junction 用 rmdir，符号链接用 unlink）。"""
    try:
        os.unlink(link)
        return
    except OSError:
        pass
    try:
        os.rmdir(link)
    except OSError:
        pass


def make_pdf(content: bytes, *, compress: bool = False, encrypt: bool = False) -> bytes:
    """生成最小的合法 PDF（文本内容流可 FlateDecode 压缩）。"""
    if compress:
        content = zlib.compress(content)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    dictionary = f"<< /Length {len(content)}".encode()
    if compress:
        dictionary += b" /Filter /FlateDecode"
    dictionary += b" >>"
    objects.append(dictionary + b"\nstream\n" + content + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    trailer = b"<< /Size %d /Root 1 0 R" % (len(objects) + 1)
    if encrypt:
        trailer += b" /Encrypt 6 0 R"
    trailer += b" >>\n"
    out += b"trailer\n" + trailer
    out += b"startxref\n" + str(xref_offset).encode() + b"\n%%EOF\n"
    return bytes(out)


def pdf_with_text(text: str, **kwargs: object) -> bytes:
    """把一行文本包成 ``(text) Tj`` 内容流。"""
    content = b"BT /F1 24 Tf 72 720 Td (" + text.encode("latin-1") + b") Tj ET"
    return make_pdf(content, **kwargs)


def make_pdf_with_streams(streams: list[bytes], *, compress: bool = True) -> bytes:
    """生成包含多个内容流的 PDF；用于验证解压总量/流数量上限。"""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [] /Count 0 >>",
    ]
    for content in streams:
        payload = zlib.compress(content) if compress else content
        dictionary = f"<< /Length {len(payload)}".encode()
        if compress:
            dictionary += b" /Filter /FlateDecode"
        dictionary += b" >>"
        objects.append(dictionary + b"\nstream\n" + payload + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    for number, obj in enumerate(objects, 1):
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    out += b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    return bytes(out)


def png_bytes(width: int, height: int) -> bytes:
    """生成带 IHDR 的最小 PNG 头。"""
    ihdr = (
        struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
        + b"\x00\x00\x00\x00"
    )
    return b"\x89PNG\r\n\x1a\n" + ihdr


def jpeg_bytes(width: int, height: int) -> bytes:
    """生成包含 SOF0 的最小 JPEG。"""
    app0 = (
        b"\xff\xe0"
        + struct.pack(">H", 16)
        + b"JFIF\x00"
        + b"\x01\x01"
        + b"\x00"
        + struct.pack(">HH", 1, 1)
        + b"\x00\x00"
    )
    sof0 = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + b"\x08"
        + struct.pack(">HH", height, width)
        + b"\x03"
        + b"\x01\x11\x00" * 3
    )
    sos = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + app0 + sof0 + sos + b"\xff\xd9"


def gif_bytes(width: int, height: int) -> bytes:
    """生成 GIF89a 逻辑屏幕头。"""
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00"


def bmp_bytes(width: int, height: int) -> bytes:
    """生成带 40 字节 DIB 头的 BMP。"""
    file_header = b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, 0, 0, 0, 0, 0)
    return file_header + dib


def webp_bytes(width: int, height: int) -> bytes:
    """生成带 VP8X 画布尺寸头的 WebP。"""
    payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def webp_vp8_bytes(width: int, height: int) -> bytes:
    """生成带 VP8（有损）位流头的 WebP。"""
    payload = (
        b"\x00\x00\x00"
        + b"\x9d\x01\x2a"
        + struct.pack("<HH", width, height)
    )
    chunk = b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def webp_vp8l_bytes(width: int, height: int) -> bytes:
    """生成带 VP8L（无损）位流头的 WebP。"""
    bits = (width - 1) | ((height - 1) << 14)
    payload = b"\x2f" + bits.to_bytes(4, "little")
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class AttachmentToolCase(unittest.TestCase):
    """把工作区根切到临时目录的公共装置。"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-b13-attachment-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.root_patch = mock.patch.object(
            config, "workspace_root", return_value=self.root
        )
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def write_bytes(self, relative: str, content: bytes) -> Path:
        """在临时工作区写入夹具字节。"""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def write_text(self, relative: str, content: str) -> Path:
        """在临时工作区写入 UTF-8 文本夹具。"""
        return self.write_bytes(relative, content.encode("utf-8"))

    def assert_result(self, result: object, *, expected_ok: bool) -> dict:
        """检查统一返回结构，以及所有结果共用的只读字段。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertEqual(result["ok"], expected_ok)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        data = result["data"]
        for key in ("format", "bytes", "truncated", "side_effect_state"):
            self.assertIn(key, data)
        self.assertIsInstance(data["format"], str)
        self.assertIs(type(data["bytes"]), int)
        self.assertIs(type(data["truncated"]), bool)
        self.assertEqual(data["side_effect_state"], "none")
        json.dumps(result, ensure_ascii=False)
        return result

    def read(self, params: dict) -> dict:
        """调用工具，并断言没有写盘、没有联网。"""
        before = tree_hashes(self.root)
        with mock.patch("socket.socket") as socket_mock:
            result = attachment_tool.read_attachment(params)
            socket_mock.assert_not_called()
        after = tree_hashes(self.root)
        self.assertEqual(before, after, "附件读取改动了工作区文件")
        return result

    def test_csv_and_formula_cells(self) -> None:
        """CSV 完整读取；公式样单元格保持字面量，绝不求值。"""
        self.write_text(
            "table.csv",
            "name,formula,note\n"
            "calc,=SUM(A1:A2),plain\n"
            "evil,@cmd|' /C calc'!A0,done\n",
        )
        result = self.assert_result(self.read({"path": "table.csv"}), expected_ok=True)
        data = result["data"]
        self.assertEqual(data["format"], "csv")
        self.assertEqual(data["columns"], ["name", "formula", "note"])
        self.assertEqual(data["row_count"], 2)
        self.assertEqual(data["rows"][0], ["calc", "=SUM(A1:A2)", "plain"])
        self.assertEqual(data["rows"][1][1], "@cmd|' /C calc'!A0")
        self.assertFalse(data["formulas_executed"])
        self.assertFalse(data["truncated"])

    def test_tsv(self) -> None:
        """TSV 使用制表符解析。"""
        self.write_text("table.tsv", "a\tb\n1\t2\n")
        result = self.assert_result(self.read({"path": "table.tsv"}), expected_ok=True)
        data = result["data"]
        self.assertEqual(data["format"], "tsv")
        self.assertEqual(data["columns"], ["a", "b"])
        self.assertEqual(data["rows"], [["1", "2"]])

    def test_malformed_csv_is_rejected(self) -> None:
        """坏引号触发严格解析错误，不返回半截数据。"""
        self.write_text("bad.csv", 'a,b\n"unclosed,2\n')
        result = self.assert_result(self.read({"path": "bad.csv"}), expected_ok=False)
        self.assertEqual(result["data"]["error_code"], "invalid_csv")
        self.assertNotIn("rows", result["data"])
        self.assertNotIn("columns", result["data"])

    def test_csv_row_limit(self) -> None:
        """超过 1000 行时只返回 1000 行并标记 truncated。"""
        rows = ["a,b"] + [f"{index},x" for index in range(attachment_tool.MAX_CSV_ROWS + 5)]
        self.write_text("rows.csv", "\n".join(rows) + "\n")
        result = self.assert_result(self.read({"path": "rows.csv"}), expected_ok=True)
        data = result["data"]
        self.assertEqual(data["row_count"], attachment_tool.MAX_CSV_ROWS)
        self.assertTrue(data["truncated"])

    def test_csv_max_chars_budget(self) -> None:
        """max_chars 限制单元格总量并标记截断。"""
        self.write_text("wide.csv", "a,b\n" + "x" * 100 + "," + "y" * 100 + "\n")
        result = self.assert_result(
            self.read({"path": "wide.csv", "max_chars": 20}), expected_ok=True
        )
        data = result["data"]
        self.assertTrue(data["truncated"])
        total = sum(len(cell) for cell in data["columns"]) + sum(
            len(cell) for row in data["rows"] for cell in row
        )
        self.assertLessEqual(total, 20)

    def test_oversized_file_rejected_before_read(self) -> None:
        """超过 5 MiB 的文件返回 file_too_large。"""
        path = self.root / "huge.csv"
        with open(path, "wb") as handle:
            handle.truncate(attachment_tool.MAX_FILE_BYTES + 1)
        result = self.assert_result(self.read({"path": "huge.csv"}), expected_ok=False)
        data = result["data"]
        self.assertEqual(data["error_code"], "file_too_large")
        self.assertEqual(data["bytes"], attachment_tool.MAX_FILE_BYTES + 1)
        self.assertEqual(data["side_effect_state"], "none")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: os.symlink/os.link 路径替换")
    def test_toctou_swap_between_validate_and_open(self) -> None:
        """验证后把路径换成根外链接/硬链接，打开内容必须被拒绝。"""
        safe_content = b"safe,value\n1,2\n"
        target = self.write_text("swap.csv", safe_content.decode("utf-8"))
        outside = self.root.parent / f"{self.root.name}-swap-secret.csv"
        outside.write_text("secret,token\nTOPSECRET,1\n", encoding="utf-8")
        self.addCleanup(lambda: outside.exists() and outside.unlink())

        real_open = attachment_tool._open_attachment

        def swap(path: Path) -> int:
            os.unlink(target)
            try:
                os.symlink(outside, target)
            except (OSError, NotImplementedError):
                try:
                    os.link(outside, target)
                except OSError as exc:
                    raise unittest.SkipTest(
                        f"当前环境无法注入链接替换：{exc}"
                    ) from exc
            return real_open(path)

        # 注入会故意改动工作区，因此直接调用工具，不使用 read() 的无写盘快照。
        with mock.patch.object(
            attachment_tool, "_open_attachment", side_effect=swap
        ), mock.patch("socket.socket") as socket_mock:
            result = attachment_tool.read_attachment({"path": "swap.csv"})
            socket_mock.assert_not_called()
        result = self.assert_result(result, expected_ok=False)
        self.assertIn(
            result["data"]["error_code"],
            {"path_changed", "outside_workspace", "link_rejected", "read_failed"},
        )
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("TOPSECRET", dumped)
        self.assertNotIn("secret,token", dumped)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 符号链接/junction 父目录替换")
    def test_unverifiable_containment_fails_closed(self) -> None:
        """身份与最终路径都不可得且父目录被换成根外联接：必须失败且不返回内容。"""
        outside = self.root.parent / f"{self.root.name}-outside-parent"
        outside.mkdir()
        (outside / "secret.csv").write_text(
            "secret,token\nTOPSECRET,1\n", encoding="utf-8"
        )
        self.addCleanup(shutil.rmtree, str(outside), True)

        parent = self.root / "data"
        parent.mkdir()
        (parent / "secret.csv").write_text("safe,value\n1,2\n", encoding="utf-8")
        moved = self.root / "data-moved"
        real_open = attachment_tool._open_attachment

        def remove_dir_link(link: Path) -> None:
            try:
                os.unlink(link)
            except OSError:
                try:
                    os.rmdir(link)
                except OSError:
                    pass

        def swap_parent(path: Path) -> int:
            os.rename(parent, moved)
            try:
                os.symlink(outside, parent, target_is_directory=True)
            except (OSError, NotImplementedError):
                try:
                    completed = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(parent), str(outside)],
                        capture_output=True,
                        check=False,
                    )
                except OSError as exc:
                    raise unittest.SkipTest(
                        f"当前环境无法创建目录链接：{exc}"
                    ) from exc
                if completed.returncode != 0:
                    raise unittest.SkipTest("当前环境无法创建目录链接")
            self.addCleanup(remove_dir_link, parent)
            return real_open(path)

        # 注入会改动工作区，因此直接调用工具，不使用 read() 的写盘快照。
        with mock.patch.object(
            attachment_tool, "_open_attachment", side_effect=swap_parent
        ), mock.patch.object(
            attachment_tool, "_same_file_identity", return_value=None
        ), mock.patch.object(
            attachment_tool, "_opened_final_path", return_value=None
        ), mock.patch("socket.socket") as socket_mock:
            result = attachment_tool.read_attachment({"path": "data/secret.csv"})
            socket_mock.assert_not_called()

        result = self.assert_result(result, expected_ok=False)
        self.assertEqual(result["data"]["error_code"], "containment_unverified")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertNotIn("rows", result["data"])
        self.assertNotIn("columns", result["data"])
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("TOPSECRET", dumped)
        self.assertNotIn("secret,token", dumped)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 目录符号链接/junction 替换")
    def test_parent_swap_caught_by_identity_proof(self) -> None:
        """父目录被换成根外链接时，身份证明单独可用也必须拒绝。"""
        outside = self.root.parent / f"{self.root.name}-identity-outside"
        outside.mkdir()
        (outside / "secret.csv").write_text(
            "secret,token\nTOPSECRET,1\n", encoding="utf-8"
        )
        self.addCleanup(shutil.rmtree, str(outside), True)
        parent = self.root / "data"
        parent.mkdir()
        (parent / "secret.csv").write_text("safe,value\n1,2\n", encoding="utf-8")
        moved = self.root / "data-moved"
        real_open = attachment_tool._open_attachment

        def swap_parent(path: Path) -> int:
            os.rename(parent, moved)
            if not make_dir_link(parent, outside):
                raise unittest.SkipTest("当前环境无法创建目录链接")
            self.addCleanup(remove_dir_link, parent)
            return real_open(path)

        # 最终路径证明不可用，只剩文件身份可用于判断是否仍在工作区。
        with mock.patch.object(
            attachment_tool, "_open_attachment", side_effect=swap_parent
        ), mock.patch.object(
            attachment_tool, "_opened_final_path", return_value=None
        ), mock.patch("socket.socket") as socket_mock:
            result = attachment_tool.read_attachment({"path": "data/secret.csv"})
            socket_mock.assert_not_called()

        result = self.assert_result(result, expected_ok=False)
        self.assertEqual(result["data"]["error_code"], "path_changed")
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("TOPSECRET", dumped)
        self.assertNotIn("secret,token", dumped)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 目录符号链接/junction 替换")
    def test_parent_swap_caught_by_final_path_proof(self) -> None:
        """父目录被换成根外链接时，最终路径证明单独可用也必须拒绝。"""
        outside = self.root.parent / f"{self.root.name}-path-outside"
        outside.mkdir()
        (outside / "secret.csv").write_text(
            "secret,token\nTOPSECRET,1\n", encoding="utf-8"
        )
        self.addCleanup(shutil.rmtree, str(outside), True)
        parent = self.root / "data"
        parent.mkdir()
        (parent / "secret.csv").write_text("safe,value\n1,2\n", encoding="utf-8")
        moved = self.root / "data-moved"
        real_open = attachment_tool._open_attachment

        def swap_parent(path: Path) -> int:
            os.rename(parent, moved)
            if not make_dir_link(parent, outside):
                raise unittest.SkipTest("当前环境无法创建目录链接")
            self.addCleanup(remove_dir_link, parent)
            return real_open(path)

        # 身份证明不可用，只剩已打开句柄的真实路径可用于判断。
        with mock.patch.object(
            attachment_tool, "_open_attachment", side_effect=swap_parent
        ), mock.patch.object(
            attachment_tool, "_same_file_identity", return_value=None
        ), mock.patch("socket.socket") as socket_mock:
            result = attachment_tool.read_attachment({"path": "data/secret.csv"})
            socket_mock.assert_not_called()

        result = self.assert_result(result, expected_ok=False)
        self.assertIn(
            result["data"]["error_code"],
            {"outside_workspace", "containment_unverified"},
        )
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("TOPSECRET", dumped)
        self.assertNotIn("secret,token", dumped)

    def test_each_containment_proof_alone_suffices(self) -> None:
        """身份或最终路径任一为 True 即允许读取；两者都不可得才拒绝。"""
        self.write_text("proven.csv", "a,b\n1,2\n")

        # 最终路径证明可用、身份不可用 → 允许。
        with mock.patch.object(
            attachment_tool, "_same_file_identity", return_value=None
        ):
            result = self.read({"path": "proven.csv"})
        result = self.assert_result(result, expected_ok=True)
        self.assertEqual(result["data"]["rows"], [["1", "2"]])

        # 身份证明可用、最终路径 API 不可用 → 允许。
        with mock.patch.object(
            attachment_tool, "_opened_final_path", return_value=None
        ):
            result = self.read({"path": "proven.csv"})
        result = self.assert_result(result, expected_ok=True)
        self.assertEqual(result["data"]["rows"], [["1", "2"]])

    def test_growth_after_stat_is_bounded_and_rejected(self) -> None:
        """stat 后文件增长到上限+1：最多读上限+1 字节并拒绝。"""
        self.write_text("grow.csv", "a,b\n")
        real_open = attachment_tool._open_attachment
        real_read = os.read
        requested: list[int] = []

        def grow(path: Path) -> int:
            os.truncate(path, attachment_tool.MAX_FILE_BYTES + 1)
            return real_open(path)

        def counting_read(fd: int, count: int) -> bytes:
            requested.append(count)
            return real_read(fd, count)

        with mock.patch.object(
            attachment_tool, "_open_attachment", side_effect=grow
        ), mock.patch.object(
            attachment_tool.os, "read", side_effect=counting_read
        ), mock.patch(
            "socket.socket"
        ) as socket_mock:
            result = attachment_tool.read_attachment({"path": "grow.csv"})
            socket_mock.assert_not_called()

        result = self.assert_result(result, expected_ok=False)
        data = result["data"]
        self.assertEqual(data["error_code"], "file_too_large")
        self.assertEqual(data["bytes"], attachment_tool.MAX_FILE_BYTES + 1)
        self.assertEqual(sum(requested), attachment_tool.MAX_FILE_BYTES + 1)
        self.assertLessEqual(
            max(requested), attachment_tool._READ_CHUNK_BYTES
        )
        self.assertEqual(data["side_effect_state"], "none")

    def test_path_traversal_and_absolute_outside(self) -> None:
        """``..`` 与根外绝对路径都被拒绝，且不返回内容。"""
        outside = self.root.parent / f"{self.root.name}-outside.csv"
        outside.write_text("secret,value\n", encoding="utf-8")
        self.addCleanup(lambda: outside.exists() and outside.unlink())

        for path in ("../" + outside.name, str(outside)):
            with self.subTest(path=path):
                result = self.assert_result(
                    self.read({"path": path}), expected_ok=False
                )
                self.assertIn(
                    result["data"]["error_code"],
                    {"path_traversal", "outside_workspace"},
                )
                self.assertNotIn("rows", result["data"])
                self.assertNotIn("columns", result["data"])

        inside = self.write_text("inside.csv", "a,b\n1,2\n")
        absolute = self.assert_result(
            self.read({"path": str(inside)}), expected_ok=True
        )
        self.assertEqual(absolute["data"]["path"], "inside.csv")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 创建符号链接验证拒绝路径")
    def test_symlink_rejected(self) -> None:
        """指向根内/根外的符号链接都拒绝；系统不允许创建时跳过。"""
        target = self.write_text("real.csv", "a,b\n1,2\n")
        link = self.root / "link.csv"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")
        self.addCleanup(lambda: link.exists() and link.unlink())

        result = self.assert_result(self.read({"path": "link.csv"}), expected_ok=False)
        self.assertEqual(result["data"]["error_code"], "link_rejected")

    def test_junction_rejected(self) -> None:
        """Windows junction 指向根外目录时拒绝；无法创建时跳过。"""
        outside = self.root.parent / f"{self.root.name}-linked-dir"
        outside.mkdir()
        self.addCleanup(shutil.rmtree, str(outside), True)
        (outside / "secret.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        if os.name != "nt":
            self.skipTest("junction 仅存在于 Windows")
        junction = self.root / "linked"
        try:
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            self.skipTest(f"当前环境无法创建 junction：{exc}")
        if completed.returncode != 0 or not junction.exists():
            self.skipTest("当前环境无法创建 junction")
        self.addCleanup(lambda: junction.exists() and os.rmdir(junction))

        result = self.assert_result(
            self.read({"path": "linked/secret.csv"}), expected_ok=False
        )
        self.assertEqual(result["data"]["error_code"], "link_rejected")

    def test_pdf_extracts_simple_text(self) -> None:
        """未压缩 PDF 的 ``(...) Tj`` 被抽取为文本。"""
        self.write_bytes("hello.pdf", pdf_with_text("Hello attachment"))
        result = self.assert_result(self.read({"path": "hello.pdf"}), expected_ok=True)
        data = result["data"]
        self.assertEqual(data["format"], "pdf")
        self.assertIn("Hello attachment", data["text"])
        self.assertFalse(data["truncated"])
        self.assertFalse(data["vision_supported"])

    def test_pdf_flate_stream_and_operators(self) -> None:
        """FlateDecode 内容流的 Tj/TJ 与转义/十六进制字符串都能抽取。"""
        content = (
            b"BT /F1 12 Tf 72 720 Td (First line) Tj 0 -14 Td "
            b"[(Second ) -250 (line)] TJ "
            b"(A \\(B\\) \\\\ C) Tj <48656C6C6F> Tj ET"
        )
        self.write_bytes("compressed.pdf", make_pdf(content, compress=True))
        result = self.assert_result(
            self.read({"path": "compressed.pdf"}), expected_ok=True
        )
        text = result["data"]["text"]
        self.assertIn("First line", text)
        self.assertIn("Second", text)
        self.assertIn("line", text)
        self.assertIn("A (B) \\ C", text)
        self.assertIn("Hello", text)

    def test_pdf_inflate_bomb_is_bounded(self) -> None:
        """15KB 级压缩流膨胀到 16MB 时必须 fail-fast，且不物化完整输出。"""
        expanded = 16 * 1024 * 1024
        bomb = make_pdf_with_streams([b"\x00" * expanded])
        self.assertLess(len(bomb), 20 * 1024, "测试夹具应压缩到 20KB 以内")
        self.write_bytes("bomb.pdf", bomb)

        tracemalloc.start()
        try:
            result = self.assert_result(
                self.read({"path": "bomb.pdf"}), expected_ok=False
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(result["data"]["error_code"], "pdf_too_large")
        self.assertNotIn("text", result["data"])
        # 单流上限 2 MiB；若先解压完整 16MB，峰值会远高于 8 MiB。
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_pdf_multi_stream_aggregate_limit(self) -> None:
        """多个合规小流累计超过 8 MiB 时整体拒绝。"""
        chunk = b"\x00" * (1024 * 1024)
        self.write_bytes("aggregate.pdf", make_pdf_with_streams([chunk] * 9))
        result = self.assert_result(
            self.read({"path": "aggregate.pdf"}), expected_ok=False
        )
        self.assertEqual(result["data"]["error_code"], "pdf_too_large")
        self.assertEqual(result["data"].get("detail"), "inflated_total_limit")
        self.assertEqual(
            result["data"]["max_inflated_bytes_total"],
            attachment_tool.PDF_MAX_INFLATED_BYTES_TOTAL,
        )

    def test_pdf_stream_count_limit(self) -> None:
        """内容流数量超过 64 时拒绝，避免扫描/抽取开销无上限。"""
        streams = [b"BT (x) Tj ET" for _ in range(attachment_tool.PDF_MAX_STREAMS + 1)]
        self.write_bytes("many-streams.pdf", make_pdf_with_streams(streams))
        result = self.assert_result(
            self.read({"path": "many-streams.pdf"}), expected_ok=False
        )
        self.assertEqual(result["data"]["error_code"], "pdf_too_large")
        self.assertEqual(result["data"].get("detail"), "stream_count_limit")

    def test_pdf_max_chars_truncation(self) -> None:
        """PDF 文本遵守 max_chars 并标记 truncated。"""
        long_text = "x" * 100
        self.write_bytes("long.pdf", pdf_with_text(long_text))
        result = self.assert_result(
            self.read({"path": "long.pdf", "max_chars": 10}), expected_ok=True
        )
        data = result["data"]
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["text"]), 10)
        self.assertEqual(data["total_chars"], 100)

    def test_pdf_encrypted_and_malformed_fail_honestly(self) -> None:
        """加密、损坏、扫描件都返回 pdf_text_unsupported，不编造文本。"""
        self.write_bytes("encrypted.pdf", pdf_with_text("secret", encrypt=True))
        self.write_bytes("broken.pdf", b"%PDF-1.4\nno content streams here\n")
        scanned = b"q 612 0 0 792 0 0 cm /Im0 Do Q"
        self.write_bytes("scanned.pdf", make_pdf(scanned))

        encrypted = self.assert_result(
            self.read({"path": "encrypted.pdf"}), expected_ok=False
        )
        self.assertEqual(encrypted["data"]["error_code"], "pdf_text_unsupported")
        self.assertEqual(encrypted["data"].get("detail"), "encrypted")
        self.assertNotIn("text", encrypted["data"])

        for name in ("broken.pdf", "scanned.pdf"):
            with self.subTest(name=name):
                result = self.assert_result(
                    self.read({"path": name}), expected_ok=False
                )
                self.assertEqual(result["data"]["error_code"], "pdf_text_unsupported")
                self.assertNotIn("text", result["data"])

    def test_pdf_non_pdf_content_is_unsupported(self) -> None:
        """扩展名为 .pdf 但文件头不是 PDF 时如实报告无法抽取文本。"""
        self.write_text("fake.pdf", "this is not a pdf")
        result = self.assert_result(self.read({"path": "fake.pdf"}), expected_ok=False)
        self.assertEqual(result["data"]["error_code"], "pdf_text_unsupported")
        self.assertEqual(result["data"].get("detail"), "invalid_header")

    def test_image_headers(self) -> None:
        """五种图像只返回文件头宽高，并显式标记无视觉/无 OCR。"""
        fixtures = {
            "image.png": (png_bytes(123, 45), 123, 45, "png"),
            "image.jpg": (jpeg_bytes(640, 480), 640, 480, "jpeg"),
            "image.gif": (gif_bytes(64, 32), 64, 32, "gif"),
            "image.bmp": (bmp_bytes(200, 100), 200, 100, "bmp"),
            "image.webp": (webp_bytes(300, 150), 300, 150, "webp"),
            "lossy.webp": (webp_vp8_bytes(320, 240), 320, 240, "webp"),
            "lossless.webp": (webp_vp8l_bytes(160, 90), 160, 90, "webp"),
        }
        for name, (payload, width, height, fmt) in fixtures.items():
            with self.subTest(name=name):
                self.write_bytes(name, payload)
                result = self.assert_result(self.read({"path": name}), expected_ok=True)
                data = result["data"]
                self.assertEqual(data["format"], fmt)
                self.assertEqual(data["width"], width)
                self.assertEqual(data["height"], height)
                self.assertFalse(data["vision_supported"])
                self.assertFalse(data["ocr"])
                self.assertNotIn("text", data)

    def test_malformed_and_mismatched_image(self) -> None:
        """坏文件头或扩展名与内容不符时返回 invalid_image。"""
        self.write_bytes("broken.png", b"\x89PNG\r\n\x1a\n" + b"garbage")
        self.write_bytes("mismatch.jpg", png_bytes(10, 10))
        for name in ("broken.png", "mismatch.jpg"):
            with self.subTest(name=name):
                result = self.assert_result(
                    self.read({"path": name}), expected_ok=False
                )
                self.assertEqual(result["data"]["error_code"], "invalid_image")
                self.assertNotIn("width", result["data"])

    def test_unknown_and_executable_types(self) -> None:
        """未知类型/可执行文件返回 unsupported_type，不转储内容。"""
        self.write_text("notes.txt", "plain text")
        self.write_bytes("program.exe", b"MZ" + b"\x00" * 64)
        for name, expected_format in (("notes.txt", "unknown"), ("program.exe", "executable")):
            with self.subTest(name=name):
                result = self.assert_result(
                    self.read({"path": name}), expected_ok=False
                )
                data = result["data"]
                self.assertEqual(data["error_code"], "unsupported_type")
                self.assertEqual(data["format"], expected_format)
                for key in ("text", "rows", "columns", "content", "preview"):
                    self.assertNotIn(key, data)

    def test_max_chars_limit(self) -> None:
        """max_chars 非正整数被拒绝，超过上限按上限收敛。"""
        self.write_bytes("hello.pdf", pdf_with_text("Hello"))
        for value in (0, -1, True, "10"):
            with self.subTest(value=value):
                result = self.assert_result(
                    self.read({"path": "hello.pdf", "max_chars": value}),
                    expected_ok=False,
                )
                self.assertEqual(result["data"]["error_code"], "invalid_params")
        capped = self.assert_result(
            self.read(
                {"path": "hello.pdf", "max_chars": attachment_tool.MAX_CHARS_LIMIT + 1}
            ),
            expected_ok=True,
        )
        self.assertEqual(capped["data"]["max_chars"], attachment_tool.MAX_CHARS_LIMIT)
        boundary = self.assert_result(
            self.read(
                {"path": "hello.pdf", "max_chars": attachment_tool.MAX_CHARS_LIMIT}
            ),
            expected_ok=True,
        )
        self.assertEqual(boundary["data"]["max_chars"], attachment_tool.MAX_CHARS_LIMIT)

    def test_missing_file_and_directory(self) -> None:
        """不存在与目录路径分别诚实失败。"""
        missing = self.assert_result(
            self.read({"path": "missing.csv"}), expected_ok=False
        )
        self.assertEqual(missing["data"]["error_code"], "file_not_found")

        self.root.joinpath("folder").mkdir()
        directory = self.assert_result(
            self.read({"path": "folder"}), expected_ok=False
        )
        self.assertEqual(directory["data"]["error_code"], "not_a_file")


if __name__ == "__main__":
    unittest.main()
