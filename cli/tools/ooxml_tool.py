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
from pathlib import Path

from agent import file_history as _file_history

from . import fail, ok, validate_params
from . import _ooxml_archive, _ooxml_base, _ooxml_read, _ooxml_write
from ._reexport import split_facade
from .path_safety import workspace_base_path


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
            workspace_root=workspace_base_path(_workspace_root()),
        )
        if isinstance(record, dict):
            _file_history.attach_history_notices(response, [record])
    except Exception:  # noqa: BLE001 - 历史记录失败不影响写入结果
        pass
    return response


split_facade(globals(), _ooxml_base, _ooxml_archive, _ooxml_read, _ooxml_write)
