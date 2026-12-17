"""M5 本地 DOCX/XLSX 安全子集：只解析基本段落/表格与工作表单元格。

本模块只用标准库（``zipfile`` + ``xml.etree.ElementTree``），不依赖
python-docx / openpyxl / defusedxml，也不发起网络请求或调用模型。支持范围
刻意保持最小、可审计：

- DOCX：读取 ``word/document.xml`` 中 body 下的段落与简单表格；生成最小
  DOCX（段落 + 表格行）后可由本模块立即读回。不保留样式、图片、页眉页脚、
  批注、域、修订或任何复杂排版。
- XLSX：读取 ``xl/workbook.xml``、``xl/_rels/workbook.xml.rels``、
  ``xl/sharedStrings.xml`` 与 ``xl/worksheets/sheet*.xml`` 的工作表名称和
  单元格值；生成最小 XLSX（内联字符串 + 数字/布尔）后可由本模块立即读回。
  不计算公式、不保留样式、合并单元格、图表、数据透视表或宏。

安全约束（全部由本模块强制）：

- 读写路径必须落在 :func:`agent.config.workspace_root` 内；拒绝 ``..``
  穿越、根外绝对路径、符号链接与 Windows 联接点（junction）。
- 输入文件大小、ZIP 条目数、单条目解压大小、全部条目解压总量、压缩比都
  有硬上限；超限直接失败，不做“尽量解析”。
- ZIP 条目名拒绝穿越、绝对路径、反斜杠、重复名称与符号链接条目；拒绝
  加密条目、``vbaProject.bin`` 宏与外部关系（``TargetMode="External"`` 或
  带 URI scheme 的 Target）。
- 解析任何 XML 前先拒绝 ``<!DOCTYPE`` / ``<!ENTITY``，避免 DTD/XXE 与实体
  膨胀；ElementTree 本身不联网。
- 写出时先写同目录临时文件，完整写入并 ``fsync`` 后才原子提交；输出路径
  必须不存在（不覆盖已有文件），失败会删除临时文件，不留下半截产物。

统一返回 ``{"ok": bool, "data": dict, "message": str}``，失败带
``data["error_code"]`` 与 ``side_effect_state``。本模块精度有限，不声称与
Office 往返一致，也不支持 OCR。
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import posixpath
import re
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from agent import config as _config
from agent import file_history as _file_history

from . import fail, ok, validate_params
from .path_safety import is_link_like as _is_link_like

# ---------------------------------------------------------------------------
# 硬上限：先看大小再看内容，任何一步超限都直接失败。
# ---------------------------------------------------------------------------

# 输入文件（压缩后的 .docx/.xlsx）最大 10 MiB。
MAX_OFFICE_BYTES = 10 * 1024 * 1024
# ZIP 条目数量上限。
MAX_ZIP_ENTRIES = 256
# 单个条目解压后最大 8 MiB。
MAX_ENTRY_UNCOMPRESSED = 8 * 1024 * 1024
# 全部条目解压后合计最大 32 MiB。
MAX_TOTAL_UNCOMPRESSED = 32 * 1024 * 1024
# 单条目压缩比上限（解压大小 / 压缩大小）；存储型条目压缩比为 1。
MAX_COMPRESSION_RATIO = 500

# 解析结果数量上限：超过时 DOCX 截断并置 truncated=true，XLSX 直接失败，
# 避免把超大稀疏表扩成巨大的 Python 列表。
MAX_DOCX_PARAGRAPHS = 10000
MAX_DOCX_TABLES = 100
MAX_DOCX_TABLE_ROWS = 50000
MAX_DOCX_TABLE_CELLS = 100000
MAX_SHEETS = 64
MAX_ROWS = 20000
MAX_COLUMNS = 256
MAX_CELLS = 200000
MAX_CELL_TEXT = 32767
MAX_SHEET_NAME = 31

# 生成文档时的 ZIP 时间戳固定为 1980-01-01，避免同内容输出无谓漂移。
_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

_CT_DOCX_MAIN = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
_CT_XLSX_WORKBOOK = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
_CT_XLSX_WORKSHEET = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
_REL_OFFICE_DOCUMENT = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
)
_REL_WORKSHEET = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
)

_DTD_OR_ENTITY_RE = re.compile(br"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_EXTERNAL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INTEGER_TEXT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_TEXT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SHEET_NAME_INVALID_RE = re.compile(r"[\[\]:*?/\\]")


class _OfficeError(Exception):
    """内部失败：携带机器可读错误码与可选的 JSON 可序列化细节。"""

    def __init__(self, code: str, message: str, **detail: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def _failure(code: str, message: str, **detail: object) -> dict:
    """构造失败返回；失败一律表示没有产生任何写入副作用。"""
    data: dict[str, object] = {"error_code": code, "side_effect_state": "none"}
    data.update(detail)
    return fail(message, data)


def _office_failure(exc: _OfficeError, *, path: str, fmt: str) -> dict:
    """把内部错误转成统一失败；内部细节可覆盖默认 path/format。"""
    detail: dict[str, object] = {"path": path, "format": fmt}
    detail.update(exc.detail)
    return _failure(exc.code, exc.message, **detail)


# ---------------------------------------------------------------------------
# 工作区路径与有界读取
# ---------------------------------------------------------------------------


def _workspace_root() -> Path:
    """返回安全根：``config.workspace_root()``，不可用时回退当前目录。"""
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()




def _relative(path: Path) -> str:
    """返回相对安全根的 posix 风格路径。"""
    try:
        return path.relative_to(_workspace_root()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return str(path)


def _resolve_in_root(raw_path: object) -> tuple[Path, str]:
    """把路径解析到工作区内；返回 (绝对路径, 展示路径) 或抛 ``_OfficeError``。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise _OfficeError("invalid_params", "path 必须是非空字符串")
    raw_path = raw_path.strip()
    if "\x00" in raw_path:
        raise _OfficeError("invalid_path", "路径包含 NUL 字符，拒绝操作")

    parts = Path(raw_path).parts
    if ".." in parts:
        raise _OfficeError("path_traversal", "检测到路径穿越（..），拒绝操作")

    root = _workspace_root()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    else:
        try:
            candidate = Path(os.path.normpath(str(candidate)))
        except (OSError, ValueError) as exc:
            raise _OfficeError("invalid_path", f"路径解析失败：{exc}") from exc

    unrestricted = _config.workspace_unrestricted()
    if unrestricted:
        anchor = Path(candidate.anchor) if candidate.anchor else Path(candidate.parts[0])
        try:
            relative_parts = candidate.relative_to(anchor).parts
        except ValueError:
            relative_parts = candidate.parts
        cursor = anchor
    else:
        try:
            relative_parts = candidate.relative_to(root).parts
        except ValueError as exc:
            raise _OfficeError(
                "outside_workspace", "目标路径超出工作区根目录，拒绝操作"
            ) from exc
        cursor = root

    # 逐级检查已存在的组件，拒绝符号链接/junction，即使它指向根内。
    for part in relative_parts:
        cursor = cursor / part
        if _is_link_like(cursor):
            raise _OfficeError(
                "link_rejected", "路径包含符号链接或联接点（symlink/junction），拒绝操作"
            )

    try:
        target = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise _OfficeError("invalid_path", f"路径解析失败：{exc}") from exc

    try:
        inside = target.is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        inside = False
    if not inside and not unrestricted:
        raise _OfficeError(
            "outside_workspace", "解析后的目标路径超出工作区根目录，拒绝操作"
        )
    return target, _relative(target)


