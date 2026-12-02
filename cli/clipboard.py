"""系统剪贴板写入（SPEC-UI-replica-v3 6.4 / L3「鼠标 Copy 区域」）。

职责只有一个：把一段**纯文本**放进用户剪贴板，成功返回 ``True``，失败返回
``False``——**永不抛异常**（复制失败不能拆掉 TUI，也不能污染对话流）。

后端按平台顺序尝试（全部走 argv 列表，**禁止 shell=True**，每步都有超时）：

===========  ==========================================
平台         命令
===========  ==========================================
Windows      ``clip.exe``
macOS        ``pbcopy``
Linux        ``xclip -selection clipboard`` → ``wl-copy``
===========  ==========================================

平台内所有命令都失败（未安装 / 超时 / 非零退出）时，最后退回 **OSC52**：
``ESC ] 52 ; c ; <base64> BEL`` 直接写到标准输出，由终端自己转交系统剪贴板
（只在本进程 stdout 是 TTY 时尝试，避免往管道/日志里塞转义序列）。

编码口径：

- ``pbcopy`` / ``xclip`` / ``wl-copy`` 一律 UTF-8；
- ``clip.exe`` 是控制台程序，读 stdin 时按**当前代码页**解码，因此优先用
  ``locale.getpreferredencoding()``（中文 Windows 即 ``cp936``），编不出来时
  依次退 UTF-8、UTF-16LE；
- ``CREATE_NO_WINDOW`` 避免 Windows 上弹出黑色控制台窗口。

本模块不 import prompt_toolkit、不读配置，可脱机单测（测试里 patch
``subprocess.run`` / :func:`_system`）。
"""

from __future__ import annotations

import base64
import locale
import os
import shutil
import subprocess
import sys
from typing import Final, Sequence

__all__ = [
    "BACKENDS",
    "OSC52_PREFIX",
    "TIMEOUT_S",
    "available_backends",
    "backend_commands",
    "copy_text",
    "osc52_sequence",
    "probe_backends",
]

#: 单条剪贴板命令的超时（秒）：卡住的子进程不能拖住界面线程。
TIMEOUT_S: Final[float] = 2.0
#: OSC52 转义前缀（``ESC ] 52 ; c ; <base64> BEL``）。
OSC52_PREFIX: Final[str] = "\033]52;c;"
OSC52_SUFFIX: Final[str] = "\a"
#: Windows：不弹控制台窗口。
_CREATE_NO_WINDOW: Final[int] = 0x08000000

#: 各平台的后端命令（顺序即尝试顺序）。
BACKENDS: Final[dict[str, tuple[tuple[str, ...], ...]]] = {
    "windows": (("clip",),),
    "darwin": (("pbcopy",),),
    "linux": (
        ("xclip", "-selection", "clipboard"),
        ("wl-copy",),
    ),
}
#: 未知平台（BSD 等）按 Linux 口径试一遍。
_FALLBACK_BACKENDS: Final[tuple[tuple[str, ...], ...]] = BACKENDS["linux"]


def _system() -> str:
    """当前平台名（小写；测试里 patch 本函数即可切换后端分支）。"""
    return sys.platform if sys.platform in ("win32", "darwin") else "linux"


def _platform_key() -> str:
    """把 ``sys.platform`` 归一到 :data:`BACKENDS` 的键。"""
    current = _system()
    if current.startswith("win"):
        return "windows"
    if current == "darwin":
        return "darwin"
    return "linux"


def backend_commands(platform_key: str | None = None) -> tuple[tuple[str, ...], ...]:
    """该平台的后端命令列表（纯数据，便于探测与单测）。"""
    key = platform_key or _platform_key()
    return BACKENDS.get(key, _FALLBACK_BACKENDS)


def available_backends(platform_key: str | None = None) -> list[tuple[str, ...]]:
    """已安装（``shutil.which`` 命中）的后端命令；只探测，不执行。"""
    found: list[tuple[str, ...]] = []
    for argv in backend_commands(platform_key):
        if shutil.which(argv[0]):
            found.append(argv)
    return found


def osc52_sequence(text: str) -> str:
    """OSC52 复制序列（base64 后的 UTF-8 正文）。"""
    payload = base64.b64encode(str(text or "").encode("utf-8")).decode("ascii")
    return f"{OSC52_PREFIX}{payload}{OSC52_SUFFIX}"


def _encodings(argv: Sequence[str]) -> tuple[str, ...]:
    """某条命令的 stdin 编码尝试顺序（``clip.exe`` 需要本地代码页）。"""
    name = os.path.basename(argv[0]).lower()
    if name.startswith("clip"):
        preferred = ""
        try:
            preferred = locale.getpreferredencoding(False) or ""
        except Exception:  # noqa: BLE001 - 极端 locale 配置
            preferred = ""
        order = [preferred, "utf-8", "utf-16-le"]
        seen: list[str] = []
        for item in order:
            if item and item.lower() not in [known.lower() for known in seen]:
                seen.append(item)
        return tuple(seen)
    return ("utf-8",)


def _run(argv: Sequence[str], text: str, encoding: str) -> bool:
    """执行一条后端命令；成功（退出码 0）返回 ``True``。"""
    command = list(argv)
    if not shutil.which(command[0]):
        return False
    creationflags = _CREATE_NO_WINDOW if _platform_key() == "windows" else 0
    try:
        data = text.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    try:
        completed = subprocess.run(  # noqa: S603 - argv 列表，无 shell
            command,
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_S,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return int(getattr(completed, "returncode", 1)) == 0


def _write_osc52(text: str) -> bool:
    """把 OSC52 转义写进 stdout（仅 TTY；失败不抛）。"""
    try:
        if not sys.stdout.isatty():
            return False
        sys.stdout.write(osc52_sequence(text))
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - 任何 IO 异常都按失败处理
        return False
    return True


def copy_text(text: str) -> bool:
    """把 ``text`` 放进系统剪贴板；成功 ``True``，全失败 ``False``（不抛异常）。

    空文本直接返回 ``False``（没有可复制内容，也不该占用剪贴板）。
    """
    payload = str(text or "")
    if not payload:
        return False
    for argv in backend_commands():
        for encoding in _encodings(argv):
            if _run(argv, payload, encoding):
                return True
    return _write_osc52(payload)


def probe_backends(platform_key: str | None = None) -> dict[str, object]:
    """剪贴板后端探测结果（自检证据用，不执行任何复制）。

    返回：``{"platform", "candidates", "available", "osc52_tty"}``；
    ``candidates`` / ``available`` 都是 argv 列表，便于日志直读。
    """
    key = platform_key or _platform_key()
    try:
        osc52_tty = bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - 非常规 stdout
        osc52_tty = False
    return {
        "platform": key,
        "candidates": [list(argv) for argv in backend_commands(key)],
        "available": [list(argv) for argv in available_backends(key)],
        "osc52_tty": osc52_tty,
    }
