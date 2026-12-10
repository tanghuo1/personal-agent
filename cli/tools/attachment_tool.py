"""本地附件读取工具（B13 安全子集）：只读、仅文本抽取、无 OCR/无模型上传。

支持范围刻意保持最小且可审计：

- ``.csv`` / ``.tsv``：标准库 ``csv`` 严格解析，最多 1000 行；单元格一律按
  文本返回（``=SUM(...)`` 等公式保留字面量，绝不求值）；
- ``.pdf``：只抽取未压缩或 ``FlateDecode`` 内容流里的简单文本操作数
  （``Tj`` / ``TJ``）。单流解压 ≤2 MiB、全部流 ≤8 MiB、流数量 ≤64，超限
  返回 ``pdf_too_large``；加密、损坏、扫描件等抽不出文本时如实返回
  ``pdf_text_unsupported``，不编造内容，也不依赖 ``pypdf``；
- ``.png`` / ``.jpg`` / ``.jpeg`` / ``.gif`` / ``.bmp`` / ``.webp``：只读文件头
  得到格式与宽高，显式标记 ``vision_supported=false``，不做 OCR；
- 其它类型、二进制或可执行文件：``unsupported_type``，不转储内容。

所有结果（含失败）都带 ``format``、``bytes``、``truncated`` 与
``side_effect_state="none"``；本工具只读文件，不写盘、不联网、不调用模型。
路径必须位于 :func:`agent.config.workspace_root` 内，且拒绝 ``..`` 穿越、
符号链接、Windows 联接点（junction）与根外绝对路径。
"""
from __future__ import annotations

import csv
import io
import os
import re
import stat
import struct
import zlib
from pathlib import Path

from agent import config as _config

from . import fail, ok, validate_params

# 单个附件大小上限（5 MiB）。
MAX_FILE_BYTES = 5 * 1024 * 1024
# 文本抽取默认字符上限，以及调用方可设置的上限。
DEFAULT_MAX_CHARS = 8000
MAX_CHARS_LIMIT = 20000
# CSV/TSV 最多返回的数据行数（不含表头）。
MAX_CSV_ROWS = 1000

# PDF FlateDecode 防解压炸弹上限：单流、全部流与流数量都设硬上限。
PDF_MAX_INFLATED_BYTES_PER_STREAM = 2 * 1024 * 1024
PDF_MAX_INFLATED_BYTES_TOTAL = 8 * 1024 * 1024
PDF_MAX_STREAMS = 64
# PDF 文本抽取累计字符上限；超过后提前停止，不继续拼接大字符串。
PDF_MAX_EXTRACTED_CHARS = MAX_CHARS_LIMIT

# 从文件句柄分块读取的大小；只用于有界读取，绝不无上限 read_bytes。
_READ_CHUNK_BYTES = 64 * 1024

SIDE_EFFECT_NONE = "none"

# 扩展名 → 预期格式。未知扩展名再按内容嗅探。
_EXTENSION_FORMATS = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".pdf": "pdf",
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".gif": "gif",
    ".bmp": "bmp",
    ".webp": "webp",
}

_IMAGE_MIME = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
}

_PDF_WHITESPACE = b" \t\r\n\f\x00"
_PDF_DELIMITERS = b" \t\r\n\f\x00()<>[]{}/%"
_PDF_SIMPLE_ESCAPES = {
    ord("n"): 0x0A,
    ord("r"): 0x0D,
    ord("t"): 0x09,
    ord("b"): 0x08,
    ord("f"): 0x0C,
    ord("("): 0x28,
    ord(")"): 0x29,
    ord("\\"): 0x5C,
}
_PDF_STREAM_RE = re.compile(rb"(?<![A-Za-z])stream(?:\r\n|\r|\n)")
_PDF_FILTER_RE = re.compile(rb"/Filter(\[[^\]]*\]|/[A-Za-z0-9]+)")
_PDF_FILTER_NAME_RE = re.compile(rb"/([A-Za-z0-9]+)")

# JPEG 里携带图像尺寸的 SOF 标记。
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
# JPEG 中无长度字段的独立标记。
_JPEG_STANDALONE_MARKERS = frozenset({0x01, 0xD8, 0xD9, 0xDA} | set(range(0xD0, 0xD8)))


