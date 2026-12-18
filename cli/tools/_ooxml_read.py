"""OOXML DOCX/XLSX 读取解析（ooxml_tool 拆分）。"""
from __future__ import annotations

import math
import re
import zipfile
from xml.etree import ElementTree as ET

from ._ooxml_base import (
    ET,
    MAX_CELLS,
    MAX_CELL_TEXT,
    MAX_COLUMNS,
    MAX_DOCX_PARAGRAPHS,
    MAX_DOCX_TABLES,
    MAX_DOCX_TABLE_CELLS,
    MAX_DOCX_TABLE_ROWS,
    MAX_ROWS,
    MAX_SHEETS,
    _EXTERNAL_SCHEME_RE,
    _FLOAT_TEXT_RE,
    _INTEGER_TEXT_RE,
    _OfficeError,
    math,
    posixpath,
    re,
    zipfile,
)
from ._ooxml_archive import (
    _local_name,
    _parse_xml,
    _read_zip_entry,
)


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
