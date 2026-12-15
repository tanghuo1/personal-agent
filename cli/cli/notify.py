"""桌面通知（W4 阶段 V / MASTER-PLAN P2 #18）。

只用标准库，不新增第三方依赖：

- **Windows**：PowerShell 调用 WinRT ``Windows.UI.Notifications`` 弹 Toast。
  用环境变量把标题/正文传进脚本，避免引号注入；AUMID 用系统已注册的
  PowerShell 标识（未注册的 AppUserModelID 会被系统静默丢弃）。
- **macOS**：``osascript -e 'display notification ... with title ...'``。
- **Linux**：``notify-send``。
- 全部失败时回退终端 bell（``\\a``），保证“通知过”这件事至少出现在终端里。
- ``NOTIFY_DESKTOP=0`` 时整体关闭（:func:`agent.config.get_notify_desktop`）。

调用方通常是后台任务完成回调 ``cli.app``；本模块不依赖 CLI 渲染层，
非 TTY 场景直接返回 False 即可。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys

logger = logging.getLogger(__name__)

#: Toast 里显示的 AppUserModelID。PowerShell 的 AUMID 是系统预注册的，
#: 用它弹 Toast 不需要安装任何应用（自定义 AUMID 在未注册时会被系统丢弃）。
WINDOWS_TOAST_APP_ID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
#: 调用外部通知程序的超时（秒）：Toast 首次启动 PowerShell 需要 1–3 秒。
NOTIFY_TIMEOUT_S = 15.0

#: Windows Toast 的 PowerShell 脚本：标题/正文从环境变量读入并转义。
_WINDOWS_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$title = [System.Security.SecurityElement]::Escape($env:PA_NOTIFY_TITLE)
$body = [System.Security.SecurityElement]::Escape($env:PA_NOTIFY_BODY)
$xmlText = "<toast><visual><binding template='ToastGeneric'><text>$title</text><text>$body</text></binding></visual></toast>"
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($xmlText)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('__APP_ID__')
# Setting 不是 Enabled 时 Toast 会被系统静默丢弃：直接报错，让调用方回退 bell。
if ($notifier.Setting.ToString() -ne 'Enabled') { throw "toast setting: $($notifier.Setting)" }
$notifier.Show($toast)
""".strip()


def _clean(text: object, limit: int = 200) -> str:
    """把任意值压成单行短文本（标题/正文都用它，去掉换行与超长）。"""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return f"{flat[: max(0, limit - 1)]}…"


def _bell() -> bool:
    """终端 bell 兜底；写不出去时返回 False（绝不抛异常）。"""
    try:
        sys.stdout.write("\a")
        sys.stdout.flush()
        return True
    except Exception as exc:  # noqa: BLE001 - 终端不可写属于预期场景
        logger.debug("终端 bell 失败：%s", exc)
        return False


def _spawn(
    cmd: list[str],
    *,
    timeout: float = NOTIFY_TIMEOUT_S,
    env: dict[str, str] | None = None,
) -> "subprocess.CompletedProcess[str] | None":
    """运行外部通知程序（Windows 上不弹控制台窗口）；失败返回 ``None``。"""
    try:
        return subprocess.run(  # noqa: S603 - argv 直启，不经 shell 解释
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            ),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("通知程序执行失败（%s）：%s", cmd[0] if cmd else "", exc)
        return None


def _run(cmd: list[str], *, timeout: float = NOTIFY_TIMEOUT_S) -> bool:
    """运行外部通知程序，返回是否成功（退出码 0）。"""
    completed = _spawn(cmd, timeout=timeout)
    return completed is not None and completed.returncode == 0


def windows_toast_script(app_id: str = WINDOWS_TOAST_APP_ID) -> str:
    """返回 Windows Toast 的 PowerShell 脚本（自检/测试用，不执行）。"""
    return _WINDOWS_SCRIPT.replace("__APP_ID__", str(app_id).replace("'", "''"))


def notify_windows(title: str, body: str) -> bool:
    """Windows：PowerShell Toast（WinRT ``Windows.UI.Notifications``）。"""
    script = windows_toast_script()
    env = dict(os.environ)
    env["PA_NOTIFY_TITLE"] = title
    env["PA_NOTIFY_BODY"] = body
    powershell = shutil.which("powershell") or "powershell"
    completed = _spawn(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        env=env,
    )
    if completed is None:
        logger.info("Windows Toast 不可用：PowerShell 启动失败")
        return False
    if completed.returncode != 0:
        detail = _clean(getattr(completed, "stderr", ""), 300)
        logger.info("Windows Toast 返回 %s：%s", completed.returncode, detail)
        return False
    return True


def notify_macos(title: str, body: str) -> bool:
    """macOS：``osascript -e display notification``。"""
    if shutil.which("osascript") is None:
        return False
    script = (
        f'display notification "{_escape_applescript(body)}" '
        f'with title "{_escape_applescript(title)}"'
    )
    return _run(["osascript", "-e", script])


def _escape_applescript(text: str) -> str:
    """转义 AppleScript 字符串里的反斜杠与双引号。"""
    return str(text or "").replace("\\", "\\\\").replace('"', '\\"')


def notify_linux(title: str, body: str) -> bool:
    """Linux：``notify-send``。"""
    if shutil.which("notify-send") is None:
        return False
    return _run(["notify-send", title, body])


def desktop_notifications_enabled() -> bool:
    """读取 ``NOTIFY_DESKTOP``（配置层不可用时按开启处理）。"""
    try:
        from agent import config

        return bool(config.get_notify_desktop())
    except Exception as exc:  # noqa: BLE001 - 配置读取失败按开启处理（通知无害）
        logger.debug("读取 NOTIFY_DESKTOP 失败：%s", exc)
        return True


def notify(title: str, body: str = "", *, force: bool = False) -> bool:
    """弹一条桌面通知；失败回退终端 bell。

    参数：
        title 为标题，body 为正文（都压成单行短文本）。
        force 为 True 时忽略 ``NOTIFY_DESKTOP``（自检用）。
    返回：任一通道成功返回 True；``NOTIFY_DESKTOP`` 关闭时返回 False。
    """
    head = _clean(title, 80) or "私人助理"
    tail = _clean(body, 200)
    # H3：写入通知中心表（并触发外部推送）；失败不影响桌面 toast。
    try:
        from daemon.notifications import add_notification

        add_notification(head, tail, "toast")
    except Exception as exc:  # noqa: BLE001 - 通知中心不可用时降级
        logger.debug("写入通知中心失败：%s", exc)

    if not force and not desktop_notifications_enabled():
        logger.debug("NOTIFY_DESKTOP 已关闭，跳过桌面通知")
        return False

    try:
        if os.name == "nt":
            sent = notify_windows(head, tail)
        elif sys.platform == "darwin":
            sent = notify_macos(head, tail)
        else:
            sent = notify_linux(head, tail)
    except Exception as exc:  # noqa: BLE001 - 任何通知异常都只降级，不影响主流程
        logger.warning("桌面通知失败：%s", exc)
        sent = False
    if sent:
        return True
    return _bell()


__all__ = [
    "NOTIFY_TIMEOUT_S",
    "WINDOWS_TOAST_APP_ID",
    "desktop_notifications_enabled",
    "notify",
    "notify_linux",
    "notify_macos",
    "notify_windows",
    "windows_toast_script",
]