def _workspace_root() -> Path:
    """返回只读安全根：``config.workspace_root()``，不可用时回退当前目录。"""
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _relative(path: Path) -> str:
    """返回相对安全根的 posix 风格路径（解析失败时退回原字符串）。"""
    try:
        return path.relative_to(_workspace_root()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return str(path)


def _base_data(
    *,
    fmt: str = "unknown",
    size: int = 0,
    truncated: bool = False,
    path: str | None = None,
) -> dict:
    """构造所有结果共用的字段（成功与失败都带上）。"""
    data: dict = {
        "format": fmt,
        "bytes": max(0, int(size)),
        "truncated": bool(truncated),
        "side_effect_state": SIDE_EFFECT_NONE,
    }
    if path is not None:
        data["path"] = path
    return data


def _failure(
    message: str,
    error_code: str,
    *,
    fmt: str = "unknown",
    size: int = 0,
    path: str | None = None,
    extra: dict | None = None,
) -> dict:
    """构造带结构化错误码的失败结果。"""
    data = _base_data(fmt=fmt, size=size, path=path)
    data["error_code"] = error_code
    if extra:
        data.update(extra)
    return fail(message, data)


def _is_link_like(path: Path) -> bool:
    """判断路径本身是否为符号链接或 Windows 重解析点（含 junction）。"""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _resolve_attachment_path(raw_path: str) -> tuple[Path | None, str | None, str | None]:
    """把路径解析到安全根内。

    返回：(目标路径, 错误说明, 错误码)；错误码用于机器区分失败原因。
    """
    raw_path = raw_path.strip()
    parts = Path(raw_path).parts
    if ".." in parts:
        return None, "检测到路径穿越（..），拒绝读取", "path_traversal"

    root = _workspace_root()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    else:
        candidate = Path(os.path.normpath(str(candidate)))

    unrestricted = _config.workspace_unrestricted()
    try:
        relative_parts = candidate.relative_to(root).parts
        scan_from = root
    except ValueError:
        if not unrestricted:
            return None, "目标路径超出工作区根目录，拒绝读取", "outside_workspace"
        anchor = Path(candidate.anchor) if candidate.anchor else Path(candidate.parts[0])
        try:
            relative_parts = candidate.relative_to(anchor).parts
        except ValueError:
            relative_parts = candidate.parts
        scan_from = anchor

    # 逐级检查已存在的路径组件，拒绝符号链接/junction，即使它指向根内。
    cursor = scan_from
    for part in relative_parts:
        cursor = cursor / part
        if _is_link_like(cursor):
            return (
                None,
                "路径包含符号链接或联接点（symlink/junction），拒绝读取",
                "link_rejected",
            )

    try:
        target = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"路径解析失败：{exc}", "invalid_path"

    try:
        inside = target.is_relative_to(root)
    except (OSError, RuntimeError) as exc:
        return None, f"路径解析失败：{exc}", "invalid_path"
    if not inside and not _config.workspace_unrestricted():
        return None, "解析后的目标路径超出工作区根目录，拒绝读取", "outside_workspace"
    return target, None, None


def _stat_is_link_like(info: os.stat_result) -> bool:
    """判断 stat/fstat 结果是否指向符号链接或 Windows 重解析点。"""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _same_file_identity(before: os.stat_result, after: os.stat_result) -> bool | None:
    """比较路径 stat 与句柄 fstat 的卷/文件索引；信息不足时返回 None。"""
    before_ino = getattr(before, "st_ino", 0)
    after_ino = getattr(after, "st_ino", 0)
    if not before_ino or not after_ino:
        return None
    return (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)


def _open_attachment(target: Path) -> int:
    """打开附件句柄；可用时带上 ``O_NOFOLLOW`` 拒绝末级符号链接。

    这是验证与打开之间的唯一入口，便于测试注入 TOCTOU 替换。
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    return os.open(target, flags)


def _opened_final_path(fd: int) -> str | None:
    """返回已打开句柄的真实路径；无法可靠取得时返回 None（不误判）。"""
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
    """检查句柄真实路径是否仍在工作区内；无法取得真实路径时返回 None。"""
    final_path = _opened_final_path(fd)
    if final_path is None:
        return None
    if _config.workspace_unrestricted():
        return True
    try:
        candidate = Path(final_path)
        if not candidate.is_absolute():
            return None
        return candidate.resolve().is_relative_to(_workspace_root())
    except (OSError, RuntimeError, ValueError):
        return None


def _read_attachment_bytes(
    target: Path, *, display_path: str, fmt: str
) -> tuple[bytes | None, dict | None]:
    """验证一次并只打开一个句柄，再有界读取附件内容。

    顺序：``lstat`` 检查链接/类型/大小 → 打开句柄 → ``fstat`` 复核身份、
    类型、大小与重解析状态 → 校验句柄真实路径仍在工作区 → 最多读取
    ``MAX_FILE_BYTES + 1`` 字节。任何一步失败都返回结构化失败结果，绝不
    回退到路径式无界 ``read_bytes``。
    """

    def failure(
        message: str,
        code: str,
        *,
        size: int = 0,
        extra: dict | None = None,
    ) -> dict:
        return _failure(
            message, code, fmt=fmt, size=size, path=display_path, extra=extra
        )

    try:
        before = os.lstat(target)
    except FileNotFoundError:
        return None, failure(f"文件不存在：{display_path}", "file_not_found")
    except OSError as exc:
        return None, failure(f"读取文件信息失败：{exc}", "read_failed")
    if _stat_is_link_like(before):
        return None, failure(
            "路径包含符号链接或联接点（symlink/junction），拒绝读取",
            "link_rejected",
            size=before.st_size,
        )
    if not stat.S_ISREG(before.st_mode):
        return None, failure(
            f"路径不是普通文件：{display_path}", "not_a_file", size=before.st_size
        )
    if before.st_size > MAX_FILE_BYTES:
        return None, failure(
            f"附件超过大小上限（{MAX_FILE_BYTES} 字节），拒绝读取",
            "file_too_large",
            size=before.st_size,
            extra={"max_bytes": MAX_FILE_BYTES},
        )

    try:
        fd = _open_attachment(target)
    except OSError as exc:
        return None, failure(f"打开文件失败：{exc}", "read_failed")

    try:
        try:
            after = os.fstat(fd)
        except OSError as exc:
            return None, failure(f"读取文件信息失败：{exc}", "read_failed")

        if _stat_is_link_like(after):
            return None, failure(
                "打开的文件句柄指向符号链接或联接点，拒绝读取",
                "link_rejected",
                size=after.st_size,
            )
        identity = _same_file_identity(before, after)
        if identity is False:
            return None, failure(
                "文件在验证后已被替换，拒绝读取",
                "path_changed",
                size=after.st_size,
            )
        if not stat.S_ISREG(after.st_mode):
            return None, failure(
                f"路径不是普通文件：{display_path}",
                "not_a_file",
                size=after.st_size,
            )
        if after.st_size > MAX_FILE_BYTES + 1:
            return None, failure(
                f"附件超过大小上限（{MAX_FILE_BYTES} 字节），拒绝读取",
                "file_too_large",
                size=after.st_size,
                extra={"max_bytes": MAX_FILE_BYTES},
            )
        inside = _opened_path_inside_root(fd)
        if inside is False:
            return None, failure(
                "打开的文件位于工作区之外，拒绝读取",
                "outside_workspace",
                size=after.st_size,
            )
        if identity is not True and inside is not True:
            return None, failure(
                "无法确认打开的文件仍在工作区内，拒绝读取",
                "containment_unverified",
                size=after.st_size,
            )

        limit = MAX_FILE_BYTES + 1
        buffer = bytearray()
        try:
            while len(buffer) < limit:
                chunk = os.read(fd, min(_READ_CHUNK_BYTES, limit - len(buffer)))
                if not chunk:
                    break
                buffer.extend(chunk)
        except OSError as exc:
            return None, failure(f"读取文件失败：{exc}", "read_failed")

        if len(buffer) > MAX_FILE_BYTES:
            return None, failure(
                f"附件超过大小上限（{MAX_FILE_BYTES} 字节），拒绝读取",
                "file_too_large",
                size=len(buffer),
                extra={"max_bytes": MAX_FILE_BYTES},
            )
        return bytes(buffer), None
    finally:
        os.close(fd)


def _validate_max_chars(value: object) -> tuple[int | None, str | None]:
    """校验可选的 ``max_chars``：必须是正整数，超过上限按上限收敛。"""
    if value is None:
        return DEFAULT_MAX_CHARS, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, "max_chars 必须是整数"
    if value < 1:
        return None, "max_chars 必须大于 0"
    return min(value, MAX_CHARS_LIMIT), None


def _sniff_format(data: bytes) -> str | None:
    """按文件头嗅探格式；只覆盖本工具支持的格式。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.lstrip(_PDF_WHITESPACE).startswith(b"%PDF-"):
        return "pdf"
    return None


def _looks_executable(data: bytes) -> bool:
    """识别常见可执行文件头（PE/ELF/Mach-O），只用于拒绝，不解析内容。"""
    if data.startswith(b"MZ"):
        return True
    if data.startswith(b"\x7fELF"):
        return True
    return data[:4] in (
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
    )


def _decode_text(data: bytes) -> str:
    """解码文本附件：优先 UTF-8（含 BOM），失败时回退 Latin-1 保真。"""
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _bound_cells(cells: list[str], limit: int) -> tuple[list[str], int, bool]:
    """把一行单元格限制在剩余字符预算内。

    返回：(有界单元格列表, 已用字符数, 是否发生截断)。
    """
    bounded: list[str] = []
    used = 0
    cut = False
    for cell in cells:
        if used >= limit:
            bounded.append("")
            cut = True
            continue
        allowed = limit - used
        if len(cell) > allowed:
            bounded.append(cell[:allowed])
            used += allowed
            cut = True
        else:
            bounded.append(cell)
            used += len(cell)
        if used < limit:
            used += 1  # 分隔符也占一个字符，避免预算无限逼近
    return bounded, min(used, limit), cut


def _read_csv(
    data: bytes, *, delimiter: str, max_chars: int, path: str, size: int, fmt: str
) -> dict:
    """严格解析 CSV/TSV；单元格按文本返回，公式绝不求值。"""
    if b"\x00" in data[:8192]:
        return _failure(
            "CSV/TSV 内容含 NUL 字节，疑似二进制，拒绝解析",
            "invalid_csv",
            fmt=fmt,
            size=size,
            path=path,
        )

    text = _decode_text(data)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)
    try:
        header = next(reader, None)
    except csv.Error as exc:
        return _failure(
            f"CSV/TSV 解析失败：{exc}",
            "invalid_csv",
            fmt=fmt,
            size=size,
            path=path,
        )

    if header is None:
        columns: list[str] = []
        rows: list[list[str]] = []
        truncated = False
    else:
        columns, used, cut = _bound_cells(list(header), max_chars)
        rows = []
        truncated = cut
        if not cut:
            remaining = max_chars - used
            try:
                for row in reader:
                    if len(rows) >= MAX_CSV_ROWS:
                        truncated = True
                        break
                    bounded, consumed, cut_row = _bound_cells(list(row), remaining)
                    rows.append(bounded)
                    remaining -= consumed
                    if cut_row:
                        truncated = True
                        break
            except csv.Error as exc:
                return _failure(
                    f"CSV/TSV 解析失败：{exc}",
                    "invalid_csv",
                    fmt=fmt,
                    size=size,
                    path=path,
                )

    data_out = _base_data(fmt=fmt, size=size, truncated=truncated, path=path)
    data_out.update(
        {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "max_rows": MAX_CSV_ROWS,
            "max_chars": max_chars,
            "text_only": True,
            "formulas_executed": False,
        }
    )
    message = f"已读取 {fmt.upper()}：{len(columns)} 列，{len(rows)} 行"
    if truncated:
        message += "（结果已按行数或字符上限截断）"
    return ok(data_out, message)


