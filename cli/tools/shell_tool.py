"""受控 shell 工具（阶段 I-B）。

按 ``agent.config`` 的权限模式分级放行：

- ``readonly``：一律拒绝执行任何命令；
- ``ask``（默认）：只放行白名单内的只读命令，其余必须由真实用户/UI 审批后
  执行（模型参数里的 ``confirm`` 不是授权来源）；
- ``auto``：放行任意命令，超时默认 30 秒、输出超限自动截断。

实现要点：命令**不经 shell 解释器**执行，而是解析成 argv 后直接启动进程，
因此重定向、管道、命令串联等元字符不会生效——这是「受控」的含义。
Windows 内建命令（dir/type 等）经 ``cmd.exe /c`` 以 argv 方式转发。

工具永不抛出未捕获异常：超时、进程失败、编码异常都转成可读的返回结构
``{"ok": bool, "data": {...}, "message": str}``。
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from agent import config as _config

from . import fail, ok, validate_params

# ask 模式下允许的只读命令（按首个词匹配，忽略大小写）。
READ_ONLY_COMMANDS: frozenset[str] = frozenset(
    {
        "dir",
        "ls",
        "cat",
        "type",
        "head",
        "tail",
        "where",
        "which",
        "echo",
        "whoami",
    }
)
# ask 模式下允许的只读 git 子命令。
READ_ONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({"status", "log", "diff"})
# ask 模式禁止出现的元字符（重定向、管道、命令串联等），避免任何歧义。
FORBIDDEN_METACHARACTERS: tuple[str, ...] = (
    ">",
    "<",
    "|",
    "&",
    ";",
    "`",
    "$",
    "\n",
    "\r",
)
# Windows 需要经 cmd.exe 转发的内建命令。
WINDOWS_BUILTINS: frozenset[str] = frozenset(
    {"dir", "type", "echo", "ver", "vol", "date", "time", "cls"}
)
# 超时的 exit code 约定（与 GNU timeout 一致）。
TIMEOUT_EXIT_CODE = 124


def _call_approved(action: str) -> bool:
    """判断当前 run_shell 调用是否已获真实用户/UI 批准。

    审批作用域只能由内核在审批回调返回 allow 后建立；模型参数里的
    ``confirm`` 不会被当作授权依据。注册表不可用时保守拒绝。
    """
    try:
        from tools.registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时保守拒绝
        return False
    try:
        return bool(is_tool_call_approved(action))
    except Exception:  # noqa: BLE001 - 判定异常按未批准处理
        return False


def _workspace_root() -> Path:
    """返回 shell 的工作目录：``config.workspace_base()``，不可用时回退 cwd。

    注意不要用 ``workspace_root()``：全盘模式下它会放大到盘符根，只适合做
    containment 检查；shell 的 cwd 必须是真实工作目录。
    """
    try:
        root = _config.workspace_base()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _tokenize(command: str) -> list[str]:
    """把命令串切成 argv（不经过 shell 解释，不展开管道与重定向）。

    参数：command 为原始命令串。
    返回：参数列表；无法解析时返回空列表。
    """
    try:
        if os.name == "nt":
            parts = shlex.split(command, posix=False)
            # posix=False 会保留引号，这里去掉首尾成对的双引号。
            return [
                part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part
                for part in parts
            ]
        return shlex.split(command, posix=True)
    except ValueError:
        return []


def _program_name(token: str) -> str:
    """取程序名（去掉路径与引号），统一小写。"""
    name = token.strip().strip('"').strip("'")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    return name.lower()


def _is_whitelisted(command: str, argv: list[str]) -> bool:
    """判断命令是否落在 ask 模式的只读白名单内。

    参数：command 为原始命令串，argv 为解析出的参数列表。
    返回：白名单内返回 True，否则返回 False。
    """
    for token in FORBIDDEN_METACHARACTERS:
        if token in command:
            return False
    if not argv:
        return False

    program = _program_name(argv[0])
    args = argv[1:]

    if program == "git":
        if not args:
            return False
        return _program_name(args[0]) in READ_ONLY_GIT_SUBCOMMANDS
    if program == "python":
        return [arg.lower() for arg in args] == ["--version"]
    if program in READ_ONLY_COMMANDS:
        return True
    return False


def is_readonly_command(command: str) -> bool:
    """判断命令是否落在 ask 模式的只读白名单内（含元字符检查）。

    给 :func:`tools.registry.check_tool_permission` 复用：注册表需要知道
    「这一次 shell 调用是否等价于只读」才能决定 ask 模式下要不要先问用户。

    参数：command 为原始命令串。
    返回：白名单内返回 True，否则 False（解析失败也算 False）。
    """
    if not isinstance(command, str) or not command.strip():
        return False
    return _is_whitelisted(command, _tokenize(command))


#: 危险命令判定里把可执行文件后缀剥掉（format.com / reg.exe 等）。
_PROGRAM_SUFFIXES: tuple[str, ...] = (".exe", ".com", ".bat", ".cmd")


def _base_program(token: str) -> str:
    """取程序名并去掉常见可执行后缀（统一小写）。"""
    name = _program_name(token)
    for suffix in _PROGRAM_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _unwrap_shell_prefix(argv: list[str]) -> list[str]:
    """展开 ``cmd.exe /c`` / ``powershell -Command`` 前缀，返回真实命令 argv。

    解析不出内部命令时返回空列表，由调用方按「无法判断」处理。
    """
    if not argv:
        return []
    program = _base_program(argv[0])
    args = argv[1:]

    if program == "cmd":
        for index, arg in enumerate(args):
            if arg.lower() == "/c":
                rest = args[index + 1 :]
                if len(rest) == 1 and any(ch.isspace() for ch in rest[0]):
                    return _tokenize(rest[0])
                return rest
        return argv
    if program in {"powershell", "pwsh"}:
        for index, arg in enumerate(args):
            if arg.lower() in {"-command", "-c", "/command", "/c"}:
                rest = args[index + 1 :]
                if len(rest) == 1 and any(ch.isspace() for ch in rest[0]):
                    return _tokenize(rest[0])
                return rest
        return argv
    return argv


def dangerous_command_reason(command: str) -> str | None:
    """返回危险命令的可读原因；不是危险命令或无法解析时返回 ``None``。

    覆盖 Windows/POSIX 常见的破坏性命令，大小写不敏感，并支持
    ``cmd.exe /c`` / ``powershell -Command`` 前缀包裹。解析失败时按
    「无法判断」返回 None，交由原有权限逻辑兜底，避免把 auto 模式整体废掉。
    """
    if not isinstance(command, str) or not command.strip():
        return None
    argv = _tokenize(command.strip())
    if not argv:
        return None
    argv = _unwrap_shell_prefix(argv)
    if not argv:
        return None

    program = _base_program(argv[0])
    args = argv[1:]
    lowered = [arg.lower() for arg in args]
    flags = set(lowered)

    if program in {"rd", "rmdir"} and "/s" in flags:
        return f"{program} /s 会递归删除目录"
    if program == "format":
        return "format 会格式化磁盘"
    if program == "del":
        # cmd 允许 /f/s/q 连写，也允许分开写；三者同时出现才算危险。
        slash_flags: set[str] = set()
        for arg in lowered:
            if arg.startswith("/"):
                slash_flags.update(part for part in arg.split("/") if part)
        if {"f", "s", "q"} <= slash_flags:
            return "del /f /s /q 会强制递归删除文件且不提示"
    if program == "remove-item" and {"-recurse", "-force"} <= flags:
        return "Remove-Item -Recurse -Force 会递归强制删除"
    if program == "shutdown":
        return "shutdown 会关机或重启系统"
    if program == "diskpart":
        return "diskpart 会修改磁盘分区"
    if program == "rm" and (
        "-rf" in flags or "-fr" in flags or {"-r", "-f"} <= flags
    ):
        return "rm -rf 会递归强制删除"
    if program == "reg" and lowered and lowered[0] == "delete":
        return "reg delete 会修改注册表"
    if program == "bcdedit":
        return "bcdedit 会修改启动配置"
    if program == "cipher" and any(
        arg == "/w" or arg.startswith("/w:") for arg in lowered
    ):
        return "cipher /w 会擦除磁盘空闲空间"
    return None


def destructive_command_reason(command: str) -> str | None:
    """返回删除/移动类命令的可读原因；只读命令返回 ``None``。

    供 P2-2 自动快照守卫使用：判定范围比 :func:`dangerous_command_reason`
    更宽（普通 ``del`` / ``move`` 也算破坏性），但**不参与权限拦截**，
    P2-1 的高危命令拦截口径保持不变。大小写不敏感，支持 ``cmd.exe /c`` /
    ``powershell -Command`` 前缀；解析失败按「无法判断」返回 None。
    """
    if not isinstance(command, str) or not command.strip():
        return None
    argv = _tokenize(command.strip())
    if not argv:
        return None
    argv = _unwrap_shell_prefix(argv)
    if not argv:
        return None

    program = _base_program(argv[0])
    args = argv[1:]
    lowered = [arg.lower() for arg in args]
    flags = set(lowered)

    if program in {"del", "erase"}:
        return f"{program} 会删除文件"
    if program in {"rd", "rmdir"}:
        return f"{program} 会删除目录"
    if program == "rm":
        return "rm 会删除文件或目录"
    if program in {"move", "mv"}:
        return f"{program} 会移动或覆盖文件/目录"
    if program in {"ren", "rename"}:
        return f"{program} 会重命名文件/目录"
    if program in {"remove-item", "ri"}:
        return "Remove-Item 会删除文件或目录"
    if program == "robocopy" and "/mir" in flags:
        return "robocopy /MIR 会镜像目录并删除目标端多余文件"
    if program in {"unlink", "shred"}:
        return f"{program} 会删除文件"
    return None


def _build_argv(argv: list[str]) -> list[str]:
    """构造最终 argv：Windows 内建命令经 cmd.exe /c 转发。"""
    if os.name == "nt" and argv and _program_name(argv[0]) in WINDOWS_BUILTINS:
        return ["cmd.exe", "/c", *argv]
    return list(argv)


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    """按字符上限截断文本，截断时在末尾标注。"""
    if limit <= 0 or len(text) <= limit:
        return text, False
    kept = text[:limit]
    return (
        f"{kept}\n[输出已截断：仅保留前 {limit} 个字符，总计 {len(text)} 个字符]",
        True,
    )


def run_shell(params: dict) -> dict:
    """在受控权限模式下执行一条命令。

    参数：params = {"command": str, "timeout": int|float（可选，单位秒）}。
          timeout 省略时用 ``config.get_shell_timeout()``（默认 30 秒）。
          ``confirm`` 仅为内部旧调用方保留，不再参与授权（必须已有审批作用域）。
    返回：执行完成时 ok 为 True，data = {"command", "exit_code", "stdout", "stderr",
          "truncated", "timed_out", "duration_ms", "cwd", "error_code", "retryable",
          "side_effect_state"}；超时与非 0 退出返回 ok: false，但同样保留
          上述结构化证据（error_code 分别为 "timeout" / "nonzero_exit"）；
          权限拒绝、命令为空等情形返回 ok: false 且 data 为空。
    """
    try:
        return _run_shell_impl(params)
    except Exception as exc:  # 兜底：任何意外都不应让主循环崩溃
        return fail(f"命令执行异常（已兜底）：{exc}")


def _run_shell_impl(params: dict) -> dict:
    """run_shell 的实际实现（异常兜底在 :func:`run_shell`）。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    command = checked.get("command")
    if not isinstance(command, str) or not command.strip():
        return fail("command 必须是非空字符串")
    command = command.strip()

    mode = _config.get_permission_mode()
    if mode == _config.PERMISSION_MODE_READONLY:
        return fail(
            "当前为只读模式（PERMISSION_MODE=readonly），拒绝执行任何命令；"
            "如需执行请把权限模式切换为 ask 或 auto"
        )

    argv = _tokenize(command)
    if not argv:
        return fail(f"命令无法解析为可执行参数：{command!r}")

    # ask 模式：只读白名单内的命令直接放行；其余必须已获真实用户审批
    # （内核在审批回调返回 allow 后建立作用域）。模型自带的 confirm 不授权。
    if (
        mode == _config.PERMISSION_MODE_ASK
        and not _is_whitelisted(command, argv)
        and not _call_approved("run_shell")
    ):
        return fail(
            f"命令不在只读白名单内，已拒绝：{command!r}；"
            "当前权限模式为 ask，只允许 dir/ls/cat/type/head/tail/git status/git log/"
            "git diff/python --version/where/which/echo/whoami；"
            "其他命令需要用户在终端/界面审批，或把权限模式切换为 auto"
        )

    # auto 模式兜底：注册表闸门之外，直接调用 run_shell 时也不能静默执行危险命令。
    if mode == _config.PERMISSION_MODE_AUTO:
        dangerous_reason = dangerous_command_reason(command)
        if dangerous_reason and not _call_approved("run_shell"):
            return fail(
                f"危险命令需要用户确认后才能执行（auto 模式）：{dangerous_reason}；"
                f"命令：{command!r}。请让用户在终端/界面确认后再执行，不要自行补 confirm。",
                {
                    "needs_confirmation": True,
                    "permission_blocked": "dangerous_command",
                    "permission_mode": "auto",
                    "tool": "run_shell",
                    "command": command,
                    "dangerous_reason": dangerous_reason,
                    "side_effect_state": "none",
                },
            )

    timeout = checked.get("timeout")
    if timeout is None:
        timeout = _config.get_shell_timeout()
    else:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            return fail("timeout 必须是数字（单位秒）")
        timeout = max(
            _config.MIN_SHELL_TIMEOUT, min(float(timeout), _config.MAX_SHELL_TIMEOUT)
        )

    max_chars = _config.get_shell_max_output_chars()
    root = _workspace_root()
    # 在当前线程持 GIL 时取一致的环境快照并显式传给子进程。若传 env=None，
    # POSIX 上 vfork 子进程会在 execv 时读与其它线程共享的 environ 数组；
    # 另一线程同时修改 os.environ（如测试 patch.dict 退出、daemon 并发改
    # 环境）会让子进程拿到损坏的环境或 exec 失败，最终表现为后台任务 error。
    run_env = dict(os.environ)
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - argv 直启，不经 shell 解释
            _build_argv(argv),
            shell=False,
            cwd=str(root),
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        duration = int((time.monotonic() - started) * 1000)
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        stdout, out_truncated = _truncate(stdout, max_chars)
        stderr, err_truncated = _truncate(stderr, max_chars)
        data = {
            "command": command,
            "exit_code": TIMEOUT_EXIT_CODE,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": out_truncated or err_truncated,
            "timed_out": True,
            "duration_ms": duration,
            "cwd": str(root),
            "error_code": "timeout",
            "retryable": True,
            "side_effect_state": "unknown",
        }
        return fail(f"命令超时（>{timeout:.0f} 秒）已终止", data)
    except FileNotFoundError:
        return fail(f"未找到命令：{argv[0]!r}")
    except (OSError, ValueError) as exc:
        return fail(f"命令执行失败：{exc}")

    duration = int((time.monotonic() - started) * 1000)
    stdout, out_truncated = _truncate(completed.stdout or "", max_chars)
    stderr, err_truncated = _truncate(completed.stderr or "", max_chars)
    truncated = out_truncated or err_truncated

    data = {
        "command": command,
        "exit_code": completed.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated,
        "timed_out": False,
        "duration_ms": duration,
        "cwd": str(root),
        "error_code": "",
        "retryable": False,
        "side_effect_state": "none",
    }
    message = f"命令执行完成，退出码 {completed.returncode}"
    if truncated:
        message += f"（输出超过 {max_chars} 字符，已截断）"
    if completed.returncode != 0:
        data["error_code"] = "nonzero_exit"
        data["side_effect_state"] = "unknown"
        return fail(f"{message}；stderr: {stderr.strip()[:500]}", data)
    return ok(data, message)


def shell_available() -> bool:
    """返回当前环境是否具备执行命令的能力（仅用于自检与展示）。"""
    return shutil.which("cmd") is not None or shutil.which("sh") is not None


__all__ = ["run_shell", "dangerous_command_reason", "destructive_command_reason"]