def _same_file_identity(before: os.stat_result, after: os.stat_result) -> bool | None:
    """比较路径 stat 与已打开句柄 fstat 的卷/文件索引。"""
    before_ino = getattr(before, "st_ino", 0)
    after_ino = getattr(after, "st_ino", 0)
    if not before_ino or not after_ino:
        return None
    return (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)


def _opened_final_path(fd: int) -> str | None:
    """返回已打开句柄的真实路径；平台无法可靠取得时返回 None。"""
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            if handle == -1:
                return None
            buffer = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
                ctypes.c_void_p(handle), buffer, len(buffer), 0
            )
            if not length or length >= len(buffer):
                return None
            value = buffer.value
            if value.startswith("\\\\?\\UNC\\"):
                value = "\\\\" + value[len("\\\\?\\UNC\\") :]
            elif value.startswith("\\\\?\\"):
                value = value[len("\\\\?\\") :]
            return value
        except (AttributeError, OSError, ValueError):
            return None
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _opened_path_inside_root(fd: int) -> bool | None:
    """检查句柄真实路径是否仍在工作区内；无法取得时返回 None。"""
    final_path = _opened_final_path(fd)
    if final_path is None:
        return None
    if _config.workspace_unrestricted():
        return True
    try:
        candidate = Path(final_path)
        return candidate.resolve().is_relative_to(_workspace_root())
    except (OSError, RuntimeError, ValueError):
        return None


def _read_file_bounded(target: Path, display_path: str) -> bytes:
    """用一个句柄有界读取输入文件；拒绝链接、非普通文件与超限文件。"""
    try:
        before = os.lstat(target)
    except FileNotFoundError as exc:
        raise _OfficeError("file_not_found", f"文件不存在：{display_path}") from exc
    except OSError as exc:
        raise _OfficeError("read_failed", f"读取文件信息失败：{exc}") from exc

    if stat.S_ISLNK(before.st_mode) or _is_link_like(target):
        raise _OfficeError("link_rejected", "输入路径是符号链接，拒绝读取")
    if not stat.S_ISREG(before.st_mode):
        raise _OfficeError("not_a_file", f"路径不是普通文件：{display_path}")
    if before.st_size > MAX_OFFICE_BYTES:
        raise _OfficeError(
            "file_too_large",
            f"Office 文件超过大小上限（{MAX_OFFICE_BYTES} 字节），拒绝读取",
            bytes=before.st_size,
        )

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(target, flags)
    except OSError as exc:
        raise _OfficeError("read_failed", f"打开文件失败：{exc}") from exc

    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if stat.S_ISLNK(info.st_mode) or _is_link_like(target):
                raise _OfficeError("link_rejected", "输入路径是符号链接，拒绝读取")
            if not stat.S_ISREG(info.st_mode):
                raise _OfficeError("not_a_file", f"路径不是普通文件：{display_path}")
            if info.st_size > MAX_OFFICE_BYTES:
                raise _OfficeError(
                    "file_too_large",
                    f"Office 文件超过大小上限（{MAX_OFFICE_BYTES} 字节），拒绝读取",
                    bytes=info.st_size,
                )
            identity = _same_file_identity(before, info)
            inside = _opened_path_inside_root(handle.fileno())
            if identity is False or inside is False:
                raise _OfficeError(
                    "containment_unverified",
                    "文件在验证后已被替换或位于工作区外，拒绝读取",
                )
            if identity is not True and inside is not True:
                raise _OfficeError(
                    "containment_unverified",
                    "无法确认打开的文件仍在工作区内，拒绝读取",
                )
            data = handle.read(MAX_OFFICE_BYTES + 1)
    except _OfficeError:
        raise
    except OSError as exc:
        raise _OfficeError("read_failed", f"读取文件失败：{exc}") from exc

    if len(data) > MAX_OFFICE_BYTES:
        raise _OfficeError(
            "file_too_large",
            f"Office 文件超过大小上限（{MAX_OFFICE_BYTES} 字节），拒绝读取",
            bytes=len(data),
        )
    return data


# ---------------------------------------------------------------------------
# ZIP 安全层
# ---------------------------------------------------------------------------


def _local_name(tag: object) -> str:
    """返回 XML 标签的 local name（兼容带/不带命名空间）。"""
    text = str(tag)
    return text.rsplit("}", 1)[-1] if "}" in text else text


def _validate_zip_name(name: str) -> str:
    """校验单个 ZIP 条目名；返回规范化名称或抛 ``_OfficeError``。"""
    if not name:
        raise _OfficeError("zip_invalid_name", "ZIP 包含空条目名")
    if "\x00" in name:
        raise _OfficeError("zip_invalid_name", "ZIP 条目名包含 NUL 字符")
    if "\\" in name:
        raise _OfficeError("zip_traversal", "ZIP 条目名包含反斜杠，拒绝解析")
    if name.startswith("/") or name.startswith("//"):
        raise _OfficeError("zip_absolute_entry", f"ZIP 条目使用绝对路径：{name}")
    if re.match(r"^[A-Za-z]:", name):
        raise _OfficeError("zip_absolute_entry", f"ZIP 条目使用盘符绝对路径：{name}")
    if ".." in PurePosixPath(name).parts:
        raise _OfficeError("zip_traversal", f"ZIP 条目包含路径穿越：{name}")

    stripped = name.rstrip("/")
    normalized = posixpath.normpath(stripped or name)
    if normalized != stripped:
        raise _OfficeError("zip_invalid_name", f"ZIP 条目名未规范化：{name}")
    if normalized in ("", "."):
        raise _OfficeError("zip_invalid_name", f"ZIP 条目名为空：{name}")
    return normalized


def _zip_error(exc: BaseException) -> _OfficeError:
    """把 zipfile 异常收敛成统一失败。"""
    return _OfficeError("invalid_zip", f"ZIP 结构无效：{exc}")


def _read_zip_entry(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    display: str,
    max_bytes: int = MAX_ENTRY_UNCOMPRESSED,
) -> bytes:
    """按中央目录大小与硬上限有界读取一个 ZIP 条目。"""
    if info.file_size > max_bytes:
        raise _OfficeError(
            "zip_entry_too_large",
            f"ZIP 条目解压后超过上限：{display}（{info.file_size} 字节）",
            entry=display,
            uncompressed_bytes=info.file_size,
            limit=max_bytes,
        )
    try:
        with archive.open(info) as handle:
            data = handle.read(max_bytes + 1)
    except (
        zipfile.BadZipFile,
        RuntimeError,
        NotImplementedError,
        OSError,
        EOFError,
    ) as exc:
        raise _zip_error(exc) from exc
    if len(data) > max_bytes:
        raise _OfficeError(
            "zip_entry_too_large",
            f"ZIP 条目解压后超过上限：{display}",
            entry=display,
            limit=max_bytes,
        )
    if len(data) != info.file_size:
        raise _OfficeError(
            "invalid_zip",
            f"ZIP 条目大小与中央目录不一致：{display}",
            entry=display,
        )
    return data


