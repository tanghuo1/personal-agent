"""文件写/编辑与目录浏览工具（阶段 I-B）。

与 :mod:`tools.file_reader` 共用同一安全根：``agent.config.workspace_root()``
（开发态是源码仓库根，打包态是启动目录或 ``AGENT_WORKSPACE``）。
所有路径都必须落在该根目录内，越界（含 ``..`` 穿越）一律拒绝。

三个工具统一返回 ``{"ok": bool, "data": dict, "message": str}``：
- :func:`write_file` 新建或覆盖文本文件；
- :func:`edit_file` 精确字符串替换（命中 0 次或多次都拒绝，不猜）；
- :func:`list_dir` 输出目录树，带文件大小与文本行数（二进制以 ``-`` 表示）。

写操作与 :mod:`tools.shell_tool` 同口径受 ``agent.config.get_permission_mode()`` 约束：

- ``readonly``：write_file/edit_file 一律拒绝；
- ``ask``（默认）：只有真实用户/UI 审批后（内核通过
  ``tools.registry.approved_tool_call`` 建立作用域）才执行；模型参数里的
  ``confirm`` 不是授权来源，未获审批时返回 ``needs_confirmation``；
- ``auto``：无需确认，直接执行。

``list_dir`` / ``read_text_file`` 属于只读操作，不受该闸门影响。
"""
from __future__ import annotations

import contextlib
import contextvars
import inspect
import os
import threading
from pathlib import Path

from agent import config as _config
from agent import file_history as _file_history

from . import fail, ok, validate_params
from .path_safety import (
    canonical,
    colon_path_error,
    is_link_like,
    join_workspace_base,
    workspace_base_path,
)

# 目录树递归的最大深度（list_dir 的 depth 参数上限）。
MAX_TREE_DEPTH = 3
# 计算文本行数时读取的最大字节数；超过视为大文件，行数以 "-" 表示。
MAX_LINE_COUNT_BYTES = 2 * 1024 * 1024
# 目录树最多输出的条目数，防止在超大目录上把上下文撑爆。
MAX_TREE_ENTRIES = 500
# 目录树中始终排除的目录名。
EXCLUDED_DIRS = frozenset({".git", ".venv", "__pycache__"})
# 写操作的动作名，会写进 needs_confirmation 结果供上层提示用户。
ACTION_WRITE_FILE = "write_file"
ACTION_EDIT_FILE = "edit_file"

# ---------------------------------------------------------------------------
# 本会话写过的路径（write_file 覆盖判定）
# ---------------------------------------------------------------------------
# 目标语义：同一次会话里本工具写过的文件，可以直接覆盖；只有覆盖「会话外
# 已存在、本会话没写过」的文件才要求 overwrite=true。会话键按以下顺序解析：
# 1. 显式作用域（write_session_scope，嵌入/测试用）；
# 2. 调用栈上的 TurnContext.session_id（daemon 的 tool_node(state) 持有）；
# 3. CLI 的 HISTORY_FILE（多会话切换时每个会话一个历史文件）；
# 4. 进程级默认键。
_WRITE_SESSION_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "file_write_session_override", default=None
)
_WRITE_SESSIONS: dict[str, set[str]] = {}
_WRITE_LOCK = threading.Lock()
#: 单个会话最多记住多少条写过的路径（防止长期进程无限增长）。
_MAX_WRITE_PATHS_PER_SESSION = 500
_DEFAULT_WRITE_SESSION = "default"


@contextlib.contextmanager
def write_session_scope(session_id: str | None):
    """把文件写归属绑定到指定会话（嵌入/测试的显式入口）。

    daemon 正常运行时不需要调用：``_current_write_session()`` 会从
    ``tool_node(state)`` 的 ``TurnContext.session_id`` 自动取到会话键。
    """
    value = str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else None
    token = _WRITE_SESSION_OVERRIDE.set(value)
    try:
        yield
    finally:
        _WRITE_SESSION_OVERRIDE.reset(token)


def clear_session_writes(session_id: str | None = None) -> None:
    """清空某个会话（或全部会话）的「写过的路径」记录。"""
    with _WRITE_LOCK:
        if session_id is None:
            _WRITE_SESSIONS.clear()
        else:
            _WRITE_SESSIONS.pop(str(session_id), None)


