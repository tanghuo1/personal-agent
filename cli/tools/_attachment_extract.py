"""PDF 文本抽取与图像文件头解析（attachment_tool 拆分）。"""
from __future__ import annotations

import re
import struct
import zlib

from . import ok
from .attachment_tool import (
    PDF_MAX_EXTRACTED_CHARS,
    PDF_MAX_INFLATED_BYTES_PER_STREAM,
    PDF_MAX_INFLATED_BYTES_TOTAL,
    PDF_MAX_STREAMS,
    _IMAGE_MIME,
    _JPEG_SOF_MARKERS,
    _JPEG_STANDALONE_MARKERS,
    _PDF_DELIMITERS,
    _PDF_FILTER_NAME_RE,
    _PDF_FILTER_RE,
    _PDF_SIMPLE_ESCAPES,
    _PDF_STREAM_RE,
    _PDF_WHITESPACE,
    _base_data,
    _failure,
)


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