def _reject_non_utf8_xml(data: bytes, part: str) -> None:
    """拒绝 UTF-16/UTF-32 XML，避免用字节模式绕过 DTD 扫描。"""
    if data.startswith(
        (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")
    ):
        raise _OfficeError(
            "xml_encoding_rejected",
            f"仅支持 UTF-8 XML 部件，拒绝 UTF-16/UTF-32：{part}",
            part=part,
        )
    if b"\x00" in data[:4]:
        raise _OfficeError(
            "xml_encoding_rejected",
            f"XML 部件疑似 UTF-16/UTF-32 编码，拒绝解析：{part}",
            part=part,
        )


def _parse_xml(data: bytes, part: str) -> ET.Element:
    """拒绝 DTD/实体与非 UTF-8 编码后用 ElementTree 解析 XML。"""
    _reject_non_utf8_xml(data, part)
    if _DTD_OR_ENTITY_RE.search(data):
        raise _OfficeError(
            "xml_dtd_rejected",
            f"XML 部件包含 DOCTYPE/ENTITY，拒绝解析：{part}",
            part=part,
        )
    parser = ET.XMLParser()
    try:
        return ET.fromstring(data, parser=parser)
    except (ET.ParseError, ValueError) as exc:
        raise _OfficeError(
            "invalid_xml", f"XML 解析失败：{part}（{exc}）", part=part
        ) from exc


def _looks_external_relationship(target: str) -> bool:
    """判断关系 Target 是否指向包外资源。"""
    value = target.strip()
    if not value:
        return False
    if value.startswith("//") or value.startswith("\\\\"):
        return True
    return bool(_EXTERNAL_SCHEME_RE.match(value))


def _scan_xml_declarations(
    archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]
) -> None:
    """在解析前扫描全部 XML 部件，拒绝任何 DTD/实体声明。"""
    for name, info in entries.items():
        if not name.casefold().endswith(".xml"):
            continue
        data = _read_zip_entry(archive, info, display=name)
        _reject_non_utf8_xml(data, name)
        if _DTD_OR_ENTITY_RE.search(data):
            raise _OfficeError(
                "xml_dtd_rejected",
                f"XML 部件包含 DOCTYPE/ENTITY，拒绝解析：{name}",
                part=name,
            )


def _check_relationships(
    archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]
) -> None:
    """检查全部 ``.rels``：拒绝外部关系与其中出现的 DTD/实体。"""
    for name, info in entries.items():
        if not name.casefold().endswith(".rels"):
            continue
        data = _read_zip_entry(archive, info, display=name)
        root = _parse_xml(data, name)
        for relationship in root.iter():
            if _local_name(relationship.tag) != "Relationship":
                continue
            mode = (relationship.get("TargetMode") or "").strip().casefold()
            target = relationship.get("Target") or ""
            if mode == "external" or _looks_external_relationship(target):
                raise _OfficeError(
                    "external_relationship",
                    f"拒绝外部关系（external relationship）：{name} -> {target}",
                    part=name,
                    target=target,
                )


def _open_archive(data: bytes) -> tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo]]:
    """校验 ZIP 级安全约束并返回归档与名称映射。"""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
        raise _zip_error(exc) from exc

    try:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise _OfficeError(
                "zip_too_many_entries",
                f"ZIP 条目数量超过上限（{len(infos)} > {MAX_ZIP_ENTRIES}）",
                entries=len(infos),
                limit=MAX_ZIP_ENTRIES,
            )

        entries: dict[str, zipfile.ZipInfo] = {}
        folded: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            normalized = _validate_zip_name(info.filename)
            key = normalized.casefold()
            if key in folded:
                raise _OfficeError(
                    "zip_duplicate_entry", f"ZIP 存在重复条目：{normalized}"
                )
            folded.add(key)
            entries[normalized] = info

            if info.flag_bits & 0x1:
                raise _OfficeError(
                    "zip_encrypted", f"ZIP 条目已加密，拒绝解析：{normalized}"
                )

            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise _OfficeError(
                    "zip_symlink", f"ZIP 包含符号链接条目，拒绝解析：{normalized}"
                )

            lowered = normalized.casefold()
            if lowered.endswith("vbaproject.bin") or "vbaproject" in lowered:
                raise _OfficeError(
                    "macro_rejected",
                    f"文档包含 VBA 宏（vbaProject.bin），拒绝解析：{normalized}",
                    entry=normalized,
                )

            size = info.file_size
            if size < 0:
                raise _OfficeError("invalid_zip", f"ZIP 条目大小无效：{normalized}")
            if size > MAX_ENTRY_UNCOMPRESSED:
                raise _OfficeError(
                    "zip_entry_too_large",
                    f"ZIP 条目解压后超过上限：{normalized}（{size} 字节）",
                    entry=normalized,
                    uncompressed_bytes=size,
                    limit=MAX_ENTRY_UNCOMPRESSED,
                )
            total_uncompressed += size
            if total_uncompressed > MAX_TOTAL_UNCOMPRESSED:
                raise _OfficeError(
                    "zip_total_too_large",
                    f"ZIP 全部条目解压后超过上限（>{MAX_TOTAL_UNCOMPRESSED} 字节）",
                    uncompressed_bytes=total_uncompressed,
                    limit=MAX_TOTAL_UNCOMPRESSED,
                )
            compressed = max(info.compress_size, 1)
            if size > 0 and size / compressed > MAX_COMPRESSION_RATIO:
                raise _OfficeError(
                    "zip_ratio_exceeded",
                    f"ZIP 条目压缩比超过上限：{normalized}"
                    f"（{size} / {info.compress_size}）",
                    entry=normalized,
                    ratio=round(size / compressed, 2),
                    limit=MAX_COMPRESSION_RATIO,
                )

        _scan_xml_declarations(archive, entries)
        _check_relationships(archive, entries)
        return archive, entries
    except Exception:
        archive.close()
        raise


# ---------------------------------------------------------------------------
# DOCX 读取
# ---------------------------------------------------------------------------


def _docx_paragraph_text(paragraph: ET.Element) -> str:
    """按文档顺序拼接段落中的文本、制表符与换行。"""
    pieces: list[str] = []
    for node in paragraph.iter():
        local = _local_name(node.tag)
        if local == "t":
            pieces.append(node.text or "")
        elif local == "tab":
            pieces.append("\t")
        elif local in ("br", "cr"):
            pieces.append("\n")
        elif local == "noBreakHyphen":
            pieces.append("-")
    return "".join(pieces)


def _docx_cell_text(cell: ET.Element) -> str:
    """把一个表格单元格内的段落用换行拼接。"""
    parts = [
        _docx_paragraph_text(node)
        for node in cell.iter()
        if _local_name(node.tag) == "p"
    ]
    return "\n".join(parts)


def _docx_blocks(container: ET.Element):
    """迭代 body 下的段落/表格，穿透常见内容控件包装。"""
    for child in container:
        local = _local_name(child.tag)
        if local == "p":
            yield "p", child
        elif local == "tbl":
            yield "tbl", child
        elif local in ("sdt", "sdtContent", "customXml", "smartTag"):
            yield from _docx_blocks(child)