def _session_from_call_stack() -> str | None:
    """从调用栈上的 ``tool_node(state)`` 读取本轮 TurnContext.session_id。

    这是不改 graph/runtime 的前提下，工具层拿到 daemon 会话 id 的最小方式；
    CLI（context=None）与直接调用（没有 state 帧）会返回 None。
    """
    frame = inspect.currentframe()
    try:
        while frame is not None:
            state = frame.f_locals.get("state")
            if isinstance(state, dict):
                context = state.get("context")
                session_id = getattr(context, "session_id", None)
                if isinstance(session_id, str) and session_id.strip():
                    return session_id.strip()
            frame = frame.f_back
    finally:
        del frame
    return None


def _current_write_session() -> str:
    """解析当前文件写操作所属的会话键（见上方优先级说明）。"""
    override = _WRITE_SESSION_OVERRIDE.get()
    if override:
        return override
    stack_session = _session_from_call_stack()
    if stack_session:
        return stack_session
    try:
        history = _config.get_session_history_file()
    except Exception:  # noqa: BLE001 - 配置不可用时回落到默认会话
        history = None
    if history is not None:
        return f"history:{os.path.normcase(str(history))}"
    return _DEFAULT_WRITE_SESSION


def _write_path_token(target: Path) -> str:
    """路径去重键：Windows 下大小写不敏感，避免同一文件换大小写绕过归属。"""
    return os.path.normcase(str(target))


def _session_wrote_path(session_key: str, target: Path) -> bool:
    token = _write_path_token(target)
    with _WRITE_LOCK:
        return token in _WRITE_SESSIONS.get(session_key, set())


def _mark_path_written(session_key: str, target: Path) -> None:
    token = _write_path_token(target)
    with _WRITE_LOCK:
        paths = _WRITE_SESSIONS.setdefault(session_key, set())
        if len(paths) < _MAX_WRITE_PATHS_PER_SESSION:
            paths.add(token)


