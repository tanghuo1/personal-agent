"""本机排障工具（技能包 2/3）：只读诊断黑框闪烁、端口占用、进程僵死、
代理不通与磁盘占满。

所有入口都是 ``mutating=False`` / ``confirm_required=False``：本模块只调用
查询命令（``wmic`` / ``netstat`` / ``tasklist``）和只读系统接口，不杀进程、
不关窗口、不改注册表、不删文件。

约定：

- 任何命令失败都转换成 ``fail(...)`` 或可读的 ``error`` 字段，绝不向内核
  抛异常；
- 不编造结果：拿不到的数据填 ``None`` / 空列表，并在 ``message`` 里说明；
- 每个工具只覆盖一类症状，由技能 ``local-triage`` 按用户描述挑选调用，
  避免一次性全量诊断。
"""
from __future__ import annotations

import csv
import os
import shutil
import socket
import string
import subprocess
from pathlib import Path
from typing import Any

from . import fail, ok, validate_params

# 控制台类进程：黑框闪烁最常见的宿主。
CONSOLE_PROCESS_NAMES: tuple[str, ...] = (
    "conhost.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "WindowsTerminal.exe",
    "wt.exe",
)
_CONSOLE_NAME_SET = {name.casefold() for name in CONSOLE_PROCESS_NAMES}

# wmic 取进程字段（``/format:list`` 输出 key=value，字段顺序不影响解析）。
_WMIC_FIELDS = (
    "Name,ProcessId,CreationDate,WorkingSetSize,KernelModeTime,UserModeTime"
)
_WMIC_HINT = (
    "Windows 11 新版本可能已移除 wmic；可在 PowerShell 里运行："
    "Get-CimInstance Win32_Process | Select-Object Name,ProcessId,CreationDate"
)

# 代理探测：本机常见客户端端口 + 直连对照组。
PROXY_HOST = "127.0.0.1"
PROXY_PORTS: tuple[int, ...] = (7890, 7892, 7897)
DIRECT_HOST = "www.baidu.com"
DIRECT_PORT = 443
PROBE_TIMEOUT = 1.0
DIRECT_TIMEOUT = 3.0

# 磁盘扫描上限：避免在超大目录里卡住（只做诊断，不求完整）。
MAX_SCAN_FILES = 50000
LARGE_FILE_LIMIT = 5
LOW_SPACE_PERCENT = 10.0

_BYTES_PER_MB = 1024 * 1024
_BYTES_PER_GB = 1024 * 1024 * 1024


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _to_int(value: Any) -> int | None:
    """尽力把值转成 int；失败返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    """尽力把值转成 float；空值和非法值返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _coerce_limit(raw: Any, default: int, maximum: int = 100) -> int | None:
    """把可选的条数参数转成 1..maximum 的整数；非法返回 None。"""
    if raw is None:
        return default
    value = _to_int(raw)
    if value is None or value < 1:
        return None
    return min(value, maximum)


def _run(args: list[str], timeout: float = 15.0) -> tuple[str, str | None]:
    """执行只读命令，返回 ``(stdout, error)``，永不抛异常。

    参数：args 为命令与参数列表；timeout 为超时秒数。
    返回：成功时为 (stdout, None)；失败时为 ("", 可读错误)。
    说明：Windows 下加 ``CREATE_NO_WINDOW``，避免诊断本身又弹黑框。
    """
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
    }
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt" and flags:
        kwargs["creationflags"] = flags
    try:
        completed = subprocess.run(args, **kwargs)
    except FileNotFoundError:
        return "", f"找不到命令 {args[0]}（系统可能未安装或已被移除）"
    except subprocess.TimeoutExpired:
        return "", f"命令超时（{args[0]}，超过 {timeout:g} 秒）"
    except OSError as exc:
        return "", f"无法执行 {args[0]}：{exc}"
    stdout = completed.stdout or ""
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip() or (
            f"退出码 {completed.returncode}"
        )
        return stdout, f"{args[0]} 执行失败：{detail}"
    return stdout, None


