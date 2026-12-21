"""OOXML 共享常量、错误类型与工作区路径辅助（ooxml_tool 拆分）。"""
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
from .path_safety import (
    colon_path_error,
    is_link_like as _is_link_like,
    join_workspace_base,
    workspace_base_path,
)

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
    """返回相对真实工作目录（workspace_base）的 posix 风格路径。"""
    try:
        return path.relative_to(workspace_base_path(_workspace_root())).as_posix()
    except (OSError, RuntimeError, ValueError):
        return str(path)


def _resolve_in_root(raw_path: object) -> tuple[Path, str]:
    """把路径解析到工作区内；返回 (绝对路径, 展示路径) 或抛 ``_OfficeError``。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise _OfficeError("invalid_params", "path 必须是非空字符串")
    raw_path = raw_path.strip()
    if "\x00" in raw_path:
        raise _OfficeError("invalid_path", "路径包含 NUL 字符，拒绝操作")
    # A5：不分平台拒绝路径里的冒号（唯一例外是开头盘符）。
    colon_error = colon_path_error(raw_path)
    if colon_error:
        raise _OfficeError("invalid_path", colon_error)

    parts = Path(raw_path).parts
    if ".." in parts:
        raise _OfficeError("path_traversal", "检测到路径穿越（..），拒绝操作")

    root = _workspace_root()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        # B7：相对路径拼在真实工作目录（workspace_base）上。
        candidate = join_workspace_base(raw_path, root)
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
