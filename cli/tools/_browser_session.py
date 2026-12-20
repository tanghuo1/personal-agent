"""浏览器会话生命周期、持久 profile 与单例管理（browser_tool 拆分）。"""
from __future__ import annotations

from . import _browser_state
from ._browser_policy import (
    CHROME_START_MAX_TIMEOUT,
    CHROME_START_TIMEOUT,
    PERSISTENT_PROFILE_ENV,
    Path,
    _BrowserError,
    _CDP_STARTUP_PROBE_INTERVAL,
    _CDP_STARTUP_TICK_INTERVAL,
    _chrome_missing_message,
    _find_chrome,
    _host_resolver_rules,
    atexit,
    fail,
    json,
    ok,
    os,
    shutil,
    sys,
    tempfile,
    time,
)
from ._browser_cdp import (
    _CDP,
    _CDPTransport,
    _harden_profile_acl,
    _kill_process_tree,
)


_CHROME_FATAL_STARTUP_MARKERS = (
    "DevTools remote debugging requires a non-default data directory",
    "DevTools remote debugging is disallowed by the system admin",
    "Remote debugging pipe file descriptors are not open",
)


def _process_activity(pid: Any) -> tuple[bool, int, int, int, int] | None:
    """尽力采样进程存活与 CPU/IO 计数；无法查询时返回 None（不误判）。

    返回 ``(alive, cpu_ticks, read_bytes, write_bytes, other_bytes)``。
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        if sys.platform.startswith("win"):
            import ctypes
            from ctypes import wintypes

            class _FILETIME(ctypes.Structure):
                _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("read_ops", ctypes.c_ulonglong),
                    ("write_ops", ctypes.c_ulonglong),
                    ("other_ops", ctypes.c_ulonglong),
                    ("read_bytes", ctypes.c_ulonglong),
                    ("write_bytes", ctypes.c_ulonglong),
                    ("other_bytes", ctypes.c_ulonglong),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
                ctypes.POINTER(_FILETIME)
            ] * 4
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.GetProcessIoCounters.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_IO_COUNTERS),
            ]
            kernel32.GetProcessIoCounters.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)
            if not handle:
                if getattr(ctypes, "get_last_error", lambda: 0)() == 87:
                    return (False, 0, 0, 0, 0)
                return None
            try:
                if kernel32.WaitForSingleObject(handle, 0) == 0:
                    return (False, 0, 0, 0, 0)
                created, exited, kernel_t, user_t = (
                    _FILETIME(),
                    _FILETIME(),
                    _FILETIME(),
                    _FILETIME(),
                )
                cpu = 0
                if kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                ):
                    cpu = ((kernel_t.high << 32) | kernel_t.low) + (
                        (user_t.high << 32) | user_t.low
                    )
                io = _IO_COUNTERS()
                read_bytes = write_bytes = other_bytes = 0
                if kernel32.GetProcessIoCounters(handle, ctypes.byref(io)):
                    read_bytes = int(io.read_bytes)
                    write_bytes = int(io.write_bytes)
                    other_bytes = int(io.other_bytes)
                return (True, cpu, read_bytes, write_bytes, other_bytes)
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return (False, 0, 0, 0, 0)
        except OSError:
            return None
        cpu = 0
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(
                encoding="utf-8", errors="replace"
            )
            rest = stat.rsplit(")", 1)[1].split()
            cpu = int(rest[11]) + int(rest[12])
        except (OSError, ValueError, IndexError):
            pass
        read_bytes = write_bytes = 0
        try:
            io_text = Path(f"/proc/{pid}/io").read_text(
                encoding="utf-8", errors="replace"
            )
            for line in io_text.splitlines():
                if line.startswith("rchar:"):
                    read_bytes = int(line.split()[1])
                elif line.startswith("wchar:"):
                    write_bytes = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return (True, cpu, read_bytes, write_bytes, 0)
    except Exception:  # noqa: BLE001 - 进展采样尽力而为
        return None


class _BrowserSession:
    """一个惰性启动、独占临时 profile 的无头 Chrome 会话。"""

    def __init__(self) -> None:
        self.profile_dir: str | None = None
        self.persistent = False
        self.process: subprocess.Popen[bytes] | None = None
        self.transport: _CDPTransport | None = None
        self.cdp: _CDP | None = None
        self.session_id: str | None = None
        self.last_url: str | None = None
        self._log_handle: Any = None
        self._log_path: str | None = None
        self._helper_diag_offset = 0
        self._helper_diag_partial = ""
        self._helper_state: dict[str, Any] = {}
        self._helper_fatal_error = ""

    # -- 生命周期 ---------------------------------------------------------
    def start(self) -> None:
        chrome = _find_chrome()
        if chrome is None:
            raise _BrowserError(_chrome_missing_message(), "chrome_unavailable")
        if persistent_profile_enabled():
            profile_path = persistent_profile_path()
            try:
                profile_path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise _BrowserError(
                    f"无法创建浏览器持久 profile 目录：{exc}", "profile_unavailable"
                ) from None
            self.profile_dir = str(profile_path)
            self.persistent = True
        else:
            self.profile_dir = tempfile.mkdtemp(prefix="b11-chrome-")
            self.persistent = False
        _harden_profile_acl(self.profile_dir)
        self._log_path = os.path.join(self.profile_dir, "chrome-stderr.log")
        try:
            self._log_handle = open(self._log_path, "wb")
        except OSError as exc:
            self._remove_profile()
            raise _BrowserError(
                f"无法创建 Chrome 日志文件：{exc}", "chrome_unavailable"
            ) from None

        environment = os.environ.copy()
        for key in (
            "http_proxy",
            "https_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "all_proxy",
            "ALL_PROXY",
        ):
            environment.pop(key, None)

        # 只通过私有管道暴露 CDP：绝不传任何调试端口/监听地址参数，
        # 也绝不提供初始 URL（headless 管道模式只允许一个浏览器级 target）。
        arguments = [
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-breakpad",
            "--disable-client-side-phishing-detection",
            "--disable-component-extensions-with-background-pages",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider",
            "--disable-hang-monitor",
            "--disable-ipc-flooding-protection",
            "--block-new-web-contents",
            "--deny-permission-prompts",
            "--disable-prompt-on-repost",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--force-color-profile=srgb",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--metrics-recording-only",
            "--no-proxy-server",
            "--proxy-bypass-list=*",
            "--remote-debugging-pipe",
            "--safebrowsing-disable-auto-update",
            # 非授权 DNS 一律失败；IP 字面量由 Fetch 拦截兜底。
            f"--host-resolver-rules={_host_resolver_rules()}",
            f"--user-data-dir={self.profile_dir}",
            "--window-size=1280,720",
        ]
        self._write_launch_log(chrome, arguments)
        self._helper_diag_offset = 0
        self._helper_diag_partial = ""
        self._helper_state = {}
        self._helper_fatal_error = ""

        try:
            transport = _CDPTransport.start(
                chrome,
                arguments,
                environment,
                self._log_handle,
            )
            self.transport = transport
            self.process = transport.process
            self.cdp = _CDP(transport)
            self._wait_for_cdp()
            target = self.cdp.call(
                "Target.createTarget", {"url": "about:blank"}
            )
            target_id = str(target.get("targetId") or "")
            if not target_id:
                raise _BrowserError(
                    "Chrome 未返回 page target id", "browser_transport_unavailable"
                )
            attached = self.cdp.call(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
            )
            session_id = str(attached.get("sessionId") or "")
            if not session_id:
                raise _BrowserError(
                    "Chrome 未返回 flat session id", "browser_transport_unavailable"
                )
            self.session_id = session_id
            self.cdp.default_session_id = session_id
            self.cdp.call("Page.enable")
            self.cdp.call("Runtime.enable")
            self.cdp.call(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
            )
            # 纵深防御：页面脚本不该用 WebSocket/file 通道绕过 Fetch。
            try:
                self.cdp.call("Network.enable")
                self.cdp.call(
                    "Network.setBlockedURLs",
                    {"urls": ["ws://*", "wss://*", "file://*"]},
                )
            except _BrowserError:
                # 老版本 Chrome 可能不支持；Fetch + DNS 规则仍然生效。
                pass
        except Exception:
            self.stop()
            raise

    def _wait_for_cdp(self) -> None:
        """等待管道上的 Chrome 响应（Browser.getVersion）。

        启动探测只用一个 request id：无响应时定期重发同一帧（只读幂等），
        迟到响应仍按原 id 命中，绝不换新 id 丢弃迟到响应（A0 不变量）。
        同时周期性采样可观察到的启动进展（helper/Chrome 存活、helper 中继
        计数、profile 目录变化、Chrome 进程 CPU/IO 变化）：
        - 持续有进展（冷启动慢，Windows 首次启动/杀软扫描等）时安静超时
          按 CHROME_START_TIMEOUT 续期，直到 CHROME_START_MAX_TIMEOUT；
        - 无进展达到安静预算、helper/Chrome 退出或管道断开时尽早失败，
          并把 helper/Chrome/stdout/中继/日志诊断写进错误信息。
        """
        assert self.cdp is not None
        transport = self.transport
        started = time.monotonic()
        probe_stats: dict[str, Any] = {}
        progress: dict[str, Any] = {
            "baseline_ready": False,
            "fingerprint": None,
            "last_progress": started,
            "activity": None,
        }

        def _transport_stats() -> dict[str, Any]:
            getter = getattr(transport, "stats", None)
            if callable(getter):
                try:
                    data = getter()
                except Exception:  # noqa: BLE001 - 诊断不能掩盖原始错误
                    data = {}
                if isinstance(data, dict):
                    return data
            return {}

        def _helper_exit_code() -> int | None:
            process = getattr(transport, "process", None) if transport is not None else None
            if process is None:
                return None
            try:
                return process.poll()
            except Exception:  # noqa: BLE001
                return None

        def _diagnostics() -> str:
            state = self._poll_helper_state()
            process = getattr(transport, "process", None) if transport is not None else None
            helper_pid = state.get("helperPid") or getattr(process, "pid", None)
            helper_exit = _helper_exit_code()
            chrome_pid = state.get("chromePid")
            activity = _process_activity(chrome_pid) if transport is not None else None
            chrome_alive = None if activity is None else activity[0]
            chrome_exit = state.get("chromeExitCode")
            chrome_signal = state.get("chromeExitSignal")
            parts: list[str] = []
            if transport is not None or helper_pid is not None:
                parts.append(
                    f"helper pid={helper_pid} alive={helper_exit is None} "
                    f"exit={helper_exit}"
                )
            if chrome_pid is not None:
                exit_desc = f"exit={chrome_exit}"
                if chrome_signal:
                    exit_desc += f" signal={chrome_signal}"
                parts.append(
                    f"Chrome pid={chrome_pid} alive={chrome_alive} {exit_desc}"
                )
            if state:
                parts.append(
                    "代理中继: "
                    f"parent_in={state.get('parentFramesIn', 0)} "
                    f"chrome_in={state.get('chromeFramesIn', 0)} "
                    f"flush={state.get('chromeFlushConfirmed', False)} "
                    f"chrome_out={state.get('chromeFramesOut', 0)}"
                )
            if transport is not None:
                stats = _transport_stats()
                parts.append(
                    "Python 已读 helper stdout="
                    f"{stats.get('stdout_bytes_read', 0)} 字节/"
                    f"{stats.get('stdout_frames_read', 0)} 帧"
                )
                parts.append(
                    f"探针已发送 {probe_stats.get('sends', 0)} 次"
                    f"(id={probe_stats.get('request_id')})"
                )
                elapsed = time.monotonic() - started
                quiet_age = time.monotonic() - progress["last_progress"]
                parts.append(
                    f"已等待 {elapsed:.1f} 秒；距最近启动进展 {quiet_age:.1f} 秒"
                )
            detail = ("；" + "；".join(parts)) if parts else ""
            if transport is not None:
                tail = self._read_log_tail()
                if tail:
                    detail += f"；stderr 尾部：{tail}"
            return detail

        def _abort(message: str, code: str) -> None:
            raise _BrowserError(
                message + _diagnostics(), code, startup_diagnosed=True
            )

        def _on_tick() -> bool:
            state = self._poll_helper_state()
            if self._helper_fatal_error:
                _abort(
                    f"Chrome 启动失败：{self._helper_fatal_error}",
                    "browser_transport_unavailable",
                )
            if transport is not None:
                helper_exit = _helper_exit_code()
                if helper_exit is not None:
                    if (
                        state.get("chromePid") is not None
                        or state.get("chromeExitCode") is not None
                        or state.get("chromeExitSignal")
                    ):
                        _abort(
                            f"Chrome 启动后立即退出（helper exit={helper_exit}）",
                            "chrome_unavailable",
                        )
                    _abort(
                        f"CDP 管道不可用（helper exit={helper_exit}）",
                        "browser_transport_unavailable",
                    )
            chrome_pid = state.get("chromePid")
            chrome_exit = state.get("chromeExitCode")
            chrome_signal = state.get("chromeExitSignal")
            activity = None
            if transport is not None and isinstance(chrome_pid, int):
                activity = _process_activity(chrome_pid)
            chrome_gone = (
                chrome_exit is not None
                or bool(chrome_signal)
                or (activity is not None and activity[0] is False)
            )
            if chrome_gone:
                if chrome_exit is not None or chrome_signal:
                    exit_desc = f"exit={chrome_exit}"
                    if chrome_signal:
                        exit_desc += f" signal={chrome_signal}"
                else:
                    exit_desc = "exit=None（进程已不存在）"
                _abort(
                    f"Chrome 启动后立即退出（Chrome {exit_desc}）",
                    "chrome_unavailable",
                )
            # 只有真实的结构性进展才续期：helper 中继计数变化或 profile 目录
            # 被 Chrome 写入（冷启动建 profile/写文件）。Chrome 后台线程的
            # 零星 CPU/IO 跳动不算进展，否则“无响应但活着”会被拖到硬上限。
            fingerprint = (
                tuple(
                    state.get(key)
                    for key in (
                        "parentFramesIn",
                        "parentBytesIn",
                        "chromeFramesIn",
                        "chromeBytesIn",
                        "chromeFlushConfirmed",
                        "chromeFramesOut",
                        "chromeBytesOut",
                        "parentFramesOut",
                    )
                ),
                self._profile_fingerprint(),
            )
            now = time.monotonic()
            activity_now = activity[1:] if activity and activity[0] else None
            activity_advanced = False
            if activity_now is not None:
                previous = progress["activity"]
                if previous is not None:
                    cpu_delta = activity_now[0] - previous[0]
                    io_delta = sum(
                        max(0, activity_now[index] - previous[index])
                        for index in (1, 2, 3)
                    )
                    # 只为“明显”的启动 I/O/CPU 推进续期，避免后台线程的
                    # 零星跳动把“活着但不响应”拖到硬上限。
                    if cpu_delta >= 2_000_000 or io_delta >= 512 * 1024:
                        activity_advanced = True
                progress["activity"] = activity_now
            if not progress["baseline_ready"]:
                progress["baseline_ready"] = True
                progress["fingerprint"] = fingerprint
                progress["last_progress"] = now
                return False
            if fingerprint != progress["fingerprint"] or activity_advanced:
                progress["fingerprint"] = fingerprint
                progress["last_progress"] = now
                return True
            return False

        try:
            call_startup = getattr(self.cdp, "call_startup", None)
            if callable(call_startup):
                call_startup(
                    "Browser.getVersion",
                    timeout=CHROME_START_TIMEOUT,
                    hard_timeout=CHROME_START_MAX_TIMEOUT,
                    resend_interval=_CDP_STARTUP_PROBE_INTERVAL,
                    tick_interval=_CDP_STARTUP_TICK_INTERVAL,
                    on_tick=_on_tick,
                    stats=probe_stats,
                )
            else:
                # 兼容只实现 call() 的测试替身/旧调用方。
                self.cdp.call(
                    "Browser.getVersion",
                    timeout=CHROME_START_TIMEOUT,
                    session_id=None,
                )
            return
        except _BrowserError as exc:
            if exc.extra.get("startup_diagnosed"):
                raise
            state = self._poll_helper_state()
            helper_exit = _helper_exit_code()
            chrome_exit = state.get("chromeExitCode")
            chrome_signal = state.get("chromeExitSignal")
            detail = _diagnostics()
            if exc.code in ("cdp_disconnected", "browser_transport_unavailable"):
                if (
                    helper_exit is not None
                    or chrome_exit is not None
                    or chrome_signal
                ):
                    raise _BrowserError(
                        f"Chrome 启动后立即退出{detail}",
                        "chrome_unavailable",
                    ) from None
                raise _BrowserError(
                    f"CDP 管道不可用：{exc.message}{detail}",
                    "browser_transport_unavailable",
                ) from None
            if exc.code == "timeout":
                raise _BrowserError(
                    f"Chrome 未在 {CHROME_START_TIMEOUT:g} 秒内通过管道响应 "
                    f"Browser.getVersion{detail}",
                    "browser_transport_unavailable",
                ) from None
            raise

    def _poll_helper_state(self) -> dict[str, Any]:
        """增量解析 helper 写到 stderr 的结构化状态事件（JSON 行）。"""
        path = self._log_path
        if not path:
            return self._helper_state
        try:
            with open(path, "rb") as handle:
                handle.seek(self._helper_diag_offset)
                data = handle.read()
        except OSError:
            return self._helper_state
        if not data:
            return self._helper_state
        self._helper_diag_offset += len(data)
        text = self._helper_diag_partial + data.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self._helper_diag_partial = lines.pop()
        prefix = "cdp_pipe_proxy: "
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            for marker in _CHROME_FATAL_STARTUP_MARKERS:
                if marker in line:
                    self._helper_fatal_error = line
            if not line.startswith(prefix):
                continue
            payload = line[len(prefix) :]
            if not payload.startswith("{"):
                continue
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("event") == "state":
                self._helper_state = event
        return self._helper_state

    def _profile_fingerprint(self) -> tuple[int, int]:
        """profile 目录条目数 + 最新 mtime；排除本进程打开的 stderr 日志文件。"""
        profile = self.profile_dir
        if not profile:
            return (0, 0)
        count = 0
        latest = 0
        try:
            for root, dirs, files in os.walk(profile):
                count += len(dirs) + len(files)
                for name in files:
                    if name == "chrome-stderr.log":
                        continue
                    try:
                        mtime = os.stat(os.path.join(root, name)).st_mtime_ns
                    except OSError:
                        continue
                    if mtime > latest:
                        latest = mtime
                if count > 400:
                    break
        except OSError:
            pass
        return (count, latest)

    def _write_launch_log(self, chrome: str, arguments: list[str]) -> None:
        if self._log_handle is None:
            return
        try:
            line = json.dumps(
                {
                    "event": "browser_tool_launch",
                    "transport": "pipe",
                    "chrome": chrome,
                    "args": arguments,
                },
                ensure_ascii=False,
            )
            self._log_handle.write((line + "\n").encode("utf-8"))
            self._log_handle.flush()
        except OSError:
            pass

    def stop(self) -> None:
        cdp, transport, process = self.cdp, self.transport, self.process
        self.cdp = None
        self.transport = None
        self.process = None
        self.session_id = None
        if cdp is not None:
            try:
                cdp.call("Browser.close", timeout=2.0, session_id=None)
            except Exception:  # noqa: BLE001 - 关闭失败继续走强制清理
                pass
        if transport is not None:
            transport.close()
        elif process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
            except Exception:  # noqa: BLE001
                _kill_process_tree(process)
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None
        self._remove_profile()

    def _remove_profile(self) -> None:
        profile = self.profile_dir
        self.profile_dir = None
        self._log_path = None
        if not profile or self.persistent:
            return
        for _ in range(20):
            if not os.path.exists(profile):
                return
            shutil.rmtree(profile, ignore_errors=True)
            if not os.path.exists(profile):
                return
            time.sleep(0.1)

    def _read_log_tail(self, limit: int = 1500) -> str:
        if self._log_handle is not None:
            try:
                self._log_handle.flush()
            except OSError:
                pass
        if not self._log_path:
            return ""
        try:
            content = Path(self._log_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return content.strip()[-limit:]


# ---------------------------------------------------------------------------
# 会话辅助
# ---------------------------------------------------------------------------
def session_profile_dir() -> str | None:
    """当前会话的临时 profile 目录（测试用于确认清理）。"""
    session = _browser_state._SESSION
    return session.profile_dir if session is not None else None


def persistent_profile_enabled() -> bool:
    """F6：是否启用持久 profile（默认关；读取 config 的 BROWSER_PERSISTENT_PROFILE）。"""
    try:
        from agent import config as _config

        return bool(_config.browser_persistent_profile_enabled())
    except Exception:  # noqa: BLE001 - 配置不可用时按环境变量保守解析
        raw = os.environ.get(PERSISTENT_PROFILE_ENV, "")
        return raw.strip().lower() in {"1", "true", "yes", "on"}


def persistent_profile_path() -> Path:
    """F6：持久 profile 目录 ``<DATA_DIR>/browser-profile/``。"""
    try:
        from agent import config as _config

        return Path(_config.browser_profile_dir())
    except Exception:  # noqa: BLE001 - 回退到 DATA_DIR/cwd
        base = os.environ.get("DATA_DIR", "").strip()
        return Path(base).expanduser() / "browser-profile" if base else Path.cwd() / "browser-profile"


def persistent_profile_status() -> dict[str, Any]:
    """F6：设置页展示的持久 profile 状态。"""
    path = persistent_profile_path()
    return {
        "persistent": persistent_profile_enabled(),
        "profileDir": str(path),
        "exists": path.is_dir(),
    }


def clear_persistent_profile() -> dict:
    """F6：设置页一键清除持久 profile（先关闭浏览器会话再删除目录）。"""
    path = persistent_profile_path()
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        _browser_state._SESSION = None
        if session is not None:
            session.stop()
        if path.exists():
            for _ in range(20):
                shutil.rmtree(path, ignore_errors=True)
                if not path.exists():
                    break
                time.sleep(0.05)
        cleared = not path.exists()
    data = {
        "cleared": cleared,
        "persistent": persistent_profile_enabled(),
        "profileDir": str(path),
        "exists": path.exists(),
        "error_code": "",
    }
    if not cleared:
        return fail("无法清除浏览器持久 profile（文件可能被占用）", data)
    return ok(data, "已清除浏览器持久 profile（登录态与 Cookies 已删除）。" if cleared else "")


def _ensure_session() -> _BrowserSession:
    """返回可用会话；必要时惰性启动 Chrome。调用方必须持有 ``_SESSION_LOCK``。"""
    session = _browser_state._SESSION
    if session is not None:
        process = session.process
        if process is not None and process.poll() is None and session.cdp is not None:
            return session
        # Chrome 已退出/会话损坏：清掉旧状态后重启。
        session.stop()
        _browser_state._SESSION = None
    session = _BrowserSession()
    session.start()
    _browser_state._SESSION = session
    return session


def shutdown_browser() -> None:
    """关闭浏览器并删除临时 profile；可重复调用。"""
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        _browser_state._SESSION = None
        if session is not None:
            session.stop()


atexit.register(shutdown_browser)