def _format_created(raw: Any) -> str:
    """把 wmic 的 CreationDate 或 ISO 时间整理成 ``YYYY-MM-DD HH:MM:SS``。

    wmic 格式示例：``20261214083015.123456+480``（前 14 位是本地时间）。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) >= 14 and text[:14].isdigit():
        stamp = text[:14]
        return (
            f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} "
            f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}"
        )
    return text.replace("T", " ")[:19]


# ---------------------------------------------------------------------------
# wmic 进程解析
# ---------------------------------------------------------------------------
def _parse_wmic_list(output: str) -> list[dict[str, str]]:
    """解析 ``wmic ... /format:list`` 输出：空行分隔的记录，每条 key=value。"""
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key.strip()] = value.strip()
    if current:
        records.append(current)
    return records


def _process_row(record: dict[str, str]) -> dict[str, Any] | None:
    """把一条 wmic 记录整理成 ``{pid, name, cpu, memory, created}``。

    cpu 为内核态 + 用户态累计秒数，memory 为工作集 MB；字段缺失时为 None。
    """
    pid = _to_int(record.get("ProcessId"))
    if pid is None:
        return None
    kernel = _to_float(record.get("KernelModeTime"))
    user = _to_float(record.get("UserModeTime"))
    cpu = None
    if kernel is not None or user is not None:
        cpu = round(((kernel or 0.0) + (user or 0.0)) / 10_000_000, 1)
    working_set = _to_float(record.get("WorkingSetSize"))
    memory = (
        round(working_set / _BYTES_PER_MB, 1)
        if working_set is not None
        else None
    )
    return {
        "pid": pid,
        "name": str(record.get("Name") or "").strip(),
        "cpu": cpu,
        "memory": memory,
        "created": _format_created(record.get("CreationDate")),
    }


def _wmic_processes(where: str | None = None) -> tuple[list[dict], str | None]:
    """查询进程列表。

    参数：where 为可选的 wmic where 子句（如 ``name='cmd.exe'``）。
    返回：(进程记录列表, None) 或 ([], 可读错误)。
    """
    args = ["wmic", "process"]
    if where:
        args += ["where", where]
    args += ["get", _WMIC_FIELDS, "/format:list"]
    output, error = _run(args)
    if error:
        return [], error
    rows = [
        row
        for row in (_process_row(record) for record in _parse_wmic_list(output))
        if row is not None
    ]
    return rows, None


# ---------------------------------------------------------------------------
# triage_windows：最近创建的控制台进程
# ---------------------------------------------------------------------------
def triage_windows(params: dict) -> dict:
    """列出最近创建的控制台进程，用于定位「黑框一直弹」。

    参数：params 支持 ``limit``（默认 10，最大 100）。
    返回：``data = {"processes": [{pid, name, created}], "count", "hint"}``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)
    limit = _coerce_limit(params.get("limit"), default=10)
    if limit is None:
        return fail("limit 必须是 1-100 的整数")

    where = " or ".join(
        f"name='{name}'" for name in CONSOLE_PROCESS_NAMES
    )
    rows, query_error = _wmic_processes(where)
    if query_error:
        return fail(f"查询控制台进程失败：{query_error}", {"hint": _WMIC_HINT})

    filtered = [
        {
            "pid": row["pid"],
            "name": row["name"],
            "created": row["created"],
        }
        for row in rows
        if row["name"].casefold() in _CONSOLE_NAME_SET
    ]
    # 按创建时间倒序；wmic 已统一成 ISO 文本，可直接字符串比较。
    filtered.sort(key=lambda item: item["created"] or "", reverse=True)
    filtered = filtered[:limit]

    hint = (
        "确认 PID 后如需关闭，可在终端执行 taskkill /PID <pid> /T /F；"
        "本工具只诊断，不会替你结束进程。"
    )
    if filtered:
        message = (
            f"发现 {len(filtered)} 个最近创建的控制台进程，"
            f"最新的是 {filtered[0]['name']}（PID {filtered[0]['pid']}）"
        )
    else:
        message = (
            "最近没有新创建的控制台进程（cmd / powershell / conhost），"
            "黑框也可能来自计划任务或其它宿主程序"
        )
    return ok(
        {"processes": filtered, "count": len(filtered), "hint": hint},
        message,
    )