def _parse_pdf_literal(data: bytes, start: int) -> tuple[bytes, int]:
    """解析 PDF 字面量字符串 ``(...)``；``start`` 指向左括号。"""
    out = bytearray()
    depth = 1
    i = start + 1
    n = len(data)
    while i < n:
        char = data[i]
        if char == 0x5C:  # 反斜杠转义
            i += 1
            if i >= n:
                break
            escaped = data[i]
            if escaped in _PDF_SIMPLE_ESCAPES:
                out.append(_PDF_SIMPLE_ESCAPES[escaped])
                i += 1
                continue
            if 0x30 <= escaped <= 0x37:  # 八进制 \ddd
                value = 0
                digits = 0
                while i < n and digits < 3 and 0x30 <= data[i] <= 0x37:
                    value = value * 8 + (data[i] - 0x30)
                    i += 1
                    digits += 1
                out.append(value & 0xFF)
                continue
            if escaped == 0x0D:  # 反斜杠 + CR/LF 是续行
                i += 1
                if i < n and data[i] == 0x0A:
                    i += 1
                continue
            if escaped == 0x0A:
                i += 1
                continue
            out.append(escaped)
            i += 1
            continue
        if char == 0x28:  # 未转义的嵌套左括号
            depth += 1
        elif char == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
        out.append(char)
        i += 1
    return bytes(out), i


