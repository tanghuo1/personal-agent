"""本地文本文件读取工具：仅允许读取项目根目录内的文件，防止路径穿越。"""
from pathlib import Path

from agent import config as _config

from . import fail, ok, validate_params
from .path_safety import (
    is_link_like as _is_link_like,
    join_workspace_base,
    workspace_base_path,
)

# 单次返回的最大字符数，超出部分截断并标注
MAX_CHARS = 8000


def _workspace_root() -> Path:
    """返回读取工具的安全根：``config.workspace_root()``，不可用时回退当前目录。

    开发态是源码仓库根，打包态默认是进程当前工作目录（可用 ``AGENT_WORKSPACE``
    覆盖），因此 exe 从哪个目录启动就能读那里的文件。
    """
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def read_text_file(params: dict) -> dict:
    """读取项目工作目录内的文本文件。

    参数：params = {"path": str}，相对路径以 ``config.workspace_root()`` 为根
          （开发态是仓库根，打包态是启动目录）。
    返回：成功时 data = {"path": str, "content": str, "truncated": bool,
                          "total_chars": int, "max_chars": int}；
          越界、路径穿越、文件不存在时返回 ok: false。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return fail("path 必须是非空字符串")
    raw_path = raw_path.strip()

    # 显式拒绝 .. 路径穿越
    if ".." in Path(raw_path).parts:
        return fail("检测到路径穿越（..），拒绝读取")

    root = _workspace_root()
    unrestricted = _config.workspace_unrestricted()
    # B7：相对路径拼在真实工作目录（workspace_base）上；全盘模式下 root
    # 是盘符根，只用于边界检查。
    lexical = join_workspace_base(raw_path, root)
    if unrestricted:
        # resolve() 会跟随 junction；先按词法逐级拒绝链接。
        scan_from = Path(lexical.anchor) if lexical.anchor else root
        try:
            rel_parts = lexical.relative_to(scan_from).parts
        except ValueError:
            rel_parts = lexical.parts
        cursor = scan_from
        for part in rel_parts:
            cursor = cursor / part
            if _is_link_like(cursor):
                return fail("路径包含符号链接或联接点（symlink/junction），拒绝读取")
    try:
        target = lexical.resolve()
    except (OSError, RuntimeError) as exc:
        return fail(f"路径解析失败：{exc}")
    if not unrestricted and not target.is_relative_to(root):
        return fail("目标路径超出项目根目录，拒绝读取")

    if not target.exists():
        return fail(f"文件不存在：{raw_path}")
    if not target.is_file():
        return fail(f"路径不是文件：{raw_path}")

    try:
        # 用 errors="replace" 兜底，避免非法编码导致工具抛出异常
        content = target.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return fail(f"读取文件失败：{exc}")

    total = len(content)
    truncated = total > MAX_CHARS
    shown = content[:MAX_CHARS]
    if truncated:
        shown += f"\n\n[内容已截断：仅显示前 {MAX_CHARS} 个字符，总计 {total} 个字符]"

    # P0-1：回绝对路径；相对路径另存一份兼容字段。
    try:
        relative_path = target.relative_to(workspace_base_path(root)).as_posix()
    except ValueError:
        relative_path = str(target)
    data = {
        "path": str(target),
        "relativePath": relative_path,
        "content": shown,
        "truncated": truncated,
        "total_chars": total,
        "max_chars": MAX_CHARS,
    }
    message = (
        f"已读取文件（共 {total} 字符，已截断至 {MAX_CHARS} 字符）"
        if truncated
        else f"已读取文件（共 {total} 字符）"
    )
    return ok(data, message)