# ---------------------------------------------------------------------------
# triage_port：端口占用
# ---------------------------------------------------------------------------
def _address_matches_port(address: str, port: int) -> bool:
    """判断 netstat 的本地地址字段是否使用了指定端口。"""
    return address.rsplit(":", 1)[-1] == str(port)


def _parse_netstat(output: str, port: int) -> list[dict[str, Any]]:
    """从 ``netstat -ano`` 输出里解析监听指定端口的条目。"""
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() not in ("TCP", "TCPV6"):
            continue
        local = parts[1]
        state = parts[-2].upper()
        if state != "LISTENING" or not _address_matches_port(local, port):
            continue
        pid = _to_int(parts[-1])
        if pid is None or (local, pid) in seen:
            continue
        seen.add((local, pid))
        entries.append({"address": local, "pid": pid})
    entries.sort(key=lambda item: item["address"])
    return entries


def _lookup_process_name(pid: int) -> tuple[str | None, str | None]:
    """用 tasklist 查 PID 对应的进程名，返回 (name, error)。"""
    output, error = _run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        timeout=10.0,
    )
    if error:
        return None, error
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.upper().startswith("INFO:"):
            continue
        try:
            row = next(csv.reader([stripped]))
        except (csv.Error, StopIteration):
            continue
        if len(row) >= 2 and _to_int(row[1]) == pid:
            return row[0], None
    return None, "tasklist 未返回该 PID 的进程名"


def triage_port(params: dict) -> dict:
    """查谁在监听指定端口：本地地址、PID 与进程名。

    参数：params 必须包含 ``port``（1-65535）。
    返回：``data = {"port", "listening", "entries": [{address, pid, name}]}``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)
    port = _to_int(params.get("port"))
    if port is None or not 1 <= port <= 65535:
        return fail("port 必须是 1-65535 的整数")

    output, netstat_error = _run(["netstat", "-ano", "-p", "tcp"])
    if netstat_error:
        return fail(f"查询端口 {port} 失败：{netstat_error}")

    entries = _parse_netstat(output, port)
    name_errors: list[str] = []
    for entry in entries:
        name, name_error = _lookup_process_name(entry["pid"])
        entry["name"] = name
        if name_error:
            name_errors.append(f"PID {entry['pid']}：{name_error}")

    if not entries:
        return ok(
            {"port": port, "listening": False, "entries": []},
            f"端口 {port} 当前没有进程监听",
        )

    labels = [
        f"{entry.get('name') or '未知进程'}（PID {entry['pid']}）"
        for entry in entries
    ]
    data: dict[str, Any] = {
        "port": port,
        "listening": True,
        "entries": entries,
    }
    if name_errors:
        data["name_errors"] = name_errors
    return ok(data, f"端口 {port} 被 {'、'.join(labels)} 监听")


# ---------------------------------------------------------------------------
# triage_process：进程状态
# ---------------------------------------------------------------------------
def triage_process(params: dict) -> dict:
    """列出进程及 CPU / 内存 / 创建时间，用于判断进程是否僵死。

    参数：params 支持 ``name``（可选，子串匹配、不区分大小写）
          与 ``limit``（默认 20，最大 100）。
    返回：``data = {"processes": [{pid, name, cpu, memory, created}], "count"}``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)

    name = params.get("name")
    if name is not None and not isinstance(name, str):
        return fail("name 必须是字符串")
    needle = (name or "").strip().casefold()

    limit = _coerce_limit(params.get("limit"), default=20)
    if limit is None:
        return fail("limit 必须是 1-100 的整数")

    rows, query_error = _wmic_processes()
    if query_error:
        return fail(f"查询进程失败：{query_error}", {"hint": _WMIC_HINT})

    if needle:
        rows = [row for row in rows if needle in row["name"].casefold()]
    # 未指定名字时按内存倒序，优先看到占资源最多的进程。
    rows.sort(key=lambda row: row["memory"] or 0.0, reverse=True)
    rows = rows[:limit]

    if needle and not rows:
        message = f"没有找到名称包含「{name.strip()}」的进程"
    elif needle:
        message = f"找到 {len(rows)} 个名称包含「{name.strip()}」的进程（按内存倒序）"
    elif rows:
        message = f"当前共有进程记录，以下 {len(rows)} 个占用内存最多"
    else:
        message = "没有查询到任何进程记录"

    return ok({"processes": rows, "count": len(rows)}, message)


