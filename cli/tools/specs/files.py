"""文件读写、文档、索引、监控、补丁与下载类工具定义。"""
from __future__ import annotations

from ..attachment_tool import read_attachment
from ..batch_tools import grep_files, read_many
from ..download_tool import MAX_DOWNLOAD_BYTES, download_url
from ..file_index_tools import (
    file_index_build,
    file_index_clear,
    file_index_search,
    file_index_status,
)
from ..file_reader import read_text_file
from ..file_tools import edit_file, list_dir, write_file
from ..ooxml_tool import read_office_document, write_office_document
from ..patch_tool import build_tool_specs as _build_patch_tool_specs
from ..watch_tools import watch_add, watch_check, watch_list, watch_remove
from .base import (
    ToolSpec,
    _object_schema,
    download_capabilities_for_params,
    patch_capabilities_for_params,
    write_capabilities_for_param,
)


# 全部工具按领域集中登记；registry 只负责汇总与分发
_PROPOSE_PATCH_SPEC, _APPLY_PATCH_SPEC = _build_patch_tool_specs()


def build_specs() -> dict[str, ToolSpec]:
    return {
    "read_text_file": ToolSpec(
        name="read_text_file",
        capabilities=frozenset({"read_local"}),
        description=(
            "读取工作目录内的 UTF-8 文本文件（当前工作目录的绝对路径见系统提示），拒绝 ../ 越界，超长内容自动截断。返回值含绝对路径。"
            "当用户要求查看本地文件内容时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "文件路径（相对路径按当前工作目录解析，也接受绝对路径），不允许 ../ 越界",
                }
            },
            ["path"],
        ),
        handler=read_text_file,
        mutating=False,
    ),
    "read_attachment": ToolSpec(
        name="read_attachment",
        capabilities=frozenset({"read_local"}),
        description=(
            "读取工作区内的小型本地附件（B13 安全子集，只读）："
            "CSV/TSV 按文本表格解析（最多 1000 行，公式不求值）；"
            "文本型 PDF 仅抽取简单 Tj/TJ 文本，加密/扫描件等抽不出文本时明确失败；"
            "PNG/JPEG/GIF/BMP/WebP 仅返回格式与宽高，vision_supported=false，"
            "不做 OCR。最大 5 MiB，路径不得越出工作区、不得是符号链接/目录联接点；"
            "不支持的文件类型直接拒绝，不转储内容。不联网、不上传模型。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "工作区内的附件路径（相对路径或根内绝对路径）",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：文本/PDF 返回的最大字符数，默认 8000，最大 20000",
                },
            },
            ["path"],
        ),
        handler=read_attachment,
        mutating=False,
        confirm_required=False,
    ),
    "read_office_document": ToolSpec(
        name="read_office_document",
        capabilities=frozenset({"read_local"}),
        description=(
            "读取工作区内 DOCX/XLSX 的基本内容（M5 本地安全子集，只读）："
            "DOCX 返回段落与简单表格；XLSX 返回工作表名称和单元格值。"
            "不计算公式、不保留样式/图表/宏，不做 OCR；最大 10 MiB，"
            "拒绝越界路径、链接、DTD/XXE、外部关系与宏。"
        ),
        parameters=_object_schema(
            {"path": {"type": "string", "minLength": 1, "description": "工作区内 .docx/.xlsx 路径"}},
            ["path"],
        ),
        handler=read_office_document,
        mutating=False,
        confirm_required=False,
    ),
    "write_office_document": ToolSpec(
        name="write_office_document",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=write_capabilities_for_param,
        description=(
            "在工作区生成新的 DOCX/XLSX（M5 本地安全子集，不覆盖已有文件）："
            "DOCX 接受 paragraphs/tables；XLSX 接受 sheets/rows。"
            "输出使用同目录临时文件后原子提交，失败不留半截文件；"
            "不保留复杂样式/公式/宏，不声称 Office 往返保真。"
        ),
        parameters=_object_schema(
            {
                "path": {"type": "string", "minLength": 1, "description": "新的工作区 .docx/.xlsx 路径"},
                "format": {"type": "string", "enum": ["docx", "xlsx"], "description": "可选，必须与扩展名一致"},
                "paragraphs": {"type": "array", "items": {"type": "string"}},
                "tables": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                },
                "sheets": {"type": "array", "items": {"type": "object"}},
            },
            ["path"],
        ),
        handler=write_office_document,
        mutating=True,
        confirm_required=True,
    ),
    "write_file": ToolSpec(
        name="write_file",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=write_capabilities_for_param,
        description=(
            "在工作目录内新建或覆盖 UTF-8 文本文件（当前工作目录的绝对路径见系统提示；路径不得超出允许范围）。返回值含绝对路径，回答用户时用它。"
            "写操作受权限模式约束：readonly 一律拒绝；ask（默认）由真实用户审批后执行，"
            "工具结果会带 needs_confirmation，等待用户决定即可，不要自行补 confirm；"
            "auto 无需确认。"
            "目标已存在且未指定 overwrite=true 时拒绝写入，需改用 edit_file 或显式要求覆盖。"
            "同一会话里本工具已经写过的文件可以直接覆盖，无需 overwrite。"
            "当用户要求创建文件、写入内容、覆盖保存文档时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "项目根目录内的文件路径（相对路径或根内绝对路径），不允许 ../ 越界",
                },
                "content": {
                    "type": "string",
                    "description": "要写入文件的 UTF-8 文本内容",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": (
                        "可选：目标已存在时是否允许覆盖，默认 false。"
                        "同一会话里本工具已经写过的文件可直接覆盖，不需要该参数；"
                        "只有覆盖会话外已存在的文件才需要设为 true"
                    ),
                },
            },
            ["path", "content"],
        ),
        handler=write_file,
        # 阶段 III（P1 #12）：写文件属于 mutating，ask 模式必须确认。
        mutating=True,
        confirm_required=True,
    ),
    "edit_file": ToolSpec(
        name="edit_file",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=write_capabilities_for_param,
        description=(
            "对工作目录内的文本文件做精确字符串替换（当前工作目录的绝对路径见系统提示；返回值含绝对路径）：old 必须唯一命中，"
            "命中 0 次或多次都直接报错（多次命中时需补充更长且唯一的上下文，不会猜测）。"
            "写操作受权限模式约束：readonly 一律拒绝；ask（默认）由真实用户审批后执行，"
            "工具结果会带 needs_confirmation，等待用户决定即可，不要自行补 confirm；"
            "auto 无需确认。"
            "当用户要求修改文件中的某段内容、替换关键词时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "项目根目录内的文件路径（相对路径或根内绝对路径），不允许 ../ 越界",
                },
                "old": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要替换的原文本（必须与文件内容完全一致且只出现一次）",
                },
                "new": {
                    "type": "string",
                    "description": "替换后的新文本",
                },
            },
            ["path", "old", "new"],
        ),
        handler=edit_file,
        # 阶段 III（P1 #12）：编辑文件属于 mutating，ask 模式必须确认。
        mutating=True,
        confirm_required=True,
    ),
    "list_dir": ToolSpec(
        name="list_dir",
        capabilities=frozenset({"read_local"}),
        description=(
            "列出工作目录内的目录树（当前工作目录的绝对路径见系统提示），包含每个条目的类型、字节大小与文本行数"
            "（二进制文件行数显示为 -），最多递归 3 层，并排除 .git/.venv/__pycache__。"
            "当用户需要查看有哪些文件、目录结构长什么样时使用。"
        ),
        parameters=_object_schema(
            {
                "path": {
                    "type": "string",
                    "description": "可选：要列出的目录（默认为当前工作目录 \".\"），不允许 ../ 越界",
                },
                "depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "description": "可选：展开深度，1 表示只列一层，最大 3，默认 1",
                },
            },
            [],
        ),
        handler=list_dir,
        mutating=False,
    ),
    "grep_files": ToolSpec(
        name="grep_files",
        capabilities=frozenset({"read_local"}),
        description=(
            "在允许的文件范围内按正则搜索文本内容，一次返回多个文件的命中（file/line/text）；"
            "支持 glob 过滤（默认 \"**/*\"，例如 \"**/*.py\"）。"
            "需要跨文件查找代码、关键词或审计多个文件时**优先用这个**，"
            "不要一个一个调用 read_text_file。默认跳过 .git/.venv/__pycache__/node_modules "
            "与二进制文件；max_results（默认 50）和 max_chars（默认 8000）双重限流，"
            "超过任一上限会截断并标记 truncated=true，返回里的 notice 会提示缩小范围。"
            "只读，不改动工作区。"
        ),
        parameters=_object_schema(
            {
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要搜索的正则表达式，例如 \"def .*handler\"",
                },
                "path": {
                    "type": "string",
                    "description": "可选：搜索根目录（默认当前工作目录 \".\"），不允许 ../ 越界",
                },
                "glob": {
                    "type": "string",
                    "description": "可选：文件过滤 glob，默认 \"**/*\"；只搜索 Python 文件用 \"**/*.py\"",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "可选：最多返回多少条命中，默认 50",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 50000,
                    "description": "可选：本次返回内容的总字符上限，默认 8000",
                },
                "context_lines": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 20,
                    "description": "可选：每条命中前后各附带几行上下文，默认 0",
                },
            },
            ["pattern"],
        ),
        handler=grep_files,
        mutating=False,
    ),
    "read_many": ToolSpec(
        name="read_many",
        capabilities=frozenset({"read_local"}),
        description=(
            "一次批量读取最多 20 个文本文件，每个内容截断到 max_chars_per_file（默认 2000），"
            "整批返回内容总量受 max_total_chars（默认 20000）限制；"
            "返回每个文件的 path/content/truncated/chars/returned_chars，"
            "单个文件失败带 error 且不影响其他。达到总量上限时停止后续文件，"
            "返回 partial=true、unread 列表与 notice。"
            "需要查看多个文件（例如审计一批源码）时**优先用这个**，"
            "不要一个一个调用 read_text_file。路径必须在允许范围内。只读，不改动工作区。"
        ),
        parameters=_object_schema(
            {
                "paths": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {"type": "string", "minLength": 1},
                    "description": "要读取的文件路径列表（最多 20 个，相对路径按当前工作目录解析）",
                },
                "max_chars_per_file": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20000,
                    "description": "可选：每个文件返回的最大字符数，默认 2000",
                },
                "max_total_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100000,
                    "description": "可选：整批返回内容的总字符上限，默认 20000",
                },
            },
            ["paths"],
        ),
        handler=read_many,
        mutating=False,
    ),
    "propose_patch": _PROPOSE_PATCH_SPEC,
    "apply_patch": _APPLY_PATCH_SPEC,
    "download_url": ToolSpec(
        name="download_url",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=download_capabilities_for_params,
        description=(
            "把 http/https 链接的文件下载到工作区的 artifacts/ 目录，返回本地相对路径、"
            "字节数、sha256、内容类型与最终 URL。只接受 http/https，文件名不允许路径穿越；"
            "HTML 页面/错误页、超过大小上限、HTTP 错误或超时会删除临时文件并失败，"
            "不会留下半截文件；默认不覆盖已存在的文件。下载的内容只保存、不执行。"
            "属于 mutating 操作：readonly 拒绝；ask（默认）需真实用户审批后执行，"
            "工具结果带 needs_confirmation 时等待用户决定，不要自行补 confirm。"
            "当用户给出文件直链并要求保存/下载到本地时使用。"
        ),
        parameters=_object_schema(
            {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要下载的 http/https 链接",
                },
                "filename": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选：保存的文件名（仅文件名，不允许路径分隔符或 ..）",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_DOWNLOAD_BYTES,
                    "description": (
                        "可选：允许的最大字节数，默认 50 MiB，最多 200 MiB"
                    ),
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "可选：目标已存在时是否允许覆盖，默认 false",
                },
            },
            ["url"],
        ),
        handler=download_url,
        # 会写入 artifacts/，属 mutating；ask 模式必须经真实用户审批。
        mutating=True,
        confirm_required=True,
        returns_untrusted=True,
    ),
    "file_index_build": ToolSpec(
        name="file_index_build",
        capabilities=frozenset({"persist"}),
        description=(
            "为指定绝对路径目录建立或增量更新本地 SQLite FTS5 全文索引"
            "（索引库 DATA_DIR/file_index.sqlite）。"
            "跳过 .git/node_modules/__pycache__/.venv/dist/build、单文件超过 2MB "
            "以及二进制文件；mtime 未变的文件跳过，磁盘上已删除的文件从索引移除。"
            "默认索引 .txt/.md/.py/.js/.ts/.json/.csv/.html/.log，"
            "可用 extensions 覆盖；max_files 默认 5000。"
            "属于低风险写：readonly 拒绝；ask（默认）与 auto 直接执行，不打断对话。"
            "返回 indexed/skipped/removed/total。"
            "当用户要求建立文件索引、更新索引，或在搜索前先索引某个目录时使用。"
        ),
        parameters=_object_schema(
            {
                "root": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要索引的目录绝对路径，例如 \"D:/资料\"",
                },
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：本次最多处理多少个文件，默认 5000",
                },
                "extensions": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "minLength": 1},
                    "description": (
                        "可选：要索引的扩展名列表，默认 "
                        "[.txt,.md,.py,.js,.ts,.json,.csv,.html,.log]"
                    ),
                },
            },
            ["root"],
        ),
        handler=file_index_build,
        # 只写 DATA_DIR 下的索引库，不改动被索引目录；ask 模式不要求确认。
        mutating=True,
        confirm_required=False,
    ),
    "file_index_search": ToolSpec(
        name="file_index_search",
        capabilities=frozenset({"read_local"}),
        description=(
            "在本地文件索引中按关键词全文搜索文件内容（只读）："
            "返回命中文件的 path、name、命中前后约 80 字的 snippet、mtime 与 size，"
            "按相关度排序。query 是整体短语（自动加引号转义）；"
            "1~2 个字符的查询自动退化为子串匹配。"
            "可用 root 限定只搜索某个目录，limit 默认 20、最大 200；无结果时 results 为 []。"
            "索引必须先由 file_index_build 建立；跨目录查文件内容时优先用它，"
            "不要逐个调用 read_text_file。"
        ),
        parameters=_object_schema(
            {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "搜索关键词或短语",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "可选：最多返回多少个文件，默认 20，最大 200",
                },
                "root": {
                    "type": "string",
                    "description": "可选：只在该目录（绝对路径）内搜索",
                },
            },
            ["query"],
        ),
        handler=file_index_search,
        mutating=False,
        confirm_required=False,
    ),
    "file_index_status": ToolSpec(
        name="file_index_status",
        capabilities=frozenset({"read_local"}),
        description=(
            "查看本地文件索引概况（只读）：返回已索引的目录列表 roots、"
            "文件总数 total_files、总字节数 total_bytes 与最近一次构建时间 last_built。"
            "当用户询问索引状态、索引了哪些目录、有多少文件时使用。"
        ),
        parameters=_object_schema({}, []),
        handler=file_index_status,
        mutating=False,
        confirm_required=False,
    ),
    "file_index_clear": ToolSpec(
        name="file_index_clear",
        capabilities=frozenset({"delete"}),
        description=(
            "清空本地文件索引：传入 root 时只清该目录的记录，不传则清空全部。"
            "不会删除磁盘上的任何文件，只删除索引数据库里的记录。"
            "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI "
            "审批后执行，工具结果带 needs_confirmation 时等待用户决定，"
            "不要自行补 confirm；auto 无需确认。"
            "当用户明确要求清空索引、重置索引时使用。"
        ),
        parameters=_object_schema(
            {
                "root": {
                    "type": "string",
                    "description": "可选：只清理该目录（绝对路径）；省略则清空全部索引",
                }
            },
            [],
        ),
        handler=file_index_clear,
        mutating=True,
        confirm_required=True,
    ),
    "watch_add": ToolSpec(
        name="watch_add",
        capabilities=frozenset({"persist"}),
        description=(
            "新增一个本地监控项并立即记录一次当前状态。"
            "kind 支持 file（文件 mtime+size）、dir（直接子文件列表）、"
            "url（响应体 sha256，超时 10 秒）、process（tasklist / pgrep）。"
            "file/dir 的 target 必须是已存在的绝对或相对路径；url 必须以 http:// 或 "
            "https:// 开头；process 填写进程名（如 chrome.exe）。"
            "note 可选，用来提醒自己为什么盯它。"
            "属于低风险写：readonly 拒绝；ask（默认）与 auto 直接执行，不打断对话。"
            "返回新 watch 的 id、target 与 last_state。"
            "当用户要求盯住某个文件、目录、网页或进程的变化时使用。"
        ),
        parameters=_object_schema(
            {
                "kind": {
                    "type": "string",
                    "enum": ["file", "dir", "url", "process"],
                    "description": "监控类型：file / dir / url / process",
                },
                "target": {
                    "type": "string",
                    "minLength": 1,
                    "description": "监控目标：路径、URL 或进程名",
                },
                "note": {
                    "type": "string",
                    "description": "可选：备注，提醒自己为什么盯这件事",
                },
            },
            ["kind", "target"],
        ),
        handler=watch_add,
        # 只写 DATA_DIR/watches.json，低风险；ask 模式不要求确认。
        mutating=True,
        confirm_required=False,
    ),
    "watch_check": ToolSpec(
        name="watch_check",
        capabilities=frozenset({"read_local"}),
        description=(
            "重新检查所有已启用的监控项，比较当前状态与上次记录："
            "返回发生变化的条目 changed（含 id/kind/target/note）与未变化数量 unchanged。"
            "有变化时自动更新该项的 last_state 与 last_changed，后续检查不再重复告警；"
            "URL 请求失败记为 error 状态，不会中断其它监控项。"
            "可用 id 只检查单个监控项。只读：不改动用户工作区。"
            "当用户要求查看监控项有没有变化、巡检盯着的文件/网页/进程时使用。"
        ),
        parameters=_object_schema(
            {
                "id": {
                    "type": "string",
                    "description": "可选：只检查该 id 的监控项；省略则检查全部启用的项",
                }
            },
            [],
        ),
        handler=watch_check,
        mutating=False,
        confirm_required=False,
    ),
    "watch_list": ToolSpec(
        name="watch_list",
        capabilities=frozenset({"read_local"}),
        description=(
            "列出所有本地监控项（只读），返回 id、kind、target、note、enabled、"
            "last_state、last_changed 与 created_at。"
            "当用户询问正在盯哪些文件/目录/网页/进程、上次变化时间时使用。"
        ),
        parameters=_object_schema({}, []),
        handler=watch_list,
        mutating=False,
        confirm_required=False,
    ),
    "watch_remove": ToolSpec(
        name="watch_remove",
        capabilities=frozenset({"delete"}),
        description=(
            "按 id 删除一个本地监控项（只删 watches.json 里的记录，"
            "不会删除被监控的文件或目录）。"
            "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI "
            "审批后执行，工具结果带 needs_confirmation 时等待用户决定，"
            "不要自行补 confirm；auto 无需确认。"
            "当用户明确要求取消某个监控、不再盯某件事时使用。"
        ),
        parameters=_object_schema(
            {"id": {"type": "string", "minLength": 1, "description": "要删除的监控 id，例如 w_001"}},
            ["id"],
        ),
        handler=watch_remove,
        mutating=True,
        confirm_required=True,
    ),
    }