def _read_docx(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]) -> dict:
    """读取 DOCX 的段落与简单表格。"""
    info = entries.get("word/document.xml")
    if info is None:
        raise _OfficeError(
            "missing_part", "DOCX 缺少 word/document.xml", part="word/document.xml"
        )
    root = _parse_xml(
        _read_zip_entry(archive, info, display="word/document.xml"),
        "word/document.xml",
    )

    body = next((node for node in root if _local_name(node.tag) == "body"), None)
    if body is None:
        raise _OfficeError("invalid_docx", "word/document.xml 缺少 body")

    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    table_rows_total = 0
    table_cells_total = 0
    truncated = False

    for kind, element in _docx_blocks(body):
        if kind == "p":
            if len(paragraphs) >= MAX_DOCX_PARAGRAPHS:
                truncated = True
                break
            paragraphs.append(_docx_paragraph_text(element))
            continue

        if len(tables) >= MAX_DOCX_TABLES:
            truncated = True
            break
        table: list[list[str]] = []
        for row in element:
            if _local_name(row.tag) != "tr":
                continue
            if (
                table_rows_total >= MAX_DOCX_TABLE_ROWS
                or table_cells_total >= MAX_DOCX_TABLE_CELLS
            ):
                truncated = True
                break
            cells: list[str] = []
            for cell in row:
                if _local_name(cell.tag) != "tc":
                    continue
                if table_cells_total >= MAX_DOCX_TABLE_CELLS:
                    truncated = True
                    break
                cells.append(_docx_cell_text(cell))
                table_cells_total += 1
            table.append(cells)
            table_rows_total += 1
        tables.append(table)
        if truncated:
            break

    return {
        "paragraphs": paragraphs,
        "tables": tables,
        "paragraph_count": len(paragraphs),
        "table_count": len(tables),
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# XLSX 读取
# ---------------------------------------------------------------------------


def _attr_local(element: ET.Element, name: str) -> str | None:
    """按 local name 读取属性（兼容不同的 r: 前缀）。"""
    for key, value in element.attrib.items():
        if _local_name(key) == name:
            return value
    return None


def _column_index(reference: str) -> int:
    """把 ``A1`` / ``$AA$3`` 的列部分转成 1 基列号。"""
    letters = 0
    seen = False
    for char in reference.lstrip("$"):
        if char == "$":
            continue
        if "A" <= char <= "Z":
            letters = letters * 26 + (ord(char) - ord("A") + 1)
            seen = True
        elif "a" <= char <= "z":
            letters = letters * 26 + (ord(char) - ord("a") + 1)
            seen = True
        else:
            break
    if not seen:
        raise _OfficeError("invalid_xlsx", f"单元格引用无效：{reference}")
    return letters


def _row_index_from_reference(reference: str) -> int | None:
    """提取单元格引用中的行号；无行号时返回 None。"""
    match = re.search(r"(\d+)$", reference)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _shared_strings(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]) -> list[str]:
    """读取 sharedStrings.xml；缺失时返回空表。"""
    info = entries.get("xl/sharedStrings.xml")
    if info is None:
        return []
    root = _parse_xml(
        _read_zip_entry(archive, info, display="xl/sharedStrings.xml"),
        "xl/sharedStrings.xml",
    )
    values: list[str] = []
    for si in root.iter():
        if _local_name(si.tag) != "si":
            continue
        pieces = [
            node.text or ""
            for node in si.iter()
            if _local_name(node.tag) == "t"
        ]
        text = "".join(pieces)
        if len(text) > MAX_CELL_TEXT:
            raise _OfficeError(
                "limits_exceeded",
                f"共享字符串超过单元格长度上限（{MAX_CELL_TEXT} 字符）",
            )
        values.append(text)
        if len(values) > MAX_CELLS:
            raise _OfficeError(
                "limits_exceeded", "共享字符串数量超过上限", limit=MAX_CELLS
            )
    return values


def _cell_value(cell: ET.Element, shared: list[str]) -> object:
    """把一个 ``<c>`` 转成 Python 值；空单元格返回 None。"""
    cell_type = (cell.get("t") or "n").strip()
    value_node = None
    inline_node = None
    for child in cell:
        local = _local_name(child.tag)
        if local == "v":
            value_node = child
        elif local == "is":
            inline_node = child

    raw = (value_node.text or "") if value_node is not None else None

    if cell_type == "s":
        if raw is None or not raw.strip():
            return None
        try:
            index = int(raw.strip())
        except ValueError as exc:
            raise _OfficeError(
                "invalid_xlsx", f"共享字符串索引不是整数：{raw}"
            ) from exc
        if index < 0 or index >= len(shared):
            raise _OfficeError(
                "invalid_shared_string",
                f"共享字符串索引越界：{index}（共 {len(shared)} 项）",
                index=index,
            )
        return shared[index]

    if cell_type == "inlineStr":
        if inline_node is None:
            return ""
        return "".join(
            node.text or ""
            for node in inline_node.iter()
            if _local_name(node.tag) == "t"
        )

    if raw is None:
        return None

    if cell_type == "b":
        lowered = raw.strip().casefold()
        if lowered in ("1", "true"):
            return True
        if lowered in ("0", "false"):
            return False
        return raw

    if cell_type in ("str", "e", "d"):
        return raw

    text = raw.strip()
    if not text:
        return None
    if _INTEGER_TEXT_RE.match(text):
        try:
            return int(text)
        except ValueError:
            return text
    if _FLOAT_TEXT_RE.match(text):
        try:
            number = float(text)
        except (ValueError, OverflowError):
            return text
        return number if math.isfinite(number) else text
    return raw


def _resolve_package_target(target: str, *, base: str) -> str:
    """把关系 Target 解析成包内绝对部件名（不使用文件系统）。"""
    value = target.strip()
    if not value:
        raise _OfficeError("invalid_xlsx", "关系 Target 为空")
    if value.startswith("\\\\") or value.startswith("//"):
        raise _OfficeError("external_relationship", f"关系 Target 是网络路径：{target}")
    if _EXTERNAL_SCHEME_RE.match(value):
        raise _OfficeError("external_relationship", f"关系 Target 是外部地址：{target}")
    value = value.replace("\\", "/")
    if value.startswith("/"):
        resolved = posixpath.normpath(value.lstrip("/"))
    else:
        resolved = posixpath.normpath(posixpath.join(base, value))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        raise _OfficeError("invalid_xlsx", f"关系 Target 越界：{target}")
    return resolved


def _workbook_relationships(
    archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]
) -> dict[str, str]:
    """读取 workbook.xml.rels，返回 rId -> 包内部件名。"""
    info = entries.get("xl/_rels/workbook.xml.rels")
    if info is None:
        return {}
    root = _parse_xml(
        _read_zip_entry(archive, info, display="xl/_rels/workbook.xml.rels"),
        "xl/_rels/workbook.xml.rels",
    )
    relationships: dict[str, str] = {}
    for relationship in root.iter():
        if _local_name(relationship.tag) != "Relationship":
            continue
        rel_id = relationship.get("Id")
        target = relationship.get("Target")
        mode = (relationship.get("TargetMode") or "").strip().casefold()
        if mode == "external":
            raise _OfficeError(
                "external_relationship",
                f"工作簿关系指向外部资源：{rel_id} -> {target}",
            )
        if not rel_id or target is None:
            continue
        relationships[rel_id] = _resolve_package_target(target, base="xl")
    return relationships