# ---------------------------------------------------------------------------
# triage_proxy：本机代理
# ---------------------------------------------------------------------------
def _probe_tcp(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """尝试建立一次 TCP 连接，成功返回 True。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:  # noqa: BLE001 - 探测失败一律视为不通
        return False


def _read_system_proxy() -> dict[str, Any]:
    """读取当前用户注册表里的系统代理设置（只读）。"""
    result: dict[str, Any] = {
        "enabled": None,
        "server": "",
        "bypass": "",
        "error": None,
    }
    if os.name != "nt":
        result["error"] = "仅 Windows 支持读取系统代理"
        return result
    try:
        import winreg  # noqa: PLC0415 - 仅 Windows 需要

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            for value_name, field, cast in (
                ("ProxyEnable", "enabled", bool),
                ("ProxyServer", "server", str),
                ("ProxyOverride", "bypass", str),
            ):
                try:
                    raw, _type = winreg.QueryValueEx(key, value_name)
                except FileNotFoundError:
                    continue
                result[field] = cast(raw)
    except OSError as exc:
        result["error"] = f"读取系统代理注册表失败：{exc}"
    return result


def triage_proxy(params: dict) -> dict:
    """探测本机常见代理端口、读取系统代理并测试直连。

    参数：params 无。
    返回：``data = {"ports": [{port, open}], "system_proxy": {...},
          "direct": {host, port, open}, "advice"}``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)

    ports = [
        {"port": port, "open": _probe_tcp(PROXY_HOST, port)}
        for port in PROXY_PORTS
    ]
    system_proxy = _read_system_proxy()
    direct_open = _probe_tcp(DIRECT_HOST, DIRECT_PORT, timeout=DIRECT_TIMEOUT)
    open_ports = [item["port"] for item in ports if item["open"]]

    if not direct_open:
        advice = (
            "直连也不通，问题更可能在整体网络或 DNS，而不只是代理；"
            "先确认网线 / Wi-Fi 与 DNS 是否正常"
        )
    elif not open_ports:
        advice = (
            "常见代理端口 7890/7892/7897 都不通，但直连可用："
            "代理客户端可能没启动，或监听了别的端口"
        )
    elif system_proxy.get("enabled") and not system_proxy.get("server"):
        advice = (
            f"代理端口 {open_ports[0]} 在监听，但系统代理没有配置服务器；"
            "浏览器可能仍走直连"
        )
    elif system_proxy.get("enabled"):
        advice = (
            f"代理端口 {open_ports[0]} 在监听，系统代理已开启；"
            "若应用仍不走代理，检查它自己的代理设置"
        )
    else:
        advice = (
            f"代理端口 {open_ports[0]} 在监听，但系统代理未开启；"
            "需要代理的应用要单独配置，或打开系统代理"
        )

    summary = (
        f"代理端口 {', '.join(str(p) for p in open_ports)} 可用；"
        if open_ports
        else "代理端口 7890/7892/7897 均不可用；"
    )
    summary += "直连正常" if direct_open else "直连也不通"
    return ok(
        {
            "ports": ports,
            "system_proxy": system_proxy,
            "direct": {
                "host": DIRECT_HOST,
                "port": DIRECT_PORT,
                "open": direct_open,
            },
            "advice": advice,
        },
        summary,
    )