def _parse_pdf_hex(data: bytes, start: int) -> tuple[bytes, int]:
    """解析 PDF 十六进制字符串 ``<...>``；``start`` 指向左尖括号。"""
    i = start + 1
    n = len(data)
    digits = bytearray()
    while i < n:
        char = data[i]
        i += 1
        if char == 0x3E:  # >
            break
        if char in b"0123456789abcdefABCDEF":
            digits.append(char)
    if len(digits) % 2:
        digits.append(ord("0"))
    try:
        return bytes.fromhex(digits.decode("ascii")), i
    except ValueError:
        return b"", i


def _pdf_items_text(items: list[bytes | float]) -> str:
    """把 Tj/TJ 操作数拼成文本；TJ 的较大负调整按空格处理。"""
    pieces: list[str] = []
    for item in items:
        if isinstance(item, bytes):
            pieces.append(item.decode("latin-1"))
        elif item <= -100:
            pieces.append(" ")
    return "".join(pieces)


def _extract_pdf_text(
    stream: bytes, *, char_limit: int | None = None
) -> tuple[str, bool]:
    """从单个 PDF 内容流中抽取简单文本操作数（``Tj`` / ``TJ``）。

    返回 (文本, 是否因 ``char_limit`` 提前停止)。达到上限后立即 break，
    避免把超大内容流完整拼成 Python 字符串。
    """
    lines: list[str] = []
    produced = 0
    cut = False
    pending: list[bytes] = []
    array_items: list[bytes | float] = []
    last_array: list[bytes | float] | None = None
    in_array = False
    i = 0
    n = len(stream)
    while i < n:
        char = stream[i]
        if char in _PDF_WHITESPACE:
            i += 1
            continue
        if char == 0x25:  # % 注释到行尾
            end = stream.find(b"\n", i)
            i = n if end < 0 else end + 1
            continue
        if char == 0x28:  # (
            value, i = _parse_pdf_literal(stream, i)
            if in_array:
                array_items.append(value)
            else:
                pending.append(value)
            continue
        if char == 0x3C:  # <
            if i + 1 < n and stream[i + 1] == 0x3C:  # << 字典
                i += 2
                continue
            value, i = _parse_pdf_hex(stream, i)
            if in_array:
                array_items.append(value)
            else:
                pending.append(value)
            continue
        if char == 0x3E:  # > / >>
            i += 1
            continue
        if char == 0x5B:  # [
            in_array = True
            array_items = []
            i += 1
            continue
        if char == 0x5D:  # ]
            if in_array:
                last_array = array_items
                array_items = []
                in_array = False
            i += 1
            continue
        if char in b"{}":
            i += 1
            continue
        if char == 0x2F:  # /Name
            i += 1
            while i < n and stream[i] not in _PDF_DELIMITERS:
                i += 1
            continue
        start = i
        while i < n and stream[i] not in _PDF_DELIMITERS:
            i += 1
        token = stream[start:i]
        if not token:
            i += 1
            continue
        if in_array:
            try:
                array_items.append(float(token.decode("ascii")))
            except ValueError:
                pass
            continue
        if token in (b"Tj", b"TJ", b"'", b'"'):
            if token == b"TJ" and last_array is not None:
                text = _pdf_items_text(last_array)
            else:
                text = _pdf_items_text(list(pending))
            if text.strip():
                separator = 1 if lines else 0
                if char_limit is None:
                    lines.append(text)
                    produced += len(text) + separator
                else:
                    room = char_limit - produced - separator
                    if room <= 0:
                        cut = True
                        break
                    if len(text) > room:
                        lines.append(text[:room])
                        produced = char_limit
                        cut = True
                        break
                    lines.append(text)
                    produced += len(text) + separator
            pending = []
            last_array = None
        else:
            pending = []
            last_array = None
    return "\n".join(lines), cut