def _sheet_rows(
    archive: zipfile.ZipFile,
    entries: dict[str, zipfile.ZipInfo],
    part: str,
    shared: list[str],
) -> list[list[object]]:
    """读取一个 worksheet 的单元格，返回按坐标补齐的稠密二维数组。"""
    info = entries.get(part)
    if info is None:
        raise _OfficeError("missing_part", f"XLSX 缺少工作表部件：{part}", part=part)
    root = _parse_xml(_read_zip_entry(archive, info, display=part), part)

    sheet_data = next(
        (node for node in root if _local_name(node.tag) == "sheetData"), None
    )
    if sheet_data is None:
        return []

    values: dict[int, dict[int, object]] = {}
    max_row = 0
    max_column = 0
    cell_count = 0
    sequential_row = 0

    for row in sheet_data:
        if _local_name(row.tag) != "row":
            continue
        row_ref = row.get("r")
        if row_ref is not None:
            try:
                row_number = int(row_ref)
            except ValueError as exc:
                raise _OfficeError(
                    "invalid_xlsx", f"行号不是整数：{row_ref}"
                ) from exc
        else:
            first_reference = next(
                (
                    cell.get("r")
                    for cell in row
                    if _local_name(cell.tag) == "c" and cell.get("r")
                ),
                None,
            )
            referenced_row = (
                _row_index_from_reference(first_reference)
                if first_reference
                else None
            )
            row_number = referenced_row or (sequential_row + 1)
        if row_number < 1:
            raise _OfficeError("invalid_xlsx", f"行号无效：{row_number}")
        if row_number > MAX_ROWS:
            raise _OfficeError(
                "limits_exceeded",
                f"工作表行号超过上限（行 ≤ {MAX_ROWS}）",
                rows=row_number,
            )
        sequential_row = max(sequential_row, row_number)
        max_row = max(max_row, row_number)

        column_cursor = 0
        for cell in row:
            if _local_name(cell.tag) != "c":
                continue
            reference = cell.get("r")
            if reference:
                column = _column_index(reference)
            else:
                column_cursor += 1
                column = column_cursor
            column_cursor = max(column_cursor, column)

            cell_count += 1
            if cell_count > MAX_CELLS:
                raise _OfficeError(
                    "limits_exceeded",
                    f"工作表单元格数量超过上限（>{MAX_CELLS}）",
                    limit=MAX_CELLS,
                )
            if row_number > MAX_ROWS or column > MAX_COLUMNS:
                raise _OfficeError(
                    "limits_exceeded",
                    f"工作表尺寸超过上限（行 ≤ {MAX_ROWS}，列 ≤ {MAX_COLUMNS}）",
                    rows=row_number,
                    columns=column,
                )

            value = _cell_value(cell, shared)
            if value is not None:
                values.setdefault(row_number, {})[column] = value
            max_column = max(max_column, column)

    if max_row == 0 or max_column == 0:
        return []
    if max_row * max_column > MAX_CELLS:
        raise _OfficeError(
            "limits_exceeded",
            f"工作表稠密尺寸超过上限（{max_row}×{max_column} > {MAX_CELLS}）",
            limit=MAX_CELLS,
        )

    rows: list[list[object]] = []
    for row_number in range(1, max_row + 1):
        row_values = values.get(row_number, {})
        rows.append(
            [row_values.get(column) for column in range(1, max_column + 1)]
        )
    return rows


def _read_xlsx(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo]) -> dict:
    """读取工作簿名称与各工作表单元格值。"""
    info = entries.get("xl/workbook.xml")
    if info is None:
        raise _OfficeError(
            "missing_part", "XLSX 缺少 xl/workbook.xml", part="xl/workbook.xml"
        )
    root = _parse_xml(
        _read_zip_entry(archive, info, display="xl/workbook.xml"),
        "xl/workbook.xml",
    )
    rels = _workbook_relationships(archive, entries)
    shared = _shared_strings(archive, entries)

    sheet_defs: list[tuple[str, str | None]] = []
    for node in root.iter():
        if _local_name(node.tag) != "sheet":
            continue
        name = (node.get("name") or "").strip()
        if not name:
            raise _OfficeError("invalid_xlsx", "工作簿包含空工作表名")
        sheet_defs.append((name, _attr_local(node, "id")))

    if len(sheet_defs) > MAX_SHEETS:
        raise _OfficeError(
            "limits_exceeded", f"工作表数量超过上限（{len(sheet_defs)} > {MAX_SHEETS}）"
        )

    fallback_parts = sorted(
        name
        for name in entries
        if name.startswith("xl/worksheets/") and name.endswith(".xml")
    )
    sheets: list[dict] = []
    used_names: set[str] = set()
    for index, (name, rel_id) in enumerate(sheet_defs, start=1):
        if name in used_names:
            raise _OfficeError("invalid_xlsx", f"工作表名重复：{name}")
        used_names.add(name)

        part = rels.get(rel_id or "")
        if part is None and rel_id is None and index <= len(fallback_parts):
            part = fallback_parts[index - 1]
        if part is None:
            candidate = f"xl/worksheets/sheet{index}.xml"
            if candidate in entries:
                part = candidate
        if part is None:
            raise _OfficeError(
                "missing_part", f"找不到工作表部件：{name}", sheet=name
            )

        rows = _sheet_rows(archive, entries, part, shared)
        sheets.append(
            {
                "name": name,
                "rows": rows,
                "row_count": len(rows),
                "column_count": max((len(row) for row in rows), default=0),
            }
        )

    # workbook.xml 没有 sheet 定义时仍列出实际工作表文件，避免静默空结果。
    if not sheet_defs:
        for part in fallback_parts:
            name = part.rsplit("/", 1)[-1]
            rows = _sheet_rows(archive, entries, part, shared)
            sheets.append(
                {
                    "name": name,
                    "rows": rows,
                    "row_count": len(rows),
                    "column_count": max((len(row) for row in rows), default=0),
                }
            )

    return {
        "sheet_names": [sheet["name"] for sheet in sheets],
        "sheets": sheets,
        "sheet_count": len(sheets),
        "truncated": False,
    }


# ---------------------------------------------------------------------------
# 生成 DOCX
# ---------------------------------------------------------------------------


