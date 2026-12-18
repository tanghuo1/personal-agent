"""OOXML DOCX/XLSX 生成与原子写入（ooxml_tool 拆分）。"""
from __future__ import annotations

import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path

from agent import config as _config

from ._ooxml_base import (
    MAX_CELLS,
    MAX_CELL_TEXT,
    MAX_COLUMNS,
    MAX_DOCX_PARAGRAPHS,
    MAX_DOCX_TABLES,
    MAX_DOCX_TABLE_CELLS,
    MAX_DOCX_TABLE_ROWS,
    MAX_ROWS,
    MAX_SHEETS,
    MAX_SHEET_NAME,
    MAX_TOTAL_UNCOMPRESSED,
    Path,
    _CT_DOCX_MAIN,
    _CT_NS,
    _CT_XLSX_WORKBOOK,
    _CT_XLSX_WORKSHEET,
    _INVALID_XML_CHARS_RE,
    _OfficeError,
    _PKG_REL_NS,
    _REL_OFFICE_DOCUMENT,
    _REL_WORKSHEET,
    _R_NS,
    _SHEET_NAME_INVALID_RE,
    _SS_NS,
    _W_NS,
    _ZIP_DATE_TIME,
    _config,
    _is_link_like,
    _workspace_root,
    io,
    os,
    tempfile,
    zipfile,
)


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