# ---------------------------------------------------------------------------
# triage_disk：磁盘与数据目录大文件
# ---------------------------------------------------------------------------
def _drive_roots() -> list[str]:
    """列出本机盘符根路径（Windows）或 ``/``（其它系统）。"""
    if os.name != "nt":
        return ["/"]
    roots: list[str] = []
    listdrives = getattr(os, "listdrives", None)
    if callable(listdrives):
        try:
            roots = [str(drive).rstrip("\\") + "\\" for drive in listdrives()]
        except OSError:
            roots = []
    if not roots:
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                roots.append(root)
    return roots


def _default_data_dir() -> Path:
    """取当前 DATA_DIR；配置读取失败时回退到 ``agent.config`` 默认值。"""
    try:
        from agent import config as agent_config

        return Path(agent_config.get_settings().data_dir)
    except Exception:  # noqa: BLE001 - 诊断工具不能因此失败
        return Path.cwd()


def _largest_files(root: Path, limit: int = LARGE_FILE_LIMIT) -> list[dict]:
    """列出目录树中最大的若干文件（最多扫描 ``MAX_SCAN_FILES`` 个）。"""
    if not root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    scanned = 0
    for dirpath, _dirnames, filenames in os.walk(root, onerror=lambda _exc: None):
        for filename in filenames:
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                break
            path = Path(dirpath) / filename
            try:
                size = path.stat().st_size
            except OSError:
                continue
            found.append(
                {"path": str(path), "size_mb": round(size / _BYTES_PER_MB, 1)}
            )
        if scanned > MAX_SCAN_FILES:
            break
    found.sort(key=lambda item: item["size_mb"], reverse=True)
    return found[:limit]


def triage_disk(params: dict) -> dict:
    """检查各盘剩余空间，并列出 DATA_DIR 下最大的 5 个文件。

    参数：params 无。
    返回：``data = {"drives": [{drive, total_gb, free_gb, free_percent,
          low_space}], "large_files": [{path, size_mb}], "data_dir"}``；
          剩余空间低于 10% 的盘 ``low_space=True``。
    """
    params, error = validate_params(params)
    if error:
        return fail(error)

    drives: list[dict[str, Any]] = []
    for root in _drive_roots():
        try:
            usage = shutil.disk_usage(root)
        except OSError as exc:
            drives.append({"drive": root, "error": f"无法读取：{exc}"})
            continue
        total = float(usage.total or 0)
        free = float(usage.free or 0)
        free_percent = round(free / total * 100, 1) if total else 0.0
        drives.append(
            {
                "drive": root.rstrip("\\") or root,
                "total_gb": round(total / _BYTES_PER_GB, 1),
                "free_gb": round(free / _BYTES_PER_GB, 1),
                "free_percent": free_percent,
                "low_space": free_percent < LOW_SPACE_PERCENT,
            }
        )

    data_dir = _default_data_dir()
    large_files = _largest_files(data_dir)

    low_drives = [
        item["drive"] for item in drives if item.get("low_space")
    ]
    if low_drives:
        message = (
            f"磁盘剩余不足 {LOW_SPACE_PERCENT:g}%：{'、'.join(low_drives)}；"
            f"DATA_DIR 下最大的文件是 "
            f"{large_files[0]['path'] if large_files else '（无）'}"
        )
    else:
        message = "各盘剩余空间正常"
        if large_files:
            message += f"；DATA_DIR 下最大的文件是 {large_files[0]['path']}"

    return ok(
        {
            "drives": drives,
            "large_files": large_files,
            "data_dir": str(data_dir),
        },
        message,
    )