def _xml_escape(text: str) -> str:
    """转义 XML 文本/属性值，并拒绝 XML 1.0 不允许的控制字符。"""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _OfficeError("invalid_text", "文本包含无法编码的字符") from exc
    if _INVALID_XML_CHARS_RE.search(text):
        raise _OfficeError("invalid_text", "文本包含 XML 不允许的控制字符")
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _validate_docx_input(params: dict) -> tuple[list[str], list[list[list[str]]]]:
    """校验并规范化 DOCX 写参数。"""
    paragraphs_raw = params.get("paragraphs", [])
    if paragraphs_raw is None:
        paragraphs_raw = []
    if not isinstance(paragraphs_raw, list):
        raise _OfficeError("invalid_params", "paragraphs 必须是字符串列表")
    if len(paragraphs_raw) > MAX_DOCX_PARAGRAPHS:
        raise _OfficeError(
            "limits_exceeded", f"段落数量超过上限（{MAX_DOCX_PARAGRAPHS}）"
        )
    paragraphs: list[str] = []
    total_text = 0
    for item in paragraphs_raw:
        if not isinstance(item, str):
            raise _OfficeError("invalid_params", "paragraphs 只能包含字符串")
        if len(item) > MAX_CELL_TEXT:
            raise _OfficeError(
                "limits_exceeded", f"段落超过长度上限（{MAX_CELL_TEXT} 字符）"
            )
        _xml_escape(item)
        paragraphs.append(item)
        total_text += len(item.encode("utf-8"))
        if total_text > MAX_TOTAL_UNCOMPRESSED:
            raise _OfficeError(
                "limits_exceeded", "段落文本总量超过上限", limit=MAX_TOTAL_UNCOMPRESSED
            )

    tables_raw = params.get(
        "tables", params.get("table", params.get("table_rows", []))
    )
    if tables_raw is None:
        tables_raw = []
    if not isinstance(tables_raw, list):
        raise _OfficeError("invalid_params", "tables 必须是二维/三维列表")
    # 兼容“直接给单个表格的行”：[["a","b"],["c","d"]]。
    if tables_raw and all(
        isinstance(row, list) for row in tables_raw
    ) and all(
        isinstance(cell, str) for row in tables_raw for cell in row
    ):
        tables_raw = [tables_raw]
    if len(tables_raw) > MAX_DOCX_TABLES:
        raise _OfficeError(
            "limits_exceeded", f"表格数量超过上限（{MAX_DOCX_TABLES}）"
        )
    tables: list[list[list[str]]] = []
    total_cells = 0
    total_rows = 0
    for table in tables_raw:
        if not isinstance(table, list):
            raise _OfficeError("invalid_params", "每个 table 必须是行列表")
        if len(table) > MAX_DOCX_TABLE_ROWS:
            raise _OfficeError(
                "limits_exceeded", f"表格行数超过上限（{MAX_DOCX_TABLE_ROWS}）"
            )
        total_rows += len(table)
        if total_rows > MAX_DOCX_TABLE_ROWS:
            raise _OfficeError(
                "limits_exceeded", f"表格行总数超过上限（{MAX_DOCX_TABLE_ROWS}）"
            )
        rows: list[list[str]] = []
        for row in table:
            if not isinstance(row, list):
                raise _OfficeError("invalid_params", "每个 table row 必须是单元格列表")
            cells: list[str] = []
            for cell in row:
                if not isinstance(cell, str):
                    raise _OfficeError("invalid_params", "表格单元格只能包含字符串")
                if len(cell) > MAX_CELL_TEXT:
                    raise _OfficeError(
                        "limits_exceeded", f"单元格超过长度上限（{MAX_CELL_TEXT} 字符）"
                    )
                _xml_escape(cell)
                cells.append(cell)
                total_text += len(cell.encode("utf-8"))
                if total_text > MAX_TOTAL_UNCOMPRESSED:
                    raise _OfficeError(
                        "limits_exceeded",
                        "表格文本总量超过上限",
                        limit=MAX_TOTAL_UNCOMPRESSED,
                    )
                total_cells += 1
                if total_cells > MAX_DOCX_TABLE_CELLS:
                    raise _OfficeError(
                        "limits_exceeded",
                        f"表格单元格总数超过上限（{MAX_DOCX_TABLE_CELLS}）",
                    )
            rows.append(cells)
        tables.append(rows)
    return paragraphs, tables


def _docx_paragraph_xml(text: str) -> str:
    return (
        "<w:p><w:r><w:t xml:space=\"preserve\">"
        + _xml_escape(text)
        + "</w:t></w:r></w:p>"
    )


def _docx_table_xml(rows: list[list[str]]) -> str:
    """生成最小表格；列数按最宽行补齐。"""
    columns = max((len(row) for row in rows), default=0)
    grid = "".join("<w:gridCol/>" for _ in range(columns))
    body: list[str] = []
    for row in rows:
        cells: list[str] = []
        for cell in row:
            cells.append(
                "<w:tc><w:tcPr><w:tcW w:w=\"0\" w:type=\"auto\"/></w:tcPr>"
                "<w:p><w:r><w:t xml:space=\"preserve\">"
                + _xml_escape(cell)
                + "</w:t></w:r></w:p></w:tc>"
            )
        body.append("<w:tr>" + "".join(cells) + "</w:tr>")
    return (
        "<w:tbl><w:tblPr><w:tblW w:w=\"0\" w:type=\"auto\"/></w:tblPr>"
        f"<w:tblGrid>{grid}</w:tblGrid>"
        + "".join(body)
        + "</w:tbl>"
    )


def _build_docx(paragraphs: list[str], tables: list[list[list[str]]]) -> dict[str, bytes]:
    """构造最小 DOCX 包部件。"""
    blocks = [_docx_paragraph_xml(text) for text in paragraphs]
    blocks.extend(_docx_table_xml(table) for table in tables)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
        "<w:body>"
        + "".join(blocks)
        + '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>'
        "</w:sectPr></w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_CT_NS}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/word/document.xml" ContentType="{_CT_DOCX_MAIN}"/>'
        "</Types>"
    )
    relationships = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_OFFICE_DOCUMENT}" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    document_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}"></Relationships>'
    )
    return {
        "[Content_Types].xml": content_types.encode("utf-8"),
        "_rels/.rels": relationships.encode("utf-8"),
        "word/document.xml": document.encode("utf-8"),
        "word/_rels/document.xml.rels": document_rels.encode("utf-8"),
    }


# ---------------------------------------------------------------------------
# 生成 XLSX
# ---------------------------------------------------------------------------


def _validate_sheet_name(name: object, index: int) -> str:
    """校验工作表名（Excel 的 31 字符与非法字符限制）。"""
    if name is None:
        return f"Sheet{index}"
    if not isinstance(name, str):
        raise _OfficeError("invalid_params", "工作表 name 必须是字符串")
    value = name.strip()
    if not value:
        raise _OfficeError("invalid_params", "工作表 name 不能为空")
    if len(value) > MAX_SHEET_NAME:
        raise _OfficeError(
            "invalid_params", f"工作表名超过 {MAX_SHEET_NAME} 字符：{value}"
        )
    if _SHEET_NAME_INVALID_RE.search(value):
        raise _OfficeError("invalid_params", f"工作表名包含非法字符：{value}")
    if value[0] == "'" or value[-1] == "'":
        raise _OfficeError("invalid_params", f"工作表名不能以单引号开头或结尾：{value}")
    _xml_escape(value)
    return value


