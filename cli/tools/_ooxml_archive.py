"""OOXML ZIP/XML 归档安全校验（ooxml_tool 拆分）。"""
from __future__ import annotations

import io
import posixpath
import re
import stat
import zipfile
from pathlib import PurePosixPath

from ._ooxml_base import (
    ET,
    MAX_COMPRESSION_RATIO,
    MAX_ENTRY_UNCOMPRESSED,
    MAX_TOTAL_UNCOMPRESSED,
    MAX_ZIP_ENTRIES,
    PurePosixPath,
    _DTD_OR_ENTITY_RE,
    _EXTERNAL_SCHEME_RE,
    _OfficeError,
    io,
    posixpath,
    re,
    stat,
    zipfile,
)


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
