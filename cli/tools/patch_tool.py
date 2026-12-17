"""B12：合成项目补丁诊断与原子应用工具。

本模块只处理「已存在、UTF-8 文本、位于工作区内」的文件：

- :func:`propose_patch` 只读：解析有大小/文件数/hunk 数上限的 unified diff，
  校验所有路径都在 ``config.workspace_root()`` 内且不是符号链接/目录联接点，
  返回文件清单、增删行数、规范化预览与前后 sha256，不写任何文件；
- :func:`apply_patch` 会改文件（``mutating=True`` / ``confirm_required=True``）：
  重新解析并校验，全部 hunk 先计算成功后才写同目录临时文件，再原子替换；
  任一 hunk 上下文不匹配、写入或改名失败都会回滚已替换文件，不留半截结果。

路径安全边界与 ``file_tools`` 一致：拒绝 ``..`` 穿越、根外绝对路径、
符号链接与 Windows 目录联接点、二进制/NUL 与非法 UTF-8；绝对路径只有在
解析后仍位于工作区内时才接受。宿主 shell 不是沙箱，因此边界在工具层执行。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from agent import config as _config
from agent import file_history as _file_history

from . import fail, ok, validate_params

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
    """一个文件段的解析结果。"""

    path: str
    target: Path
    hunks: tuple[_Hunk, ...]
    additions: int
    deletions: int


@dataclass(frozen=True)
class _ParsedPatch:
    files: tuple[_FilePatch, ...]
    additions: int
    deletions: int
    hunks: int
    patch_bytes: int


@dataclass(frozen=True)
class _PreparedFile:
    """全部 hunk 已在内存中计算成功的文件，尚未写盘。"""

    path: str
    target: Path
    before: bytes
    after: bytes
    before_sha256: str
    after_sha256: str
    additions: int
    deletions: int
    hunks: int


@dataclass(frozen=True)
class _ApprovalBinding:
    """服务端保存的「本次审批预览」快照，只由 :func:`approval_preview` 创建。

    绑定按随机一次性令牌索引（不是补丁摘要），记录审批时看到的精确目标
    集合与前后哈希；同一补丁预览两次会得到两个独立绑定，互不覆盖。
    ``apply_patch`` 在 ask 模式下只能消费审批上下文提供的令牌，绝不接受
    模型参数里的任何令牌/哈希/路径字段。
    """

    paths: tuple[str, ...]
    targets: tuple[str, ...]
    hashes: tuple[tuple[str, str, str], ...]
    created: float
    expires: float


# 审批绑定只存在进程内存中：进程重启后必须重新预览/审批。条目有上限，
# 过期或最旧的先淘汰；所有读写都在锁内完成，daemon 并发 turn 安全。
_APPROVAL_BINDINGS: "OrderedDict[str, _ApprovalBinding]" = OrderedDict()
_APPROVAL_BINDINGS_LOCK = threading.Lock()


def _now() -> float:
    """返回绑定时钟；测试可替换以模拟过期。"""
    return time.monotonic()


def _remember_approval_binding(prepared: tuple[_PreparedFile, ...]) -> str:
    """保存一条新绑定并返回其一次性令牌；淘汰过期/最旧条目。"""
    token = secrets.token_urlsafe(32)
    now = _now()
    binding = _ApprovalBinding(
        paths=tuple(item.path for item in prepared),
        targets=tuple(str(item.target) for item in prepared),
        hashes=tuple(
            (item.path, item.before_sha256, item.after_sha256) for item in prepared
        ),
        created=now,
        expires=now + APPROVAL_BINDING_TTL_SECONDS,
    )
    with _APPROVAL_BINDINGS_LOCK:
        expired_keys = [
            key for key, item in _APPROVAL_BINDINGS.items() if now >= item.expires
        ]
        for key in expired_keys:
            del _APPROVAL_BINDINGS[key]
        _APPROVAL_BINDINGS[token] = binding
        while len(_APPROVAL_BINDINGS) > MAX_APPROVAL_BINDINGS:
            _APPROVAL_BINDINGS.popitem(last=False)
    return token


def _take_approval_binding(
    token: str | None, prepared: tuple[_PreparedFile, ...]
) -> tuple[_ApprovalBinding | None, str | None]:
    """按审批上下文令牌校验并一次性消费匹配的绑定。

    返回 ``(binding, None)`` 表示匹配且已消费；否则返回 ``(None, error_code)``，
    ``error_code`` 为 ``approval_binding_missing``（令牌缺失/不存在/已过期/
    已使用）或 ``approval_snapshot_changed``（路径/目标/前后哈希与审批快照
    不一致）。任何失败都会先丢弃该令牌对应绑定，避免失败后继续复用。
    绝不按补丁摘要回退查找。
    """
    if not isinstance(token, str) or not token:
        return None, "approval_binding_missing"
    now = _now()
    with _APPROVAL_BINDINGS_LOCK:
        binding = _APPROVAL_BINDINGS.get(token)
        if binding is None:
            return None, "approval_binding_missing"
        expired = now >= binding.expires
        paths = tuple(item.path for item in prepared)
        targets = tuple(str(item.target) for item in prepared)
        hashes = tuple(
            (item.path, item.before_sha256, item.after_sha256) for item in prepared
        )
        mismatch = (
            binding.paths != paths
            or binding.targets != targets
            or binding.hashes != hashes
        )
        if expired or mismatch:
            del _APPROVAL_BINDINGS[token]
        if expired:
            return None, "approval_binding_missing"
        if mismatch:
            return None, "approval_snapshot_changed"
        del _APPROVAL_BINDINGS[token]
        return binding, None


def _clear_approval_bindings() -> None:
    """清空绑定（测试隔离用；生产路径只按 TTL/上限淘汰）。"""
    with _APPROVAL_BINDINGS_LOCK:
        _APPROVAL_BINDINGS.clear()


def _discard_approval_binding(token: str | None) -> None:
    """丢弃指定令牌的绑定：失败的 apply 不得留下可复用的审批快照。"""
    if not isinstance(token, str) or not token:
        return
    with _APPROVAL_BINDINGS_LOCK:
        _APPROVAL_BINDINGS.pop(token, None)


def discard_approval_binding(token: str | None) -> None:
    """丢弃一次性审批令牌对应的绑定（审批后校验失败时使用）。"""
    _discard_approval_binding(token)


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


def _normalise_header_path(raw: str, root: Path) -> tuple[str, Path]:
    """把 ``---``/``+++`` 头里的路径解析为工作区内的相对路径与绝对目标。

    支持 git 的 ``a/`` / ``b/`` 前缀与制表符后的时间戳；拒绝 ``/dev/null``、
    引号路径、控制字符、``..`` 穿越、根外绝对路径、符号链接/联接点以及
    不存在的非普通文件。

    参数：raw 为头行 ``---``/``+++`` 后的原始文本；root 为已解析的工作区根。
    返回：(posix 相对路径, 已解析的绝对文件路径)。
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
    if os.name == "nt":
        # Windows 相对路径中的冒号会落到 NTFS 备用数据流；绝对路径只允许盘符冒号。
        if (not absolute and ":" in value) or (absolute and value.count(":") > 1):
            raise _PatchError("路径包含非法冒号（NTFS 数据流），拒绝操作")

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
        # 未解析前逐层检查链接，避免 resolve() 把根内链接折叠成根内真实路径。
        current = root
        for part in parts:
            current = current / part
            if _is_link(current):
                raise _PatchError(
                    f"目标路径包含符号链接或目录联接点，拒绝操作：{current}"
                )
        try:
            target = (root / value).resolve()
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
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        if not _config.workspace_unrestricted():
            raise _PatchError(f"目标路径超出工作区根目录，拒绝操作：{value}") from exc
        return str(target), target
    return relative.as_posix(), target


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