def _validate_xlsx_input(params: dict) -> list[dict]:
    """校验并规范化 XLSX 写参数。"""
    sheets_raw = params.get("sheets")
    if sheets_raw is None and "rows" in params:
        sheets_raw = [
            {
                "name": params.get("sheet_name", params.get("name", "Sheet1")),
                "rows": params["rows"],
            }
        ]
    if isinstance(sheets_raw, dict):
        sheets_raw = [
            {"name": name, "rows": rows} for name, rows in sheets_raw.items()
        ]
    elif (
        isinstance(sheets_raw, list)
        and sheets_raw
        and all(isinstance(item, list) for item in sheets_raw)
    ):
        # 兼容“只给一个工作表的行”：[[...], [...]]。
        sheets_raw = [
            {
                "name": params.get("sheet_name", params.get("name", "Sheet1")),
                "rows": sheets_raw,
            }
        ]
    if not isinstance(sheets_raw, list) or not sheets_raw:
        raise _OfficeError("invalid_params", "sheets 必须是非空列表")
    if len(sheets_raw) > MAX_SHEETS:
        raise _OfficeError(
            "limits_exceeded", f"工作表数量超过上限（{MAX_SHEETS}）"
        )

    sheets: list[dict] = []
    used: set[str] = set()
    total_cells = 0
    total_text = 0
    for index, raw_sheet in enumerate(sheets_raw, start=1):
        if not isinstance(raw_sheet, dict):
            raise _OfficeError("invalid_params", "每个 sheet 必须是 dict")
        name = _validate_sheet_name(raw_sheet.get("name"), index)
        if name.casefold() in used:
            raise _OfficeError("invalid_params", f"工作表名重复：{name}")
        used.add(name.casefold())

        rows_raw = raw_sheet.get("rows", [])
        if not isinstance(rows_raw, list):
            raise _OfficeError("invalid_params", f"工作表 rows 必须是列表：{name}")
        if len(rows_raw) > MAX_ROWS:
            raise _OfficeError(
                "limits_exceeded", f"工作表行数超过上限（{MAX_ROWS}）：{name}"
            )
        rows: list[list[object]] = []
        for row in rows_raw:
            if not isinstance(row, list):
                raise _OfficeError("invalid_params", f"工作表行必须是列表：{name}")
            if len(row) > MAX_COLUMNS:
                raise _OfficeError(
                    "limits_exceeded",
                    f"工作表列数超过上限（{MAX_COLUMNS}）：{name}",
                )
            values: list[object] = []
            for value in row:
                if value is None:
                    values.append(None)
                    continue
                if isinstance(value, bool):
                    values.append(value)
                elif isinstance(value, int):
                    values.append(value)
                elif isinstance(value, float):
                    if value != value or value in (float("inf"), float("-inf")):
                        raise _OfficeError(
                            "invalid_params", f"工作表包含非有限数值：{name}"
                        )
                    values.append(value)
                elif isinstance(value, str):
                    if len(value) > MAX_CELL_TEXT:
                        raise _OfficeError(
                            "limits_exceeded",
                            f"单元格超过长度上限（{MAX_CELL_TEXT} 字符）：{name}",
                        )
                    _xml_escape(value)
                    values.append(value)
                    total_text += len(value.encode("utf-8"))
                    if total_text > MAX_TOTAL_UNCOMPRESSED:
                        raise _OfficeError(
                            "limits_exceeded",
                            "工作表文本总量超过上限",
                            limit=MAX_TOTAL_UNCOMPRESSED,
                        )
                else:
                    raise _OfficeError(
                        "invalid_params",
                        f"单元格类型仅支持 str/int/float/bool/None：{name}",
                    )
                total_cells += 1
                if total_cells > MAX_CELLS:
                    raise _OfficeError(
                        "limits_exceeded", f"单元格总数超过上限（{MAX_CELLS}）"
                    )
            rows.append(values)
        dense_cells = len(rows) * max((len(row) for row in rows), default=0)
        if dense_cells > MAX_CELLS:
            raise _OfficeError(
                "limits_exceeded",
                f"工作表稠密尺寸超过上限（{dense_cells} > {MAX_CELLS}）：{name}",
                limit=MAX_CELLS,
            )
        sheets.append({"name": name, "rows": rows})
    return sheets


def _column_letters(column: int) -> str:
    """1 基列号转 Excel 列字母。"""
    letters: list[str] = []
    while column > 0:
        column, remainder = divmod(column - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "".join(reversed(letters))


def _xlsx_cell_xml(
    reference: str, value: object
) -> str | None:
    """生成单个单元格；None 表示跳过（不写空单元格）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return f'<c r="{reference}" t="b"><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{reference}"><v>{value}</v></c>'
    if isinstance(value, str):
        return (
            f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
            + _xml_escape(value)
            + "</t></is></c>"
        )
    raise _OfficeError("invalid_params", "单元格类型不受支持")


def _xlsx_sheet_xml(rows: list[list[object]]) -> bytes:
    """生成最小 worksheet XML（内联字符串，无样式）。"""
    lines: list[str] = []
    for row_number, row in enumerate(rows, start=1):
        cells: list[str] = []
        for column_number, value in enumerate(row, start=1):
            if column_number > MAX_COLUMNS:
                break
            reference = f"{_column_letters(column_number)}{row_number}"
            cell = _xlsx_cell_xml(reference, value)
            if cell is not None:
                cells.append(cell)
        lines.append(f'<row r="{row_number}">' + "".join(cells) + "</row>")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{_SS_NS}"><sheetData>'
        + "".join(lines)
        + "</sheetData></worksheet>"
    ).encode("utf-8")


def _build_xlsx(sheets: list[dict]) -> dict[str, bytes]:
    """构造最小 XLSX 包部件。"""
    sheet_entries = "".join(
        f'<sheet name="{_xml_escape(sheet["name"])}" sheetId="{index}" '
        f'r:id="rId{index}"/>'
        for index, sheet in enumerate(sheets, start=1)
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_SS_NS}" xmlns:r="{_R_NS}"><sheets>'
        + sheet_entries
        + "</sheets></workbook>"
    )
    relationships = "".join(
        f'<Relationship Id="rId{index}" Type="{_REL_WORKSHEET}" '
        f'Target="worksheets/sheet{index}.xml"/>'
        for index in range(1, len(sheets) + 1)
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        + relationships
        + "</Relationships>"
    )
    content_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
        f'ContentType="{_CT_XLSX_WORKSHEET}"/>'
        for index in range(1, len(sheets) + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_CT_NS}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_CT_XLSX_WORKBOOK}"/>'
        + content_overrides
        + "</Types>"
    )
    package_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_OFFICE_DOCUMENT}" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    parts: dict[str, bytes] = {
        "[Content_Types].xml": content_types.encode("utf-8"),
        "_rels/.rels": package_rels.encode("utf-8"),
        "xl/workbook.xml": workbook.encode("utf-8"),
        "xl/_rels/workbook.xml.rels": workbook_rels.encode("utf-8"),
    }
    for index, sheet in enumerate(sheets, start=1):
        parts[f"xl/worksheets/sheet{index}.xml"] = _xlsx_sheet_xml(sheet["rows"])
    return parts


# ---------------------------------------------------------------------------
# 输出打包与原子提交
# ---------------------------------------------------------------------------


def _zip_bytes(parts: dict[str, bytes]) -> bytes:
    """把部件写成确定性的 ZIP 字节。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
    ) as archive:
        for name in sorted(parts):
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, parts[name])
    return buffer.getvalue()


def _commit_no_overwrite(temp_path: Path, target: Path, display: str) -> None:
    """原子提交临时文件，保证不覆盖已有输出。"""
    if target.exists():
        raise _OfficeError(
            "output_exists", f"输出文件已存在，拒绝覆盖：{display}", path=display
        )
    try:
        # 硬链接是原子且不覆盖的；同目录临时文件与目标在同一文件系统。
        os.link(temp_path, target)
        return
    except FileExistsError as exc:
        raise _OfficeError(
            "output_exists", f"输出文件已存在，拒绝覆盖：{display}", path=display
        ) from exc
    except OSError as exc:
        # 没有硬链接就无法同时保证「原子」和「不覆盖」。不要用路径替换
        # 冒充 no-overwrite：替换会覆盖占位后出现的竞争者文件，且按路径
        # 清理可能删除竞争者。此处 fail-closed；临时文件由 _write_atomic 清理。
        raise _OfficeError(
            "write_failed",
            f"当前文件系统不支持原子 no-replace 提交，未写入输出：{display}（{exc}）",
            path=display,
        ) from exc


def _verify_output_parent(target: Path, display: str) -> None:
    """在任何写盘节点前复核输出父目录仍在工作区内且非链接。"""
    root = _workspace_root()
    parent = target.parent
    unrestricted = _config.workspace_unrestricted()
    if unrestricted:
        anchor = Path(parent.anchor) if parent.anchor else Path(parent.parts[0])
        try:
            parts_to_walk = parent.relative_to(anchor).parts
        except ValueError:
            parts_to_walk = parent.parts
        current = anchor
    else:
        try:
            parts_to_walk = parent.relative_to(root).parts
        except ValueError as exc:
            raise _OfficeError(
                "outside_workspace", "输出父目录不在工作区内，拒绝写入", path=display
            ) from exc
        current = root
    for part in parts_to_walk:
        current = current / part
        if _is_link_like(current):
            raise _OfficeError(
                "link_rejected", "输出父目录包含符号链接/联接点，拒绝写入", path=display
            )
    try:
        resolved = parent.resolve()
        if not unrestricted and not resolved.is_relative_to(root):
            raise _OfficeError(
                "outside_workspace", "输出父目录解析后超出工作区，拒绝写入", path=display
            )
    except (OSError, RuntimeError, ValueError) as exc:
        raise _OfficeError(
            "outside_workspace", "输出父目录无法安全解析，拒绝写入", path=display
        ) from exc
    if not parent.is_dir():
        raise _OfficeError(
            "write_failed", "输出父目录不是目录，拒绝写入", path=display
        )