def _workspace_root() -> Path:
    """返回写入工具的安全根：``config.workspace_root()``，不可用时回退当前目录。

    开发态是源码仓库根，打包态默认是进程当前工作目录（可用 ``AGENT_WORKSPACE``
    覆盖），因此 exe 从哪个目录启动就能在那里写文件。
    """
    try:
        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _resolve_in_root(raw_path: str) -> tuple[Path | None, str | None]:
    """把用户给的路径解析到项目根内。

    参数：raw_path 为用户传入的路径字符串。
    返回：(目标绝对路径, None) 或 (None, 错误说明)。
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path 必须是非空字符串"
    raw_path = raw_path.strip()

    # A5：不分平台拒绝路径里的冒号（唯一例外是开头盘符）。
    colon_error = colon_path_error(raw_path)
    if colon_error:
        return None, colon_error

    # 显式拒绝 .. 路径穿越
    if ".." in Path(raw_path).parts:
        return None, "检测到路径穿越（..），拒绝操作"

    root = _workspace_root()
    candidate = Path(raw_path)
    unrestricted = _config.workspace_unrestricted()
    if candidate.is_absolute():
        scan_from = Path(candidate.anchor) if unrestricted and candidate.anchor else root
        target_lexical = candidate
    else:
        # B7：相对路径拼在真实工作目录（workspace_base）上；全盘模式下
        # root 是盘符根，只用于边界检查。
        try:
            target_lexical = join_workspace_base(raw_path, root)
        except (OSError, RuntimeError) as exc:
            return None, f"路径解析失败：{exc}"
        scan_from = (
            Path(target_lexical.anchor)
            if unrestricted and target_lexical.anchor
            else root
        )
    if unrestricted:
        # 全盘模式：resolve() 会跟随 junction 到任意位置，因此必须先按词法
        # 逐级检查已存在的组件，拒绝穿过符号链接/联接点的写入。
        scan_error = _lexical_link_error(target_lexical, scan_from)
        if scan_error:
            return None, scan_error
    try:
        target = target_lexical.resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"路径解析失败：{exc}"
    if unrestricted:
        # 全盘模式：允许工作区外的绝对路径；``..`` 穿越已在上面拒绝。
        return target, None
    # 比较两边都走 canonical()：Windows 临时目录的 8.3 短名 root 与
    # resolve() 展开后的长名 target 字面不同，但指向同一目录。
    # 这里只是「是否同一目录」的比较；junction/符号链接的拒绝已在
    # 上面的 _lexical_link_error 按字面路径独立完成，不受影响。
    try:
        inside = canonical(target).is_relative_to(canonical(root))
    except (OSError, RuntimeError):
        inside = False
    if not inside:
        return None, "目标路径超出项目根目录，拒绝操作"
    return target, None


def _lexical_link_error(path: Path, scan_from: Path) -> str | None:
    """按词法逐级检查 path 的已存在组件是否含符号链接/联接点。"""
    try:
        relative_parts = path.relative_to(scan_from).parts
    except ValueError:
        relative_parts = path.parts
    cursor = scan_from
    for part in relative_parts:
        cursor = cursor / part
        if is_link_like(cursor):
            return "路径包含符号链接或联接点（symlink/junction），拒绝操作"
    return None


def _inside_root(path: Path) -> bool:
    """判断路径（解析软链后）是否仍位于项目根目录内。

    参数：path 为待判断的路径。
    返回：在根内返回 True，否则返回 False。
    """
    if _config.workspace_unrestricted():
        return True
    root = _workspace_root()
    try:
        # 同上：canonical 只用于比较，不改变安全语义。
        return canonical(path.resolve()).is_relative_to(canonical(root))
    except (OSError, RuntimeError, ValueError):
        return False


def _verify_write_parent(target: Path) -> str | None:
    """在写盘前复核目标父目录仍在工作区内且不含链接。

    与 :mod:`tools.ooxml_tool` 的 ``_verify_output_parent`` 同口径：
    逐级检查父目录组件，再解析父目录并确认仍在根内。调用方必须在
    ``_resolve_in_root`` 之后、``open`` 之前执行，以缩小父目录被替换为
    junction 的时间窗。
    """
    root = _workspace_root()
    parent = target.parent
    unrestricted = _config.workspace_unrestricted()
    if unrestricted:
        # 全盘模式：不再要求父目录在根内，但仍逐级拒绝链接/联接点。
        cursor = Path(parent.anchor) if parent.anchor else Path(parent.parts[0])
        try:
            relative_parts = parent.relative_to(cursor).parts
        except ValueError:
            relative_parts = parent.parts
    else:
        try:
            relative_parts = parent.relative_to(root).parts
        except ValueError:
            return "父目录不在项目根目录内，拒绝写入"
        cursor = root
    for part in relative_parts:
        cursor = cursor / part
        if is_link_like(cursor):
            return "父目录包含符号链接或联接点（symlink/junction），拒绝写入"
    try:
        resolved = parent.resolve()
        if not unrestricted and not resolved.is_relative_to(root):
            return "父目录解析后超出项目根目录，拒绝写入"
    except (OSError, RuntimeError, ValueError):
        return "父目录无法安全解析，拒绝写入"
    if not parent.is_dir():
        return "父目录不是目录，拒绝写入"
    return None


def _relative(path: Path) -> str:
    """返回相对真实工作目录（workspace_base）的 posix 风格路径。"""
    root = workspace_base_path(_workspace_root())
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _looks_binary(sample: bytes) -> bool:
    """判断字节样本是否像二进制（含 NUL 字节即视为二进制）。"""
    return b"\x00" in sample


def _count_lines(path: Path) -> int | str:
    """返回文本文件行数；二进制或过大文件返回 "-"。

    参数：path 为待统计的文件路径。
    返回：行数（int）或 "-"（字符串，表示不可用）。
    """
    try:
        size = path.stat().st_size
        if size > MAX_LINE_COUNT_BYTES:
            return "-"
        data = path.read_bytes()
    except OSError:
        return "-"
    if _looks_binary(data[:8192]):
        return "-"
    if not data:
        return 0
    # 以 "\n" 分行；末行无换行符时也算一行。
    lines = data.count(b"\n")
    if not data.endswith(b"\n"):
        lines += 1
    return lines


def _describe_entry(path: Path, name: str, is_dir: bool) -> dict:
    """构造目录树中单个条目的描述字典。"""
    entry: dict = {"name": name, "type": "dir" if is_dir else "file"}
    if is_dir:
        entry["size"] = "-"
        entry["lines"] = "-"
        return entry
    try:
        entry["size"] = path.stat().st_size
    except OSError:
        entry["size"] = "-"
    entry["lines"] = _count_lines(path)
    return entry


def _snapshot_before(target: Path) -> dict:
    """写前捕获原文件字节供 F13 文件历史备份；超过单文件上限时不读入内存。"""
    try:
        size = target.stat().st_size
    except OSError:
        size = None
    try:
        limit = _file_history.max_file_bytes()
    except Exception:  # noqa: BLE001 - 配置异常按可读处理
        limit = None
    if size is not None and limit is not None and size > limit:
        return {"before": None, "size_before": size, "oversize": True}
    try:
        return {
            "before": target.read_bytes(),
            "size_before": size,
            "oversize": False,
        }
    except OSError:
        return {"before": None, "size_before": size, "oversize": False}


def _attach_history(result: dict, record: dict | None) -> dict:
    """把 F13 文件历史提示合并进工具结果（失败不影响主结果）。"""
    if not isinstance(record, dict):
        return result
    try:
        return _file_history.attach_history_notices(result, [record])
    except Exception:  # noqa: BLE001
        return result


def _call_approved(action: str) -> bool:
    """判断当前调用是否已获真实用户/UI 批准。

    审批作用域只能由内核在审批回调返回 allow 后建立；模型参数里的
    ``confirm`` 不会被当作授权依据。注册表不可用时按未批准处理（保守拒绝）。
    """
    try:
        from tools.registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时保守拒绝
        return False
    try:
        return bool(is_tool_call_approved(action))
    except Exception:  # noqa: BLE001 - 判定异常按未批准处理
        return False


def _permission_gate(action: str, path: str) -> dict | None:
    """按当前权限模式判断写操作是否放行。

    参数：action 为工具动作名（write_file/edit_file），path 为用户给的路径。
    返回：None 表示放行；否则返回可直接回给调用方的拒绝结果。
          ask 模式未获审批时，data 带 ``needs_confirmation``/``action``/``path``。
    """
    mode = _config.get_permission_mode()
    if mode == _config.PERMISSION_MODE_READONLY:
        return fail(
            f"当前为只读模式（PERMISSION_MODE=readonly），拒绝 {action} 写操作：{path}；"
            "如需修改文件请把权限模式切换为 ask 或 auto"
        )
    if mode == _config.PERMISSION_MODE_ASK and not _call_approved(action):
        return {
            "ok": False,
            "data": {
                "needs_confirmation": True,
                "action": action,
                "path": path,
            },
            "message": (
                f"需要用户确认后才能执行：{action} {path}；"
                "请先把将要做什么告知用户，并等待用户在终端/界面作出决定；"
                "不要自行补 confirm 或反复重试"
            ),
        }
    return None


def write_file(params: dict) -> dict:
    """在项目根目录内新建或覆盖文本文件。

    参数：params = {"path": str, "content": str, "overwrite": bool（可选，默认 False）}。
          path 为项目根内的相对路径（或根内绝对路径），content 为写入的 UTF-8 文本。
          ``confirm`` 仅为内部旧调用方保留，不再参与授权（必须已有审批作用域）。
    返回：成功时 data = {"path", "bytes", "created", "overwritten", "parent_created"}；
          路径越界、已存在且未允许覆盖、写入失败时返回 ok: false；
          只读模式或 ask 模式未获审批时拒绝，其中 ask 未审批的 data 带 needs_confirmation。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return fail("path 必须是非空字符串")

    blocked = _permission_gate(ACTION_WRITE_FILE, raw_path.strip())
    if blocked is not None:
        return blocked

    content = checked.get("content")
    if content is None:
        content = ""
    if not isinstance(content, str):
        return fail("content 必须是字符串")

    overwrite = checked.get("overwrite", False)
    if not isinstance(overwrite, bool):
        return fail("overwrite 必须是布尔值")

    target, err = _resolve_in_root(raw_path)
    if target is None or err:
        return fail(err or "路径无效")
    assert target is not None

    existed = target.exists()
    session_key = _current_write_session()
    if existed and target.is_dir():
        return fail(f"目标是目录，无法写入：{_relative(target)}")
    if existed and not overwrite and not _session_wrote_path(session_key, target):
        return fail(
            f"文件已存在：{_relative(target)}。这是个已存在的文件（不是本次会话创建的）。"
            "要覆盖它，请在参数里加 overwrite: true；"
            "如果你只是想追加内容，用 edit_file。"
        )

    parent_created = False
    snapshot = (
        _snapshot_before(target)
        if existed
        else {"before": None, "size_before": None, "oversize": False}
    )
    try:
        if not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            parent_created = True
        parent_error = _verify_write_parent(target)
        if parent_error:
            return fail(parent_error)
        # 复查与 open 仍不是原子操作；这里把父目录被替换的窗口再收窄到
        # 一次 lstat 与 open 之间。路径级原子提交不在本工具能力范围内。
        if is_link_like(target.parent):
            return fail("父目录在写入前被替换为符号链接或联接点（symlink/junction），拒绝写入")
        # 用 newline="" 保持内容原样（不自动转换换行符）
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
    except OSError as exc:
        return fail(f"写入文件失败：{exc}")

    # 成功后登记归属：同一会话后续覆盖这个路径不再要求 overwrite。
    _mark_path_written(session_key, target)

    written = len(content.encode("utf-8"))
    # P0-1：必须回绝对路径。此前回相对路径，模型据此拼接出
    # C:\Users\aaa\... 这种不存在的"完整路径"报给用户。
    absolute = str(canonical(target))
    data = {
        "path": absolute,
        "relativePath": _relative(target),
        "bytes": written,
        "created": not existed,
        "overwritten": existed,
        "parent_created": parent_created,
    }
    verb = "覆盖" if existed else "写入"
    record = None
    try:
        record = _file_history.record_change(
            target,
            before=snapshot["before"],
            after=content.encode("utf-8"),
            existed_before=existed,
            size_before=snapshot["size_before"],
            oversize=snapshot["oversize"],
            workspace_root=workspace_base_path(_workspace_root()),
        )
    except Exception:  # noqa: BLE001 - 历史记录失败不影响写入结果
        record = None
    return _attach_history(
        ok(data, f"已{verb}文件：{absolute}（{written} 字节）"), record
    )