def _parse_patch(patch: str, root: Path) -> _ParsedPatch:
    """解析并静态校验整份 unified diff；失败抛 :class:`_PatchError`。"""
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
            old_path, old_target = _normalise_header_path(line[4:], root)
            new_path, new_target = _normalise_header_path(lines[index + 1][4:], root)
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
            )
        )
    return tuple(prepared)


def _prepare(patch: str, root: Path) -> tuple[_ParsedPatch, tuple[_PreparedFile, ...]]:
    """解析补丁并在内存中计算每个文件的新内容；不写盘。"""
    parsed = _parse_patch(patch, root)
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


def _bounded_text(text: str, limit: int) -> tuple[str, bool]:
    """把文本截断到 ``limit`` 字符以内；截断时追加显式标记。"""
    if len(text) <= limit:
        return text, False
    marker = f"\n… [预览已截断：仅显示前 {limit} 字符，共 {len(text)} 字符]\n"
    return text[:limit].rstrip("\n") + marker, True


def approval_preview(params: dict) -> dict[str, Any] | None:
    """为 ``apply_patch`` 审批生成只读、规范化的有界预览并登记一次性绑定。

    复用 :func:`_prepare` 的解析与 hunk 校验，绝不写盘；解析失败或参数
    不合法时返回 ``None``，让调用方回退到原始参数展示。成功时把本次
    预览的目标集合、前后 sha256 与过期时间保存为服务端绑定，并把随机
    一次性令牌放进返回值的 ``approvalToken`` 字段，供审批方随 allow
    决定交回；``apply_patch`` 只在真实审批上下文里消费该令牌。
    同一补丁预览两次会得到两个独立令牌/绑定，互不覆盖。
    """
    if not isinstance(params, dict):
        return None
    patch = params.get("patch")
    if not isinstance(patch, str) or not patch:
        return None
    root = _workspace_root()
    try:
        parsed, prepared = _prepare(patch, root)
    except Exception:  # noqa: BLE001 - 预览失败不得影响审批流程
        return None

    approval_token = _remember_approval_binding(prepared)

    diff, truncated = _bounded_text(
        _render_preview(parsed.files), APPROVAL_PREVIEW_MAX_DIFF
    )
    return {
        "kind": ACTION_APPLY_PATCH,
        "approvalToken": approval_token,
        "fileCount": len(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "files": [
            {
                "path": item.path,
                "hunks": item.hunks,
                "additions": item.additions,
                "deletions": item.deletions,
                "beforeSha256": item.before_sha256,
                "afterSha256": item.after_sha256,
            }
            for item in prepared
        ],
        "diff": diff,
        "diffTruncated": truncated,
    }


def _fallback_paths(patch: str, root: Path) -> list[str]:
    """尽力解析补丁涉及的路径：优先完整解析，失败时只扫描 ``+++`` 头。"""
    try:
        parsed = _parse_patch(patch, root)
    except Exception:  # noqa: BLE001 - 回退信息不得再抛错
        parsed = None
    if parsed is not None:
        return [item.path for item in parsed.files][:APPROVAL_FALLBACK_MAX_PATHS]

    paths: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        if not line.startswith("+++ "):
            continue
        value = line[4:].strip()
        if "\t" in value:
            value = value.split("\t", 1)[0].strip()
        value = value.replace("\\", "/")
        if value.startswith(("a/", "b/")):
            value = value[2:]
        if (
            not value
            or value == "/dev/null"
            or len(value) > APPROVAL_FALLBACK_MAX_PATH_CHARS
            or any(ord(char) < 32 for char in value)
        ):
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        paths.append(value)
        if len(paths) >= APPROVAL_FALLBACK_MAX_PATHS:
            break
    return paths


def approval_fallback(params: dict) -> dict[str, Any]:
    """预览不可用时构造有界回退信息（工具名、补丁摘要/长度、可解析路径）。

    CLI 用它在不向用户提问的情况下说明拒绝原因；返回内容不含原始 diff，
    路径条数与单条长度都有上限。绝不写盘。
    """
    info: dict[str, Any] = {
        "tool": ACTION_APPLY_PATCH,
        "patchSha256": None,
        "patchBytes": None,
        "paths": [],
    }
    if not isinstance(params, dict):
        return info
    patch = params.get("patch")
    if not isinstance(patch, str):
        return info
    try:
        raw = patch.encode("utf-8")
    except UnicodeEncodeError:
        # 非法 UTF-8 不可能通过预览；这里只为回显稳定的长度/摘要。
        raw = patch.encode("utf-8", "surrogatepass")
    info["patchSha256"] = hashlib.sha256(raw).hexdigest()
    info["patchBytes"] = len(raw)
    info["paths"] = _fallback_paths(patch, _workspace_root())
    return info


def _files_payload(prepared: tuple[_PreparedFile, ...]) -> list[dict[str, Any]]:
    """构造返回给上层的文件级摘要（含前后 sha256）。"""
    return [
        {
            "path": item.path,
            "hunks": item.hunks,
            "additions": item.additions,
            "deletions": item.deletions,
            "bytes_before": len(item.before),
            "bytes_after": len(item.after),
            "before_sha256": item.before_sha256,
            "after_sha256": item.after_sha256,
        }
        for item in prepared
    ]


def _call_approved(action: str) -> bool:
    """判断当前调用是否已获真实用户/UI 批准（注册表不可用时保守拒绝）。"""
    try:
        from .registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时按未批准处理
        return False
    try:
        return bool(is_tool_call_approved(action))
    except Exception:  # noqa: BLE001 - 判定异常按未批准处理
        return False


def _approval_token(action: str) -> str | None:
    """读取真实审批上下文随 allow 决定交回的一次性令牌。

    令牌只由 :func:`tools.registry.approval_token_for` 从 contextvar 提供；
    模型参数里的同名字段永远读不到，也没有按补丁摘要回退的路径。
    """
    try:
        from .registry import approval_token_for
    except Exception:  # noqa: BLE001 - 注册表不可用时按无令牌处理
        return None
    try:
        token = approval_token_for(action)
    except Exception:  # noqa: BLE001 - 读取异常按无令牌处理
        return None
    return token if isinstance(token, str) and token else None


def _permission_mode() -> str:
    """读取当前生效权限模式；配置读取失败按最保守的 ask 处理。"""
    try:
        return _config.get_permission_mode()
    except Exception:  # noqa: BLE001 - 配置读取失败按最保守的 ask 处理
        return _config.PERMISSION_MODE_ASK


def _permission_gate(action: str, paths: str) -> dict | None:
    """按权限模式判断 apply_patch 是否放行（第二层检查，防直接调用绕过）。"""
    mode = _permission_mode()
    if mode == _config.PERMISSION_MODE_READONLY:
        return fail(
            f"当前为只读模式（PERMISSION_MODE=readonly），拒绝 {action}：{paths}；"
            "如需修改文件请把权限模式切换为 ask 或 auto",
            {
                "permission_blocked": "readonly",
                "permission_mode": "readonly",
                "tool": action,
                "path": paths,
                "side_effect_state": "none",
                "partial_changes": False,
            },
        )
    if mode == _config.PERMISSION_MODE_ASK and not _call_approved(action):
        return {
            "ok": False,
            "data": {
                "needs_confirmation": True,
                "action": action,
                "tool": action,
                "path": paths,
                "permission_mode": "ask",
                "side_effect_state": "none",
                "partial_changes": False,
            },
            "message": (
                f"需要用户确认后才能执行：{action} {paths}；"
                "请先把将要做什么告知用户，并等待用户在终端/界面作出决定；"
                "不要自行补 confirm 或反复重试"
            ),
        }
    return None


def _assert_target_unchanged(item: _PreparedFile, root: Path) -> None:
    """写盘前重新校验路径不是链接且内容仍是本补丁计算时的版本。"""
    # 按补丁里的相对路径重新走一遍组件：防止解析后被替换成链接/联接点。
    current = root
    for part in PurePosixPath(item.path).parts:
        current = current / part
        if _is_link(current):
            raise _PatchError(
                f"目标路径在应用前变成符号链接或目录联接点：{current}",
                code="unsafe_path",
            )
    try:
        resolved = (root / item.path).resolve()
    except (OSError, RuntimeError) as exc:
        raise _PatchError(f"目标路径在应用前无法解析：{item.path}", code="changed") from exc
    if resolved != item.target:
        raise _PatchError(
            f"目标路径在应用前发生变化，拒绝覆盖：{item.path}", code="changed"
        )
    link_error = _link_error(item.target, root)
    if link_error:
        raise _PatchError(link_error, code="unsafe_path")
    if not item.target.exists() or not item.target.is_file():
        raise _PatchError(
            f"目标文件在应用前消失或不再是普通文件：{item.path}", code="changed"
        )
    try:
        current = item.target.read_bytes()
    except OSError as exc:
        raise _PatchError(
            f"目标文件在应用前无法读取：{item.path}（{exc}）", code="changed"
        ) from exc
    if hashlib.sha256(current).hexdigest() != item.before_sha256:
        raise _PatchError(
            f"目标文件在应用前发生变化，拒绝覆盖：{item.path}", code="changed"
        )


def _atomic_replace(source: Path, target: Path) -> None:
    """原子改名挂点；测试可替换它以模拟写入中途失败。"""
    os.replace(source, target)


def _temp_path(target: Path) -> Path:
    """在目标文件同目录生成唯一临时文件名（保证同文件系统内原子改名）。"""
    name = f".{target.name}.b12-{secrets.token_hex(8)}.tmp"
    return target.parent / name


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    """把一个临时文件写满并原子替换到目标路径（失败时清理临时文件）。"""
    temp = _temp_path(target)
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
        except OSError:
            pass
        _atomic_replace(temp, target)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass


def _write_prepared(prepared: tuple[_PreparedFile, ...], root: Path) -> None:
    """先写全部临时文件，再逐个原子替换；失败回滚已替换文件。"""
    temps: dict[Path, Path] = {}
    replaced: list[_PreparedFile] = []
    failure: _PatchError | None = None
    try:
        for item in prepared:
            _assert_target_unchanged(item, root)
            temp = _temp_path(item.target)
            with open(temp, "wb") as handle:
                handle.write(item.after)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp, stat.S_IMODE(item.target.stat().st_mode))
            except OSError:
                pass
            temps[item.target] = temp

        for item in prepared:
            _assert_target_unchanged(item, root)
            temp = temps[item.target]
            _atomic_replace(temp, item.target)
            replaced.append(item)
            del temps[item.target]
    except Exception as exc:  # noqa: BLE001 - 任何失败都必须回滚并转成工具错误
        rollback_errors: list[dict[str, str]] = []
        for item in reversed(replaced):
            try:
                _write_bytes_atomic(item.target, item.before)
            except Exception as rollback_exc:  # noqa: BLE001 - 回滚失败如实上报
                rollback_errors.append(
                    {"path": item.path, "error": str(rollback_exc)}
                )
        residual_paths = tuple(entry["path"] for entry in rollback_errors)
        rollback_ok = not residual_paths
        if isinstance(exc, _PatchError):
            failure = _PatchError(
                str(exc),
                code=exc.code,
                rolled_back=rollback_ok,
                residual_paths=residual_paths,
                rollback_errors=tuple(rollback_errors),
            )
        else:
            failure = _PatchError(
                f"应用补丁失败：{exc}",
                code="apply_failed",
                rolled_back=rollback_ok,
                residual_paths=residual_paths,
                rollback_errors=tuple(rollback_errors),
            )
    finally:
        for temp in temps.values():
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass

    if failure is not None:
        raise failure


