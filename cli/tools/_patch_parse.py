"""补丁解析、路径校验与 hunk 应用（patch_tool 拆分）。"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from agent import config as _config

from .path_safety import colon_path_error, workspace_base_path


# 补丁文本（UTF-8 字节）上限；超过即拒绝，避免把上下文撑爆。
MAX_PATCH_BYTES = 256 * 1024
# 单次补丁最多涉及的文件数、hunk 总数与单个 hunk 的行数（新旧两侧分别计）。
MAX_FILES = 8
MAX_HUNKS = 32
MAX_HUNK_LINES = 400
# 单个目标文件读取/写入上限。
MAX_FILE_BYTES = 1024 * 1024
# 审批预览里最多展示的规范化 diff 字符数；超出部分截断并加标记。
APPROVAL_PREVIEW_MAX_DIFF = 8000
# 审批绑定（预览 → 应用）有效期与内存条目上限。
APPROVAL_BINDING_TTL_SECONDS = 600.0
MAX_APPROVAL_BINDINGS = 32
# 预览不可用时回退展示的路径条数与单条字符数上限。
APPROVAL_FALLBACK_MAX_PATHS = 8
APPROVAL_FALLBACK_MAX_PATH_CHARS = 200
# 写操作动作名，供权限闸门生成 needs_confirmation。
ACTION_APPLY_PATCH = "apply_patch"

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# 明确表示「新建/删除/重命名/复制/二进制」的 diff 元数据：超出本工具范围。
_UNSUPPORTED_PREFIXES = (
    "new file mode ",
    "deleted file mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "old mode ",
    "new mode ",
    "Binary files ",
    "GIT binary patch",
)


class _PatchError(ValueError):
    """补丁解析/校验/应用失败的内部异常，携带稳定 error_code。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_patch",
        rolled_back: bool = False,
        residual_paths: tuple[str, ...] = (),
        rollback_errors: tuple[dict[str, str], ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.rolled_back = rolled_back
        # 回滚失败时，这些路径可能仍保留补丁后的内容；错误逐条保留证据。
        self.residual_paths = residual_paths
        self.rollback_errors = rollback_errors


@dataclass(frozen=True)
class _DiffLine:
    """unified diff 中的一行：tag 为 ' ' / '-' / '+'。"""

    tag: str
    content: str
    no_newline: bool = False


@dataclass(frozen=True)
class _Hunk:
    """一个 ``@@`` hunk，位置语义与原 unified diff 一致（old_start 为 1 起）。"""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[_DiffLine, ...]

    @property
    def old_index(self) -> int:
        """返回 0 起的起始下标；``-0,0`` 的空旧侧表示在文件开头插入。"""
        return self.old_start - 1 if self.old_count else self.old_start


@dataclass(frozen=True)
class _FilePatch:
    """一个文件段的解析结果。

    ``path_base`` 是重建 ``path`` 用的基准：位于工作目录内时为该基准
    （workspace_base）；位于 base 外时为 None，此时 ``path`` 本身是绝对路径。
    """

    path: str
    target: Path
    hunks: tuple[_Hunk, ...]
    additions: int
    deletions: int
    path_base: Path | None


@dataclass(frozen=True)
class _ParsedPatch:
    files: tuple[_FilePatch, ...]
    additions: int
    deletions: int
    hunks: int
    patch_bytes: int


@dataclass(frozen=True)
class _PreparedFile:
    """全部 hunk 已在内存中计算成功的文件，尚未写盘。

    ``path_base`` 记录重建 ``path`` 用的基准（base 内为 workspace_base，
    base 外为 None 表示 ``path`` 本身就是绝对路径），写盘前校验用同一个基准。
    """

    path: str
    target: Path
    before: bytes
    after: bytes
    before_sha256: str
    after_sha256: str
    additions: int
    deletions: int
    hunks: int
    path_base: Path | None


def _workspace_root() -> Path:
    """返回补丁工具的工作区根；与 file_tools 一致，配置失败回退当前目录。"""
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _is_link(path: Path) -> bool:
    """判断路径本身是否为符号链接或 Windows 目录联接点（juncture）。"""
    try:
        if path.is_symlink():
            return True
        checker = getattr(path, "is_junction", None)
        if checker is not None and checker():
            return True
    except OSError:
        # 无法判定时按危险路径处理，宁拒绝不放过。
        return True
    return False


def _link_error(path: Path, root: Path) -> str | None:
    """沿根到目标的每一层检查符号链接/联接点，返回错误说明或 None。"""
    try:
        relative = path.relative_to(root)
    except ValueError:
        if not _config.workspace_unrestricted():
            return f"目标路径超出工作区根目录，拒绝操作：{path}"
        # 全盘模式：从盘符根逐层检查链接。
        anchor = Path(path.anchor) if path.anchor else Path(path.parts[0])
        try:
            relative = path.relative_to(anchor)
        except ValueError:
            return None
        root = anchor
    current = root
    for part in relative.parts:
        current = current / part
        if _is_link(current):
            return f"目标路径包含符号链接或目录联接点，拒绝操作：{current}"
    return None


def _normalise_header_path(
    raw: str, root: Path, base: Path | None = None
) -> tuple[str, Path, Path | None]:
    """把 ``---``/``+++`` 头里的路径解析为展示路径、绝对目标与重建基准。

    支持 git 的 ``a/`` / ``b/`` 前缀与制表符后的时间戳；拒绝 ``/dev/null``、
    引号路径、控制字符、``..`` 穿越、根外绝对路径、符号链接/联接点以及
    不存在的非普通文件。

    参数：raw 为头行 ``---``/``+++`` 后的原始文本；root 为已解析的工作区根。
    返回：(posix 相对路径或 base 外绝对路径字符串, 已解析的绝对文件路径,
    重建路径用的基准——base 内为 ``base``，base 外为 None)。
    异常：:class:`_PatchError`，消息为可读中文原因。
    """
    value = raw.strip()
    if "\t" in value:
        value = value.split("\t", 1)[0].strip()
    if not value:
        raise _PatchError("diff 文件头缺少路径")
    if value == "/dev/null":
        raise _PatchError(
            "只支持修改已存在的文件，拒绝新建/删除文件补丁（/dev/null）",
            code="unsupported_patch",
        )
    if value.startswith('"') or value.endswith('"'):
        raise _PatchError("不支持带引号的 diff 路径", code="unsupported_patch")
    if len(value) > 1024:
        raise _PatchError("diff 路径过长", code="too_large")
    if any(ord(char) < 32 for char in value):
        raise _PatchError("diff 路径包含控制字符，拒绝操作")
    # Windows 风格的路径分隔符按分隔符处理，防止 ..\ 逃逸绕过检查。
    value = value.replace("\\", "/")
    if value.startswith("a/") or value.startswith("b/"):
        value = value[2:]
    if not value:
        raise _PatchError("diff 文件头缺少路径")

    parts = PurePosixPath(value).parts
    if any(part == ".." for part in parts):
        raise _PatchError("检测到路径穿越（..），拒绝操作")
    absolute = value.startswith("/") or _DRIVE_RE.match(value) is not None
    # A5：不分平台拒绝冒号（Windows 上会落到 NTFS 数据流），唯一例外是开头盘符。
    colon_error = colon_path_error(value)
    if colon_error:
        raise _PatchError(colon_error)

    if absolute:
        candidate = Path(value)
        # 绝对路径也要按用户写出的组件逐层查链接，不能只看 resolve 后的真实路径。
        try:
            lexical = candidate.relative_to(root)
            lexical_base = root
        except ValueError:
            lexical = None
            lexical_base = root
        if lexical is None and _config.workspace_unrestricted():
            # 全盘模式：绝对路径可能在工作区外，仍要按词法从盘符根逐级查链接。
            anchor = Path(candidate.anchor) if candidate.anchor else Path(candidate.parts[0])
            try:
                lexical = candidate.relative_to(anchor)
                lexical_base = anchor
            except ValueError:
                lexical = None
        if lexical is not None:
            current = lexical_base
            for part in lexical.parts:
                current = current / part
                if _is_link(current):
                    raise _PatchError(
                        f"目标路径包含符号链接或目录联接点，拒绝操作：{current}"
                    )
        try:
            target = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise _PatchError(f"路径解析失败：{exc}") from exc
        inside = False
        try:
            inside = target.is_relative_to(root)
        except (OSError, RuntimeError, ValueError):
            inside = False
        if not inside and not _config.workspace_unrestricted():
            raise _PatchError(f"目标路径超出工作区根目录，拒绝操作：{value}")
        link_error = _link_error(target, root)
    else:
        join_base = base if base is not None else root
        # 未解析前逐层检查链接，避免 resolve() 把根内链接折叠成根内真实路径。
        current = join_base
        for part in parts:
            current = current / part
            if _is_link(current):
                raise _PatchError(
                    f"目标路径包含符号链接或目录联接点，拒绝操作：{current}"
                )
        # B7：相对路径拼在真实工作目录（workspace_base）上；全盘模式下
        # root 是盘符根，只用于边界检查。
        try:
            target = (join_base / value).resolve()
        except (OSError, RuntimeError) as exc:
            raise _PatchError(f"路径解析失败：{exc}") from exc
        try:
            inside = target.is_relative_to(root)
        except (OSError, RuntimeError, ValueError):
            inside = False
        if not inside and not _config.workspace_unrestricted():
            raise _PatchError(f"目标路径超出工作区根目录，拒绝操作：{value}")
        link_error = _link_error(target, root)

    if link_error:
        raise _PatchError(link_error)
    if not target.exists():
        raise _PatchError(
            f"只支持修改已存在的文件，目标不存在：{value}", code="missing_file"
        )
    if not target.is_file():
        raise _PatchError(f"目标不是普通文件：{value}", code="not_a_file")
    display_base = base if base is not None else root
    try:
        relative = target.relative_to(display_base)
    except ValueError as exc:
        if not _config.workspace_unrestricted():
            raise _PatchError(
                f"目标路径超出工作区根目录，拒绝操作：{value}"
            ) from exc
        # A1：base 外保留绝对路径，不再算成相对盘符根。
        return str(target), target, None
    return relative.as_posix(), target, display_base


def _parse_hunk(lines: list[str], index: int) -> tuple[_Hunk, int]:
    """解析从 index 开始的单个 hunk，返回 (hunk, 下一个未消费行号)。"""
    header = lines[index]
    match = _HUNK_RE.match(header)
    if match is None:
        raise _PatchError(f"hunk 头格式错误：{header[:80]!r}", code="bad_hunk")
    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_start = int(match.group(3))
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    if old_count > MAX_HUNK_LINES or new_count > MAX_HUNK_LINES:
        raise _PatchError(
            f"单个 hunk 行数超限：最多 {MAX_HUNK_LINES} 行", code="too_large"
        )
    if old_count == 0 and new_count == 0:
        raise _PatchError("空 hunk（新旧行数都为 0）没有意义，拒绝", code="bad_hunk")

    entries: list[_DiffLine] = []
    old_seen = 0
    new_seen = 0
    cursor = index + 1
    while cursor < len(lines) and (old_seen < old_count or new_seen < new_count):
        line = lines[cursor]
        if line.startswith("\\ "):
            if not entries:
                raise _PatchError("换行标记前没有可标注的行", code="bad_hunk")
            entries[-1] = replace(entries[-1], no_newline=True)
            cursor += 1
            continue
        if not line:
            raise _PatchError(
                "hunk 内出现空行；上下文空行应写作单个空格", code="bad_hunk"
            )
        # 注意：删除内容以 "-- " 开头时，diff 行会是 "--- ..."，属于合法
        # 删除行而不是文件头；这里只把真正的下一 hunk/元数据行当作截断。
        if line.startswith(("@@ ", "diff --git ")):
            raise _PatchError("hunk 行数不足（提前遇到下一段头）", code="bad_hunk")
        tag = line[0]
        if tag not in (" ", "+", "-"):
            raise _PatchError(
                f"非法 hunk 行前缀 {tag!r}：只允许空格/+/-/\\\\", code="bad_hunk"
            )
        entries.append(_DiffLine(tag, line[1:]))
        if tag == " ":
            old_seen += 1
            new_seen += 1
        elif tag == "-":
            old_seen += 1
        else:
            new_seen += 1
        if old_seen > old_count or new_seen > new_count:
            raise _PatchError(
                "hunk 行数与头部声明不一致（行数超出）", code="bad_hunk"
            )
        cursor += 1

    if old_seen != old_count or new_seen != new_count:
        raise _PatchError(
            f"hunk 行数与头部声明不一致：声明 -{old_count}/+{new_count}，"
            f"实际 -{old_seen}/+{new_seen}",
            code="bad_hunk",
        )
    # 行数刚够时，末尾可能还有一条 “No newline at end of file” 标记。
    if cursor < len(lines) and lines[cursor].startswith("\\ "):
        entries[-1] = replace(entries[-1], no_newline=True)
        cursor += 1

    return (
        _Hunk(
            old_start=old_start,
            old_count=old_count,
            new_start=new_start,
            new_count=new_count,
            lines=tuple(entries),
        ),
        cursor,
    )


def _parse_patch(patch: str, root: Path, base: Path | None = None) -> _ParsedPatch:
    """解析并静态校验整份 unified diff；失败抛 :class:`_PatchError`。

    root 是安全边界（全盘模式为盘符根）；base 是相对路径基准（默认
    workspace_base_path(root)，受限模式下与 root 相同）。
    """
    if base is None:
        base = workspace_base_path(root)
    if not isinstance(patch, str):
        raise _PatchError("patch 必须是字符串", code="invalid_params")
    if not patch.strip():
        raise _PatchError("patch 不能为空")
    try:
        raw = patch.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _PatchError("patch 不是合法 UTF-8 文本", code="binary_patch") from exc
    if len(raw) > MAX_PATCH_BYTES:
        raise _PatchError(
            f"补丁大小超限：{len(raw)} 字节，最多 {MAX_PATCH_BYTES} 字节",
            code="too_large",
        )
    if b"\x00" in raw:
        raise _PatchError("补丁包含 NUL/二进制内容，拒绝解析", code="binary_patch")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _PatchError("补丁不是合法 UTF-8 文本", code="binary_patch") from exc

    lines = text.splitlines()
    files: list[_FilePatch] = []
    seen_targets: set[str] = set()
    total_hunks = 0
    total_additions = 0
    total_deletions = 0
    index = 0

    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.startswith("diff --git "):
            # 路径以随后的 ---/+++ 头为准，避免解析带空格的 diff --git 行。
            index += 1
            continue
        if line.startswith(_UNSUPPORTED_PREFIXES):
            raise _PatchError(
                "只支持修改已存在的普通文本文件；拒绝新建/删除/重命名/"
                "复制/模式变更/二进制补丁",
                code="unsupported_patch",
            )
        if line.startswith("index "):
            index += 1
            continue
        if line.startswith("--- "):
            if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
                raise _PatchError("diff 文件头不完整：--- 之后缺少 +++ 行")
            old_path, old_target, _old_base = _normalise_header_path(
                line[4:], root, base
            )
            new_path, new_target, new_base = _normalise_header_path(
                lines[index + 1][4:], root, base
            )
            if old_path != new_path or old_target != new_target:
                raise _PatchError(
                    f"不支持重命名/路径不一致的补丁：{old_path!r} → {new_path!r}",
                    code="unsupported_patch",
                )
            norm_key = os.path.normcase(str(new_target))
            if norm_key in seen_targets:
                raise _PatchError(f"同一文件在补丁中出现多次：{new_path}")
            if len(files) >= MAX_FILES:
                raise _PatchError(
                    f"补丁涉及文件数超限：最多 {MAX_FILES} 个文件", code="too_large"
                )
            seen_targets.add(norm_key)
            index += 2

            hunks: list[_Hunk] = []
            while index < len(lines) and lines[index].startswith("@@ "):
                hunk, index = _parse_hunk(lines, index)
                hunks.append(hunk)
                if total_hunks + len(hunks) > MAX_HUNKS:
                    raise _PatchError(
                        f"补丁 hunk 数超限：最多 {MAX_HUNKS} 个", code="too_large"
                    )
            if not hunks:
                raise _PatchError(f"文件 {new_path} 的 diff 段缺少 hunk", code="bad_hunk")
            additions = sum(
                1 for hunk in hunks for entry in hunk.lines if entry.tag == "+"
            )
            deletions = sum(
                1 for hunk in hunks for entry in hunk.lines if entry.tag == "-"
            )
            files.append(
                _FilePatch(
                    path=new_path,
                    target=new_target,
                    hunks=tuple(hunks),
                    additions=additions,
                    deletions=deletions,
                    path_base=new_base,
                )
            )
            total_hunks += len(hunks)
            total_additions += additions
            total_deletions += deletions
            continue
        if line.startswith("+++ "):
            raise _PatchError("diff 文件头不完整：+++ 之前缺少 --- 行")
        if line.startswith("@@ "):
            raise _PatchError("hunk 之前缺少 ---/+++ 文件头", code="bad_hunk")
        raise _PatchError(
            f"无法识别的 diff 行：{line[:80]!r}", code="unsupported_patch"
        )

    if not files:
        raise _PatchError("未检测到可应用的文件段（需要 ---/+++ 与 @@ hunk）")
    return _ParsedPatch(
        files=tuple(files),
        additions=total_additions,
        deletions=total_deletions,
        hunks=total_hunks,
        patch_bytes=len(raw),
    )


def _read_existing_text(target: Path) -> tuple[bytes, str]:
    """读取目标文件并校验大小/二进制/UTF-8；失败抛 :class:`_PatchError`。"""
    try:
        if target.stat().st_size > MAX_FILE_BYTES:
            raise _PatchError(
                f"目标文件超过 {MAX_FILE_BYTES} 字节上限：{target.name}",
                code="too_large",
            )
        data = target.read_bytes()
    except _PatchError:
        raise
    except OSError as exc:
        raise _PatchError(f"读取目标文件失败：{exc}", code="missing_file") from exc
    if b"\x00" in data:
        raise _PatchError(f"目标是二进制文件（含 NUL），拒绝修改：{target.name}", code="binary_file")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _PatchError(
            f"目标不是合法 UTF-8 文本，拒绝修改：{target.name}", code="binary_file"
        ) from exc
    return data, text


def _split_keepends(text: str) -> list[str]:
    """只按 ``\\n`` 切行并保留行尾，避免 ``str.splitlines`` 吞掉其他控制符。"""
    if not text:
        return []
    lines: list[str] = []
    start = 0
    while True:
        newline = text.find("\n", start)
        if newline == -1:
            if start < len(text):
                lines.append(text[start:])
            return lines
        lines.append(text[start : newline + 1])
        start = newline + 1


def _line_body(line: str) -> str:
    """去掉行尾 ``\\n`` 与可选 ``\\r``，得到 diff 中比较的正文。"""
    if line.endswith("\n"):
        line = line[:-1]
        if line.endswith("\r"):
            line = line[:-1]
    return line


def _detect_newline(text: str) -> str:
    """按首个换行符推断新增行应使用的换行风格。"""
    newline = text.find("\n")
    if newline <= 0:
        return "\n"
    return "\r\n" if text[newline - 1] == "\r" else "\n"


def _apply_hunks(file_patch: _FilePatch, text: str) -> str:
    """在内存中把全部 hunk 应用到文本；任何上下文/位置不匹配都抛错。"""
    old_lines = _split_keepends(text)
    newline = _detect_newline(text)
    output: list[str] = []
    cursor = 0
    previous_end = 0

    for hunk in file_patch.hunks:
        start = hunk.old_index
        if start < 0:
            raise _PatchError("hunk 起始行号非法", code="bad_hunk")
        if start < previous_end:
            raise _PatchError("hunk 重叠或顺序错误，拒绝应用", code="bad_hunk")
        if start > len(old_lines):
            raise _PatchError(
                f"hunk 起始位置超出文件：第 {hunk.old_start} 行", code="checksum"
            )
        output.extend(old_lines[cursor:start])
        position = start
        for entry in hunk.lines:
            if entry.tag in (" ", "-"):
                if position >= len(old_lines):
                    raise _PatchError(
                        f"hunk 超出文件末尾（期望第 {position + 1} 行）",
                        code="checksum",
                    )
                raw = old_lines[position]
                if _line_body(raw) != entry.content:
                    raise _PatchError(
                        f"hunk 上下文校验失败（第 {position + 1} 行）：期望 "
                        f"{entry.content!r}，实际 {_line_body(raw)!r}",
                        code="checksum",
                    )
                if entry.tag == " ":
                    if entry.no_newline and raw.endswith("\n"):
                        raise _PatchError(
                            f"hunk 换行标记与文件不一致（第 {position + 1} 行）",
                            code="checksum",
                        )
                    output.append(raw)
                position += 1
            else:
                output.append(entry.content + ("" if entry.no_newline else newline))
        cursor = position
        previous_end = position

    output.extend(old_lines[cursor:])
    return "".join(output)


def _prepare_from_parsed(parsed: _ParsedPatch) -> tuple[_PreparedFile, ...]:
    """在内存中计算每个文件的新内容；不写盘。失败抛 :class:`_PatchError`。"""
    prepared: list[_PreparedFile] = []
    for file_patch in parsed.files:
        before, text = _read_existing_text(file_patch.target)
        after_text = _apply_hunks(file_patch, text)
        after = after_text.encode("utf-8")
        if len(after) > MAX_FILE_BYTES:
            raise _PatchError(
                f"应用后文件超过 {MAX_FILE_BYTES} 字节上限：{file_patch.path}",
                code="too_large",
            )
        prepared.append(
            _PreparedFile(
                path=file_patch.path,
                target=file_patch.target,
                before=before,
                after=after,
                before_sha256=hashlib.sha256(before).hexdigest(),
                after_sha256=hashlib.sha256(after).hexdigest(),
                additions=file_patch.additions,
                deletions=file_patch.deletions,
                hunks=len(file_patch.hunks),
                path_base=file_patch.path_base,
            )
        )
    return tuple(prepared)


def _prepare(
    patch: str, root: Path, base: Path | None = None
) -> tuple[_ParsedPatch, tuple[_PreparedFile, ...]]:
    """解析补丁并在内存中计算每个文件的新内容；不写盘。"""
    parsed = _parse_patch(patch, root, base)
    return parsed, _prepare_from_parsed(parsed)


def _render_preview(files: tuple[_FilePatch, ...]) -> str:
    """把解析结果渲染成规范化的 unified diff 预览（不含原始元数据噪音）。"""
    parts: list[str] = []
    for file_patch in files:
        parts.append(f"--- a/{file_patch.path}\n+++ b/{file_patch.path}\n")
        for hunk in file_patch.hunks:
            parts.append(
                f"@@ -{hunk.old_start},{hunk.old_count} "
                f"+{hunk.new_start},{hunk.new_count} @@\n"
            )
            for entry in hunk.lines:
                parts.append(entry.tag + entry.content + "\n")
                if entry.no_newline:
                    parts.append("\\ No newline at end of file\n")
    return "".join(parts)