def edit_file(params: dict) -> dict:
    """对项目根目录内的文本文件做精确字符串替换。

    参数：params = {"path": str, "old": str, "new": str}。
          old 为要替换的原串（不可为空），new 为替换后的新串。
          ``confirm`` 仅为内部旧调用方保留，不再参与授权（必须已有审批作用域）。
    返回：成功时 data = {"path", "replacements", "old_length", "new_length", "bytes"}；
          old 命中 0 次或多次时返回 ok: false（多次命中时要求补充上下文，不做猜测）；
          只读模式或 ask 模式未获审批时拒绝，其中 ask 未审批的 data 带 needs_confirmation。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_path = checked.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return fail("path 必须是非空字符串")

    blocked = _permission_gate(ACTION_EDIT_FILE, raw_path.strip())
    if blocked is not None:
        return blocked

    old = checked.get("old")
    if not isinstance(old, str):
        return fail("old 必须是字符串")
    if old == "":
        return fail("old 不能为空字符串（无法定位替换位置）")

    new = checked.get("new")
    if new is None:
        new = ""
    if not isinstance(new, str):
        return fail("new 必须是字符串")

    target, err = _resolve_in_root(raw_path)
    if target is None or err:
        return fail(err or "路径无效")
    assert target is not None

    if not target.exists():
        return fail(f"文件不存在：{_relative(target)}")
    if not target.is_file():
        return fail(f"路径不是文件：{_relative(target)}")

    try:
        # 严格解码：非法 UTF-8 不做静默替换，避免把文件改坏。
        original = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return fail(f"文件不是合法 UTF-8 文本，拒绝编辑：{_relative(target)}")
    except OSError as exc:
        return fail(f"读取文件失败：{exc}")

    occurrences = original.count(old)
    if occurrences == 0:
        return fail(
            f"未找到待替换内容：文件 {_relative(target)} 中不存在 {old!r}；"
            "请确认 old 与文件内容完全一致（含缩进与换行）"
        )
    if occurrences > 1:
        return fail(
            f"待替换内容在文件 {_relative(target)} 中出现 {occurrences} 次，拒绝猜测："
            "请提供更长且唯一的上下文作为 old 再试"
        )

    updated = original.replace(old, new, 1)
    snapshot = _snapshot_before(target)
    try:
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
    except OSError as exc:
        return fail(f"写入文件失败：{exc}")

    # P0-1：同 write_file，回绝对路径。
    absolute = str(canonical(target))
    data = {
        "path": absolute,
        "relativePath": _relative(target),
        "replacements": 1,
        "old_length": len(old),
        "new_length": len(new),
        "bytes": len(updated.encode("utf-8")),
    }
    record = None
    try:
        record = _file_history.record_change(
            target,
            before=snapshot["before"],
            after=updated.encode("utf-8"),
            existed_before=True,
            size_before=snapshot["size_before"],
            oversize=snapshot["oversize"],
            workspace_root=workspace_base_path(_workspace_root()),
        )
    except Exception:  # noqa: BLE001 - 历史记录失败不影响编辑结果
        record = None
    return _attach_history(
        ok(data, f"已替换 1 处内容：{absolute}"), record
    )


def list_dir(params: dict) -> dict:
    """列出项目根目录内的目录树。

    参数：params = {"path": str（可选，默认 "."）, "depth": int（可选，默认 1，最大 3）}。
          depth 为 1 表示只列一层；depth 为 2/3 表示递归展开，最大深度 3。
    返回：成功时 data = {"path", "depth", "entries", "count", "truncated"}；
          entries 中每项为 {"name", "type", "size", "lines"}（二进制文件 lines 为 "-"）。
          路径越界、目标不是目录时返回 ok: false。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_path = checked.get("path", ".")
    if raw_path is None:
        raw_path = "."
    if not isinstance(raw_path, str) or not raw_path.strip():
        return fail("path 必须是非空字符串")

    depth = checked.get("depth", 1)
    if depth is None:
        depth = 1
    if isinstance(depth, bool) or not isinstance(depth, int):
        return fail("depth 必须是整数")
    if depth < 1:
        return fail("depth 至少为 1")
    if depth > MAX_TREE_DEPTH:
        return fail(f"depth 最多为 {MAX_TREE_DEPTH}")

    target, err = _resolve_in_root(raw_path)
    if target is None or err:
        return fail(err or "路径无效")
    assert target is not None

    if not target.exists():
        return fail(f"目录不存在：{_relative(target)}")
    if not target.is_dir():
        return fail(f"路径不是目录：{_relative(target)}")

    entries: list[dict] = []
    truncated = False

    def walk(directory: Path, level: int) -> None:
        nonlocal truncated
        try:
            children = sorted(
                directory.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())
            )
        except OSError:
            return
        for child in children:
            if truncated:
                return
            is_dir = child.is_dir()
            if is_dir and child.name in EXCLUDED_DIRS:
                continue
            if is_dir and not _inside_root(child):
                # 指向项目根外的符号链接：不展开，避免读到根外内容。
                continue
            entry = _describe_entry(child, child.name, is_dir)
            entry["path"] = _relative(child)
            # depth 表示相对目标目录的层级：1 = 直接子项，2 = 孙项，以此类推。
            entry["depth"] = level
            entries.append(entry)
            if len(entries) >= MAX_TREE_ENTRIES:
                truncated = True
                return
            if is_dir and level < depth:
                walk(child, level + 1)

    walk(target, 1)

    data = {
        "path": _relative(target),
        "depth": depth,
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }
    note = "（条目过多，已截断）" if truncated else ""
    return ok(data, f"已列出目录 {_relative(target)}：共 {len(entries)} 个条目{note}")


__all__ = ["write_file", "edit_file", "list_dir", "write_session_scope", "clear_session_writes"]