def _write_atomic(target: Path, display: str, payload: bytes) -> dict:
    """先写同目录临时文件，完整落盘后再原子提交。"""
    if target.exists():
        raise _OfficeError(
            "output_exists", f"输出文件已存在，拒绝覆盖：{display}", path=display
        )
    try:
        if not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
        _verify_output_parent(target, display)
    except _OfficeError:
        raise
    except OSError as exc:
        raise _OfficeError(
            "write_failed", f"创建输出目录失败：{exc}", path=display
        ) from exc

    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
    except OSError as exc:
        raise _OfficeError(
            "write_failed", f"创建临时文件失败：{exc}", path=display
        ) from exc

    temp_path = Path(temp_name)
    try:
        try:
            _verify_output_parent(target, display)
        except _OfficeError:
            os.close(descriptor)
            raise
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _verify_output_parent(target, display)
        _commit_no_overwrite(temp_path, target, display)
    except _OfficeError:
        raise
    except OSError as exc:
        raise _OfficeError(
            "write_failed", f"写入输出文件失败：{exc}", path=display
        ) from exc
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass

    return {"path": display, "bytes": len(payload)}


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------


def _format_from_path(path: str) -> str | None:
    """按扩展名判断格式。"""
    suffix = Path(path).suffix.casefold()
    if suffix == ".docx":
        return "docx"
    if suffix == ".xlsx":
        return "xlsx"
    return None


def read_office_document(params: dict) -> dict:
    """读取工作区内的 DOCX/XLSX 基本内容。

    参数：``params = {"path": str}``。路径必须在工作区内，且为普通文件。
    返回 DOCX：``paragraphs``、``tables``、``paragraph_count``、
    ``table_count``、``truncated``；XLSX：``sheet_names``、``sheets``
    （每项含 ``name``/``rows``/``row_count``/``column_count``）、
    ``sheet_count``。两类都带 ``path``/``format``/``bytes``/
    ``side_effect_state="none"``。失败时带 ``error_code``，不抛异常。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return _failure("invalid_params", error or "params 必须是 dict 类型")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return _failure("invalid_params", "path 必须是非空字符串")
    raw_path = raw_path.strip()
    fmt = _format_from_path(raw_path)
    if fmt is None:
        return _failure(
            "unsupported_type", "仅支持 .docx 与 .xlsx 文件（无 OCR、无旧版 .doc/.xls）"
        )

    try:
        target, display = _resolve_in_root(raw_path)
        data = _read_file_bounded(target, display)
        archive, entries = _open_archive(data)
        try:
            if fmt == "docx":
                parsed = _read_docx(archive, entries)
            else:
                parsed = _read_xlsx(archive, entries)
        finally:
            archive.close()
    except _OfficeError as exc:
        return _office_failure(exc, path=raw_path, fmt=fmt)
    except Exception as exc:  # noqa: BLE001 - 工具边界必须返回可读失败，不抛栈
        return _failure(
            "read_failed",
            f"读取 Office 文件失败：{exc}",
            path=raw_path,
            format=fmt,
        )

    result = {
        "path": display,
        "format": fmt,
        "bytes": len(data),
        "side_effect_state": "none",
        **parsed,
    }
    return ok(result, f"已读取 {fmt.upper()}：{display}")


def write_office_document(params: dict) -> dict:
    """生成新的 DOCX/XLSX（不覆盖已有文件）。

    参数：
    - ``path``：工作区内新文件路径，扩展名决定格式（``.docx`` / ``.xlsx``），
      也可显式传 ``format``（必须与扩展名一致）；
    - DOCX：``paragraphs: list[str]`` 与 ``tables: list[list[list[str]]]``
      （table → row → cell），两者都可省略；
    - XLSX：``sheets: list[{"name": str?, "rows": list[list[str|int|float|bool|None]]}]``，
      至少一个工作表；``None`` 表示空单元格。

    返回 ``path``、``format``、``bytes``、``sha256``、``created=true`` 与
    ``side_effect_state="created"``。输出已存在、参数非法或写入失败时返回
    ``ok=false`` 与 ``error_code``，不留下临时文件。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return _failure("invalid_params", error or "params 必须是 dict 类型")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return _failure("invalid_params", "path 必须是非空字符串")
    raw_path = raw_path.strip()

    suffix = Path(raw_path).suffix.casefold()
    suffix_format = _format_from_path(raw_path)
    if suffix and suffix_format is None:
        return _failure(
            "unsupported_type", "输出文件必须使用 .docx 或 .xlsx 扩展名"
        )
    explicit_format = checked.get("format")
    if explicit_format is not None:
        if not isinstance(explicit_format, str) or explicit_format.casefold() not in (
            "docx",
            "xlsx",
        ):
            return _failure("unsupported_type", "format 仅支持 docx 或 xlsx")
        explicit_format = explicit_format.casefold()
    fmt = explicit_format or suffix_format
    if fmt is None:
        return _failure(
            "unsupported_type", "输出文件必须使用 .docx 或 .xlsx 扩展名"
        )
    if suffix_format is not None and explicit_format is not None:
        if suffix_format != explicit_format:
            return _failure(
                "invalid_params",
                f"format={explicit_format} 与路径扩展名 .{suffix_format} 不一致",
            )

    try:
        target, display = _resolve_in_root(raw_path)
        if fmt == "docx":
            paragraphs, tables = _validate_docx_input(checked)
            parts = _build_docx(paragraphs, tables)
        else:
            sheets = _validate_xlsx_input(checked)
            parts = _build_xlsx(sheets)
        payload = _zip_bytes(parts)
        # 用读取端同一套 ZIP 上限自检，保证刚生成的文件一定能被本模块读回。
        check_archive, _ = _open_archive(payload)
        check_archive.close()
        written = _write_atomic(target, display, payload)
    except _OfficeError as exc:
        return _office_failure(exc, path=raw_path, fmt=fmt)
    except Exception as exc:  # noqa: BLE001 - 工具边界必须返回可读失败，不抛栈
        return _failure(
            "write_failed",
            f"生成 Office 文件失败：{exc}",
            path=raw_path,
            format=fmt,
        )

    digest = hashlib.sha256(payload).hexdigest()
    result = {
        "path": written["path"],
        "format": fmt,
        "bytes": written["bytes"],
        "sha256": digest,
        "created": True,
        "side_effect_state": "created",
    }
    response = ok(result, f"已生成 {fmt.upper()}：{display}（{len(payload)} 字节）")
    try:
        record = _file_history.record_change(
            target,
            before=None,
            after=payload,
            existed_before=False,
            workspace_root=_workspace_root(),
        )
        if isinstance(record, dict):
            _file_history.attach_history_notices(response, [record])
    except Exception:  # noqa: BLE001 - 历史记录失败不影响写入结果
        pass
    return response