class _PdfLimitExceeded(Exception):
    """PDF 解压/流数量超过安全上限时抛出，由 ``_read_pdf`` 转为失败结果。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _inflate_bounded(payload: bytes, limit: int) -> bytes | None:
    """流式解压 ``payload``，输出严格不超过 ``limit`` 字节。

    超过上限时抛 :class:`_PdfLimitExceeded`，绝不继续物化剩余输出；
    流损坏/截断时返回 ``None``（由调用方按现有语义跳过）。
    """
    decompressor = zlib.decompressobj()
    out = bytearray()
    data = payload
    try:
        while True:
            room = limit - len(out)
            chunk = decompressor.decompress(data, room + 1)
            out.extend(chunk)
            if len(out) > limit:
                raise _PdfLimitExceeded("inflated_stream_limit")
            if decompressor.eof:
                return bytes(out)
            tail = decompressor.unconsumed_tail
            if tail:
                data = tail
                continue
            # 输入已耗尽但流未结束：再喂空串冲出内部缓冲；没有输出即视为损坏。
            data = b""
            chunk = decompressor.decompress(b"", limit - len(out) + 1)
            out.extend(chunk)
            if len(out) > limit:
                raise _PdfLimitExceeded("inflated_stream_limit")
            if decompressor.eof:
                return bytes(out)
            if not chunk and not decompressor.unconsumed_tail:
                return None
    except zlib.error:
        return None


def _pdf_stream_payloads(data: bytes) -> list[bytes]:
    """提取未压缩或仅 FlateDecode 的数据流；跳过图像/对象/xref 流。

    每个流与所有流的总解压大小均有硬上限；超限抛
    :class:`_PdfLimitExceeded`，不会先解压出完整的大负载。
    """
    payloads: list[bytes] = []
    expanded_total = 0
    stream_count = 0
    for match in _PDF_STREAM_RE.finditer(data):
        dictionary = data[max(0, match.start() - 4096) : match.start()]
        # 只看当前对象（上一个 endobj 之后），避免把上一对象的 /Filter 误用。
        object_start = dictionary.rfind(b"endobj")
        if object_start >= 0:
            dictionary = dictionary[object_start + len(b"endobj") :]
        compact = re.sub(rb"\s+", b"", dictionary)
        if b"/Subtype/Image" in compact:
            continue
        if any(
            marker in compact
            for marker in (b"/Type/ObjStm", b"/Type/XRef", b"/Type/Metadata")
        ):
            continue

        compressed = False
        filter_match = _PDF_FILTER_RE.search(compact)
        if filter_match:
            names = _PDF_FILTER_NAME_RE.findall(filter_match.group(1))
            if names != [b"FlateDecode"]:
                continue  # 其它/链式过滤器超出安全子集
            compressed = True

        end = data.find(b"endstream", match.end())
        if end < 0:
            continue
        stream_count += 1
        if stream_count > PDF_MAX_STREAMS:
            raise _PdfLimitExceeded("stream_count_limit")

        payload = data[match.end() : end]
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith((b"\n", b"\r")):
            payload = payload[:-1]
        if compressed:
            remaining = min(
                PDF_MAX_INFLATED_BYTES_PER_STREAM,
                PDF_MAX_INFLATED_BYTES_TOTAL - expanded_total,
            )
            if remaining <= 0:
                raise _PdfLimitExceeded("inflated_total_limit")
            payload = _inflate_bounded(payload, remaining)
            if payload is None:
                continue
        expanded_total += len(payload)
        if expanded_total > PDF_MAX_INFLATED_BYTES_TOTAL:
            raise _PdfLimitExceeded("inflated_total_limit")
        payloads.append(payload)
    return payloads


def _read_pdf(
    data: bytes, *, max_chars: int, path: str, size: int, fmt: str
) -> dict:
    """抽取 PDF 简单文本；抽不出时如实报告，绝不编造。"""
    if not data.lstrip(_PDF_WHITESPACE).startswith(b"%PDF-"):
        return _failure(
            "PDF 文件头缺失或无法识别，拒绝解析",
            "pdf_text_unsupported",
            fmt=fmt,
            size=size,
            path=path,
            extra={"detail": "invalid_header"},
        )
    if b"/Encrypt" in data:
        return _failure(
            "PDF 已加密（/Encrypt），安全子集不解析加密文档",
            "pdf_text_unsupported",
            fmt=fmt,
            size=size,
            path=path,
            extra={"detail": "encrypted"},
        )

    try:
        payloads = _pdf_stream_payloads(data)
    except _PdfLimitExceeded as exc:
        return _failure(
            "PDF 解压负载或流数量超过安全上限，拒绝解析",
            "pdf_too_large",
            fmt=fmt,
            size=size,
            path=path,
            extra={
                "detail": exc.detail,
                "max_inflated_bytes_per_stream": PDF_MAX_INFLATED_BYTES_PER_STREAM,
                "max_inflated_bytes_total": PDF_MAX_INFLATED_BYTES_TOTAL,
                "max_streams": PDF_MAX_STREAMS,
            },
        )

    pieces: list[str] = []
    used_chars = 0
    chars_capped = False
    for payload in payloads:
        remaining = PDF_MAX_EXTRACTED_CHARS - used_chars
        if remaining <= 0:
            chars_capped = True
            break
        extracted, cut = _extract_pdf_text(payload, char_limit=remaining)
        if extracted.strip():
            pieces.append(extracted)
            used_chars += len(extracted) + (1 if len(pieces) > 1 else 0)
        if cut:
            chars_capped = True
            break

    text = "\n".join(pieces).strip()
    if not text:
        return _failure(
            "PDF 中未找到可抽取的简单文本（可能是扫描件、加密或使用了不支持的编码），未编造内容",
            "pdf_text_unsupported",
            fmt=fmt,
            size=size,
            path=path,
            extra={"detail": "no_simple_text"},
        )

    total_chars = len(text)
    truncated = chars_capped or total_chars > max_chars
    shown = text[:max_chars]
    data_out = _base_data(fmt=fmt, size=size, truncated=truncated, path=path)
    data_out.update(
        {
            "text": shown,
            "total_chars": total_chars,
            "total_chars_capped": chars_capped,
            "max_chars": max_chars,
            "text_only": True,
            "vision_supported": False,
        }
    )
    message = f"已抽取 PDF 文本（共 {total_chars} 字符"
    if chars_capped:
        message += "，抽取已到字符上限"
    if truncated:
        message += f"，已截断至 {max_chars} 字符"
    message += "）"
    return ok(data_out, message)


def _parse_png(data: bytes) -> tuple[int, int] | None:
    """只读取 PNG 的 IHDR 宽高。"""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    if data[12:16] != b"IHDR":
        return None
    length = struct.unpack(">I", data[8:12])[0]
    if length != 13:
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


def _parse_jpeg(data: bytes) -> tuple[int, int] | None:
    """扫描 JPEG 标记段，从 SOF 读取宽高；遇到 SOS 前没有 SOF 即视为无效。"""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i < n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in _JPEG_STANDALONE_MARKERS:
            if marker in (0xDA, 0xD9):
                return None
            continue
        if i + 2 > n:
            return None
        segment_length = struct.unpack(">H", data[i : i + 2])[0]
        if segment_length < 2 or i + segment_length > n:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if segment_length < 7:
                return None
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            if width <= 0 or height <= 0:
                return None
            return width, height
        i += segment_length
    return None


def _parse_gif(data: bytes) -> tuple[int, int] | None:
    """读取 GIF 逻辑屏幕宽高。"""
    if len(data) < 10 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    width, height = struct.unpack("<HH", data[6:10])
    if width <= 0 or height <= 0:
        return None
    return width, height


def _parse_bmp(data: bytes) -> tuple[int, int] | None:
    """读取 BMP DIB 头里的宽高（支持 12 字节核心头与常规头）。"""
    if len(data) < 26 or data[:2] != b"BM":
        return None
    header_size = struct.unpack("<I", data[14:18])[0]
    if header_size == 12:
        width, height = struct.unpack("<HH", data[18:22])
    else:
        width, height = struct.unpack("<ii", data[18:26])
        height = abs(height)
    if width <= 0 or height <= 0:
        return None
    return width, height


def _parse_webp(data: bytes) -> tuple[int, int] | None:
    """读取 WebP 三种位流头（VP8 / VP8L / VP8X）的宽高。"""
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        if len(data) < 30:
            return None
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    elif chunk == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8 ":
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    else:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


_PARSERS = {
    "png": _parse_png,
    "jpeg": _parse_jpeg,
    "gif": _parse_gif,
    "bmp": _parse_bmp,
    "webp": _parse_webp,
}


def _read_image(
    data: bytes, *, expected: str, path: str, size: int, fmt: str
) -> dict:
    """只返回图像格式与宽高；明确不做 OCR、不支持视觉输入。"""
    dimensions = _PARSERS[expected](data)
    if dimensions is None:
        return _failure(
            f"图像文件头无效或与扩展名 {expected} 不匹配，拒绝解析",
            "invalid_image",
            fmt=fmt,
            size=size,
            path=path,
        )
    width, height = dimensions
    data_out = _base_data(fmt=fmt, size=size, truncated=False, path=path)
    data_out.update(
        {
            "width": width,
            "height": height,
            "mime": _IMAGE_MIME[expected],
            "vision_supported": False,
            "ocr": False,
            "text_only": False,
        }
    )
    return ok(
        data_out,
        f"已识别 {fmt.upper()} 图像：{width}×{height}（仅文件头元数据，未做 OCR）",
    )


def read_attachment(params: dict) -> dict:
    """只读读取工作区内的附件（B13 安全子集）。

    参数：``params = {"path": str, "max_chars": int = 8000}``；
          ``path`` 相对 :func:`agent.config.workspace_root`（也接受根内绝对路径），
          ``max_chars`` 仅影响 PDF 文本与 CSV/TSV 单元格预算，正整数且最多 20000。
    返回：``{"ok": bool, "data": dict, "message": str}``；``data`` 恒含
          ``format``、``bytes``、``truncated``、``side_effect_state="none"``，
          失败时另有 ``error_code``。本函数只读，不写盘、不联网、不调用模型。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return _failure(error or "params 必须是 dict 类型", "invalid_params")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return _failure("path 必须是非空字符串", "invalid_params")

    max_chars, max_error = _validate_max_chars(checked.get("max_chars"))
    if max_error or max_chars is None:
        return _failure(max_error or "max_chars 无效", "invalid_params")

    target, path_error, path_code = _resolve_attachment_path(raw_path)
    if path_error or target is None:
        return _failure(path_error or "路径无效", path_code or "invalid_path")

    extension = target.suffix.lower()
    expected = _EXTENSION_FORMATS.get(extension)
    display_path = _relative(target)

    data, read_failure = _read_attachment_bytes(
        target, display_path=display_path, fmt=expected or "unknown"
    )
    if read_failure is not None:
        return read_failure
    assert data is not None
    size = len(data)

    sniffed = _sniff_format(data)

    if expected is None:
        if sniffed is not None:
            expected = sniffed
        else:
            fmt = "executable" if _looks_executable(data) else "unknown"
            reason = "可执行文件" if fmt == "executable" else "不支持的文件类型"
            return _failure(
                f"{reason}，未转储任何内容",
                "unsupported_type",
                fmt=fmt,
                size=size,
                path=display_path,
            )

    if expected in ("csv", "tsv"):
        if sniffed is not None or _looks_executable(data):
            return _failure(
                "内容与 CSV/TSV 文本格式不匹配，拒绝解析",
                "invalid_csv",
                fmt=expected,
                size=size,
                path=display_path,
            )
        return _read_csv(
            data,
            delimiter="," if expected == "csv" else "\t",
            max_chars=max_chars,
            path=display_path,
            size=size,
            fmt=expected,
        )

    if expected == "pdf":
        if sniffed != "pdf":
            return _failure(
                "PDF 文件头缺失或与扩展名不匹配，拒绝解析",
                "pdf_text_unsupported",
                fmt="pdf",
                size=size,
                path=display_path,
                extra={"detail": "invalid_header"},
            )
        return _read_pdf(data, max_chars=max_chars, path=display_path, size=size, fmt="pdf")

    if expected in _PARSERS:
        if sniffed != expected:
            return _failure(
                f"图像内容与扩展名 {expected} 不匹配，拒绝解析",
                "invalid_image",
                fmt=expected,
                size=size,
                path=display_path,
            )
        return _read_image(data, expected=expected, path=display_path, size=size, fmt=expected)

    # 理论上不可达：扩展名表与解析器表应保持同步。
    return _failure(
        "不支持的文件类型，未转储任何内容",
        "unsupported_type",
        fmt=expected or "unknown",
        size=size,
        path=display_path,
    )


__all__ = [
    "DEFAULT_MAX_CHARS",
    "MAX_CHARS_LIMIT",
    "MAX_CSV_ROWS",
    "MAX_FILE_BYTES",
    "PDF_MAX_EXTRACTED_CHARS",
    "PDF_MAX_INFLATED_BYTES_PER_STREAM",
    "PDF_MAX_INFLATED_BYTES_TOTAL",
    "PDF_MAX_STREAMS",
    "read_attachment",
]