def _failure(
    message: str,
    *,
    code: str,
    rolled_back: bool = False,
    side_effect_state: str = "none",
    partial_changes: bool = False,
    retryable: bool | None = None,
    writes: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict:
    """构造补丁失败的固定结构（明确声明副作用状态）。

    默认是「没有写入 / 已完整回滚」；回滚失败时必须由调用方显式传入
    ``side_effect_state="unknown"``、``partial_changes=True`` 与非零 writes，
    不能继续声称零副作用。
    """
    data: dict[str, Any] = {
        "error_code": code,
        "side_effect_state": side_effect_state,
        "partial_changes": partial_changes,
        "rolled_back": rolled_back,
        "writes": writes,
    }
    if retryable is not None:
        data["retryable"] = retryable
    if extra:
        data.update(extra)
    return fail(message, data)


def propose_patch(params: dict) -> dict:
    """只读解析并校验 unified diff，返回文件清单/增删行数/规范化预览。

    参数：params = {"patch": str}，patch 为 unified diff 文本。
    返回：成功时 data = {"applied": False, "writes": 0, "file_count", "files",
          "additions", "deletions", "hunks", "patch_bytes", "preview"}；
          files 每项含 path/hunks/additions/deletions/bytes_*/before_sha256/
          after_sha256。任何解析、边界或 hunk 校验失败返回 ok: false，且
          绝不写文件（``writes`` 为 0、``side_effect_state`` 为 none）。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    patch = checked.get("patch")
    if not isinstance(patch, str):
        return _failure(
            "patch 必须是字符串", code="invalid_params", extra={"writes": 0}
        )

    root = _workspace_root()
    try:
        parsed, prepared = _prepare(patch, root)
    except _PatchError as exc:
        return _failure(str(exc), code=exc.code, extra={"writes": 0})
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        return _failure(
            f"校验补丁失败：{exc}", code="internal_error", extra={"writes": 0}
        )

    data = {
        "applied": False,
        "writes": 0,
        "side_effect_state": "none",
        "partial_changes": False,
        "file_count": len(prepared),
        "files": _files_payload(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "patch_bytes": parsed.patch_bytes,
        "preview": _render_preview(parsed.files),
    }
    return ok(
        data,
        f"补丁可应用（预览，未写入）：{len(prepared)} 个文件，"
        f"+{parsed.additions} -{parsed.deletions}，{parsed.hunks} 个 hunk",
    )


def apply_patch(params: dict) -> dict:
    """原子应用工作区内的 unified diff；需真实审批（ask 模式）。

    参数：params = {"patch": str}；``confirm`` 参数不构成授权，任何哈希/
    路径/审批令牌字段都不被信任。ask 模式只消费真实审批上下文
    （``registry.approval_token_for``）提供的一次性令牌所对应的未过期
    预览绑定；同一补丁被预览两次也各用各的令牌，互不覆盖。令牌缺失、
    过期或目标集合/应用前哈希不匹配时返回 ``approval_binding_missing`` /
    ``approval_snapshot_changed``，不写任何文件并要求重新预览审批。
    返回：成功时 data = {"applied": True, "file_count", "files",
          "additions", "deletions", "hunks", "side_effect_state": "applied"}；
          files 每项含 before_sha256/after_sha256 与字节数。
          解析/hunk 校验/写入失败返回 ok: false、side_effect_state=none、
          partial_changes=false；写入中途失败会回滚已替换文件并在
          rolled_back 中如实报告结果。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    patch = checked.get("patch")
    if not isinstance(patch, str):
        return _failure("patch 必须是字符串", code="invalid_params")

    root = _workspace_root()
    mode = _permission_mode()
    approval_token = (
        _approval_token(ACTION_APPLY_PATCH)
        if mode == _config.PERMISSION_MODE_ASK
        else None
    )
    parsed: _ParsedPatch | None = None
    try:
        parsed = _parse_patch(patch, root)
        prepared = _prepare_from_parsed(parsed)
    except _PatchError as exc:
        if parsed is not None and mode == _config.PERMISSION_MODE_ASK:
            # 审批后快照已无法按原补丁计算：一并消费绑定，失败不得留下可复用授权。
            _discard_approval_binding(approval_token)
        return _failure(str(exc), code=exc.code, rolled_back=exc.rolled_back)
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        if parsed is not None and mode == _config.PERMISSION_MODE_ASK:
            _discard_approval_binding(approval_token)
        return _failure(f"校验补丁失败：{exc}", code="internal_error")

    paths = ", ".join(item.path for item in prepared)
    blocked = _permission_gate(ACTION_APPLY_PATCH, paths)
    if blocked is not None:
        return blocked

    # ask 模式：只认审批上下文里的令牌所对应的服务端预览快照。
    # 令牌一次性消费；缺失/过期/目标集合或哈希不一致都拒绝且不写盘。
    # 绝不按补丁摘要回退查找，模型参数里的令牌/哈希/路径都不被信任。
    if mode == _config.PERMISSION_MODE_ASK:
        binding, binding_error = _take_approval_binding(approval_token, prepared)
        if binding is None:
            if binding_error == "approval_snapshot_changed":
                message = (
                    "审批后的补丁快照已变化（目标路径、文件集合或应用前内容与"
                    "审批预览不一致），本次拒绝写入；请重新生成预览并再次审批"
                )
            else:
                message = (
                    "缺少与本次补丁完全匹配的审批令牌（未生成预览、已过期或已"
                    "使用），本次拒绝写入；请重新生成预览并再次审批"
                )
            return _failure(
                message,
                code=binding_error or "approval_binding_missing",
                retryable=True,
                extra={"requires_reapproval": True, "writes": 0},
            )

    try:
        _write_prepared(prepared, root)
    except _PatchError as exc:
        if exc.residual_paths:
            residual = "、".join(exc.residual_paths)
            return _failure(
                f"{exc}；回滚失败，以下文件可能保留新内容：{residual}",
                code=exc.code,
                rolled_back=False,
                side_effect_state="unknown",
                partial_changes=True,
                retryable=False,
                writes=len(exc.residual_paths),
                extra={
                    "residual_paths": list(exc.residual_paths),
                    "rollback_errors": [dict(entry) for entry in exc.rollback_errors],
                },
            )
        return _failure(
            str(exc),
            code=exc.code,
            rolled_back=exc.rolled_back,
            extra={"writes": 0},
        )
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        # 未经过 _write_prepared 的意外异常无法证明没有写入：按未知处理。
        return _failure(
            f"应用补丁失败：{exc}",
            code="apply_failed",
            rolled_back=False,
            side_effect_state="unknown",
            partial_changes=True,
            retryable=False,
            writes=len(prepared),
        )

    data = {
        "applied": True,
        "writes": len(prepared),
        "file_count": len(prepared),
        "files": _files_payload(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "patch_bytes": parsed.patch_bytes,
        "side_effect_state": "applied",
        "partial_changes": False,
        "rolled_back": False,
    }
    result = ok(
        data,
        f"已原子应用补丁：{len(prepared)} 个文件，"
        f"+{parsed.additions} -{parsed.deletions}，{parsed.hunks} 个 hunk",
    )
    records: list[dict[str, Any] | None] = []
    try:
        for item in prepared:
            records.append(
                _file_history.record_change(
                    item.target,
                    before=item.before,
                    after=item.after,
                    existed_before=True,
                    workspace_root=root,
                )
            )
        if any(isinstance(record, dict) for record in records):
            _file_history.attach_history_notices(result, records)
    except Exception:  # noqa: BLE001 - 历史记录失败不影响补丁结果
        pass
    return result


def build_tool_specs() -> tuple[Any, Any]:
    """构造 ``propose_patch`` / ``apply_patch`` 的 ToolSpec。

    注册表集成方（或测试）可循环调用 ``registry.register_tool(spec)``；
    本模块不修改 ``TOOL_REGISTRY``，避免与注册表模块产生导入环。
    """
    from .specs.base import ToolSpec, patch_capabilities_for_params

    patch_property = {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_PATCH_BYTES,
        "description": (
            "unified diff 文本（---/+++ 与 @@ hunk）；只允许修改已存在的 "
            "UTF-8 文本文件，路径必须位于工作区内"
        ),
    }
    propose = ToolSpec(
        name="propose_patch",
        capabilities=frozenset({"read_local"}),
        description=(
            "只读解析并校验工作区（workspace）内的受限 unified diff：仅允许修改"
            "已存在的 UTF-8 文本文件，路径必须在工作区内且不是符号链接/目录联接点；"
            f"补丁最多 {MAX_PATCH_BYTES} 字节、{MAX_FILES} 个文件、{MAX_HUNKS} 个 hunk、"
            f"单 hunk {MAX_HUNK_LINES} 行。返回文件清单、增删行数、前后 sha256 与"
            "规范化预览，不写入任何文件。用于诊断后先预览补丁。"
        ),
        parameters={
            "type": "object",
            "properties": {"patch": patch_property},
            "required": ["patch"],
            "additionalProperties": False,
        },
        handler=propose_patch,
        # 只读：只解析与读取目标文件，不修改工作区。
        mutating=False,
    )
    apply = ToolSpec(
        name="apply_patch",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=patch_capabilities_for_params,
        description=(
            "在工作区（workspace）内原子应用受限 unified diff：只允许修改已存在的"
            "UTF-8 文本文件，路径必须在工作区内且不是符号链接/目录联接点；"
            f"补丁最多 {MAX_PATCH_BYTES} 字节、{MAX_FILES} 个文件、{MAX_HUNKS} 个 hunk、"
            f"单 hunk {MAX_HUNK_LINES} 行。任一 hunk 上下文/校验/写入失败都会回滚全部"
            "文件，不留半截改动，并返回前后 sha256。属于 mutating 操作：readonly 拒绝，"
            "ask（默认）必须由真实用户审批，模型自行补 confirm 无效。"
        ),
        parameters={
            "type": "object",
            "properties": {"patch": patch_property},
            "required": ["patch"],
            "additionalProperties": False,
        },
        handler=apply_patch,
        mutating=True,
        confirm_required=True,
    )
    return propose, apply


__all__ = [
    "MAX_PATCH_BYTES",
    "MAX_FILES",
    "MAX_HUNKS",
    "MAX_HUNK_LINES",
    "MAX_FILE_BYTES",
    "APPROVAL_PREVIEW_MAX_DIFF",
    "APPROVAL_BINDING_TTL_SECONDS",
    "MAX_APPROVAL_BINDINGS",
    "APPROVAL_FALLBACK_MAX_PATHS",
    "APPROVAL_FALLBACK_MAX_PATH_CHARS",
    "ACTION_APPLY_PATCH",
    "propose_patch",
    "apply_patch",
    "approval_preview",
    "approval_fallback",
    "discard_approval_binding",
    "build_tool_specs",
]
