"""无头 Chrome CDP 私有管道客户端与传输层（browser_tool 拆分）。"""
from __future__ import annotations

from ._browser_policy import (
    CDP_CALL_TIMEOUT,
    Path,
    _BrowserError,
    _CDP_FRAME_SEPARATOR,
    _CDP_HELPER_NAME,
    _NODE_ENV,
    _allowed_network_url,
    json,
    os,
    queue,
    shutil,
    subprocess,
    sys,
    threading,
    time,
)


_DEFAULT_SESSION = object()


class _CDP:
    """极简同步 CDP 客户端：请求/响应匹配 + Fetch 事件即时处理。

    所有帧都经由 ``_CDPTransport``（Node helper 的私有管道）收发；browser 级
    命令不带 sessionId，页面命令带 ``Target.attachToTarget(flatten=True)``
    返回的 sessionId。
    """

    def __init__(self, transport: "_CDPTransport") -> None:
        self._transport = transport
        self._next_id = 0
        self.default_session_id: str | None = None
        self.load_events = 0
        self.last_frame_url = ""
        self.blocked_documents: list[str] = []
        self.blocked_requests: list[str] = []

    def _send_raw(self, payload: dict[str, Any]) -> None:
        try:
            self._transport.send(payload)
        except _BrowserError:
            raise
        except Exception as exc:  # noqa: BLE001 - 连接已断统一转可读错误
            raise _BrowserError(f"Chrome DevTools 管道已断开：{exc}", "cdp_disconnected") from None

    def _send_command(
        self, method: str, params: dict[str, Any], *, session_id: str | None = None
    ) -> None:
        """发送不等待响应的 CDP 命令（事件应答也必须带整数 id）。"""
        self._next_id += 1
        payload: dict[str, Any] = {
            "id": self._next_id,
            "method": method,
            "params": params,
        }
        if session_id:
            payload["sessionId"] = session_id
        self._send_raw(payload)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = CDP_CALL_TIMEOUT,
        session_id: str | None | object = _DEFAULT_SESSION,
    ) -> dict[str, Any]:
        """发送 CDP 命令并等待同 id 响应；期间处理 Fetch 暂停事件。"""
        if session_id is _DEFAULT_SESSION:
            active_session = self.default_session_id
        else:
            active_session = session_id  # type: ignore[assignment]
        self._next_id += 1
        request_id = self._next_id
        payload: dict[str, Any] = {"id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        if active_session:
            payload["sessionId"] = active_session
        self._send_raw(payload)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _BrowserError(
                    f"CDP 调用超时（>{timeout:g} 秒）：{method}", "timeout"
                )
            message = self._recv(remaining)
            if message is None:
                continue
            if message.get("method"):
                self._handle_event(message)
                continue
            if message.get("id") != request_id:
                continue
            return self._response_result(method, message)

    def call_startup(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float,
        hard_timeout: float,
        resend_interval: float,
        tick_interval: float,
        on_tick: Any = None,
        stats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Chrome 启动探测：同一 request id 重发 + 可续期的安静超时。

        - ``timeout`` 是“安静预算”：距最近一次可观察启动进展超过它即失败；
        - ``on_tick()`` 每个采样周期调用一次，返回 True 表示观察到进展，
          安静预算顺延到 ``now + timeout``，总等待不超过 ``hard_timeout``；
          它也可以抛 ``_BrowserError`` 立即中止（例如 Chrome 已退出）；
        - 无响应时每 ``resend_interval`` 用**同一 request id** 重发同一帧：
          只读探测幂等，迟到响应仍按原 id 命中，绝不换新 id 丢弃迟到响应。
        """
        self._next_id += 1
        request_id = self._next_id
        payload: dict[str, Any] = {"id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send_raw(payload)
        sends = 1
        if stats is not None:
            stats.update({"request_id": request_id, "sends": sends})
        began = time.monotonic()
        last_send = began
        last_tick = began
        quiet_deadline = began + timeout
        hard_deadline = began + max(hard_timeout, timeout)
        while True:
            now = time.monotonic()
            if now >= hard_deadline or now >= quiet_deadline:
                raise _BrowserError(
                    f"CDP 调用超时（>{timeout:g} 秒）：{method}", "timeout"
                )
            if now - last_tick >= tick_interval:
                last_tick = now
                if on_tick is not None and on_tick():
                    quiet_deadline = min(now + timeout, hard_deadline)
                    continue
            wake = min(
                last_tick + tick_interval,
                last_send + resend_interval,
                quiet_deadline,
                hard_deadline,
            )
            message = self._recv(max(0.0, wake - now))
            if message is not None:
                if message.get("method"):
                    self._handle_event(message)
                    continue
                if message.get("id") != request_id:
                    continue
                if stats is not None:
                    stats["elapsed"] = time.monotonic() - began
                return self._response_result(method, message)
            now = time.monotonic()
            if now - last_send >= resend_interval:
                self._send_raw(payload)
                sends += 1
                last_send = now
                if stats is not None:
                    stats["sends"] = sends

    def _response_result(self, method: str, message: dict[str, Any]) -> dict[str, Any]:
        error = message.get("error")
        if error:
            detail = str(error.get("message") or error)
            code = "cdp_error"
            lowered = detail.lower()
            if "context" in lowered and "destroy" in lowered:
                code = "context_destroyed"
            raise _BrowserError(f"CDP {method} 失败：{detail}", code)
        return message.get("result") or {}

    def pump(self, timeout: float) -> bool:
        """等待并处理一条消息（事件或陈旧响应）；超时返回 False。"""
        message = self._recv(timeout)
        if message is None:
            return False
        if message.get("method"):
            self._handle_event(message)
        return True

    def _recv(self, timeout: float) -> dict[str, Any] | None:
        try:
            return self._transport.recv(timeout)
        except _BrowserError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _BrowserError(f"Chrome DevTools 管道异常：{exc}", "cdp_disconnected") from None

    def _handle_event(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        session_id = message.get("sessionId")
        if method == "Fetch.requestPaused":
            self._handle_request_paused(params, session_id)
        elif method == "Page.loadEventFired":
            self.load_events += 1
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if frame.get("url"):
                self.last_frame_url = str(frame["url"])
        elif method == "Inspector.detached":
            raise _BrowserError("Chrome 页面会话已分离（Inspector.detached）", "cdp_detached")

    def _handle_request_paused(
        self, params: dict[str, Any], session_id: str | None
    ) -> None:
        request_id = params.get("requestId")
        request = params.get("request") or {}
        url = str(request.get("url") or "")
        if not request_id:
            return
        if _allowed_network_url(url):
            self._send_command(
                "Fetch.continueRequest",
                {"requestId": request_id},
                session_id=session_id,
            )
            return
        self.blocked_requests.append(url)
        if str(params.get("resourceType") or "") == "Document":
            self.blocked_documents.append(url)
        self._send_command(
            "Fetch.failRequest",
            {"requestId": request_id, "errorReason": "BlockedByClient"},
            session_id=session_id,
        )


def _find_node() -> str | None:
    """返回 Node 可执行文件路径；未安装时返回 None。"""
    override = os.environ.get(_NODE_ENV)
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
    return shutil.which("node") or shutil.which("node.exe")


def _cdp_helper_path() -> Path:
    return Path(__file__).resolve().with_name(_CDP_HELPER_NAME)


def _transport_missing_message(detail: str) -> str:
    return (
        "浏览器 CDP 传输不可用：本工具只通过 Node helper 的 "
        "--remote-debugging-pipe 私有管道连接 Chrome，不启用也不回退到任何 "
        f"DevTools TCP/WebSocket 端口。{detail}"
    )


def _no_window_flags() -> int:
    if sys.platform.startswith("win"):
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    """强制终止 helper（Windows 上连同其 Chrome 子进程）。"""
    if sys.platform.startswith("win"):
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
                creationflags=_no_window_flags(),
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            process.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except Exception:  # noqa: BLE001
        try:
            process.kill()
            process.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def _windows_process_image_path(pid: int) -> str | None:
    """用 Win32 API 查询进程映像全路径；不启动 tasklist 等外部子进程。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited_information = 0x1000
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                return None
            return buffer.value or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - 查询失败按查不到处理
        return None


def _helper_identity_mismatch(process: subprocess.Popen[bytes], node_path: str) -> bool:
    """确认 helper PID 仍是计划启动的 Node 进程；查不到时按尽力而为放行。"""
    if process.poll() is not None:
        return True
    expected = Path(node_path).name.lower()
    if sys.platform.startswith("win") and expected and not expected.endswith(".exe"):
        expected += ".exe"
    try:
        if sys.platform.startswith("win"):
            image_path = _windows_process_image_path(process.pid)
            if not image_path:
                # 查询不到时：进程已退出算不匹配，否则按尽力而为放行。
                return process.poll() is not None
            image = Path(image_path).name.lower()
            return bool(image) and image != expected
        return os.path.realpath(f"/proc/{process.pid}/exe") != os.path.realpath(node_path)
    except Exception:  # noqa: BLE001 - 查询失败不阻断已由 Popen 持有的子进程
        return False


def _harden_profile_acl(path: str) -> None:
    """尽力把临时 profile 限制为当前用户（Windows icacls / POSIX chmod）。"""
    try:
        if sys.platform.startswith("win"):
            user = os.environ.get("USERNAME")
            domain = os.environ.get("USERDOMAIN")
            account = f"{domain}\\{user}" if domain and user else user
            if not account:
                return
            subprocess.run(
                [
                    "icacls",
                    path,
                    "/inheritance:r",
                    "/grant:r",
                    f"{account}:(OI)(CI)F",
                ],
                capture_output=True,
                timeout=15,
                creationflags=_no_window_flags(),
            )
        else:
            os.chmod(path, 0o700)
    except Exception:  # noqa: BLE001 - ACL 收紧是纵深防御，失败不阻断启动
        return


_TRANSPORT_CLOSED = object()


class _CDPTransport:
    """Node helper 私有管道的 Python 端：NUL 分隔 JSON 帧 + 后台读取线程。"""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self._queue: queue.Queue[Any] = queue.Queue()
        self._write_lock = threading.Lock()
        self.bytes_read = 0
        self.frames_read = 0
        self._reader = threading.Thread(
            target=self._read_loop, name="browser-cdp-pipe", daemon=True
        )
        self._reader.start()

    def stats(self) -> dict[str, Any]:
        """供启动失败诊断：从 helper stdout 实际读到的字节/帧数。"""
        return {
            "stdout_bytes_read": self.bytes_read,
            "stdout_frames_read": self.frames_read,
        }

    @classmethod
    def start(
        cls,
        chrome: str,
        chrome_arguments: list[str],
        environment: dict[str, str],
        log_handle: Any,
    ) -> "_CDPTransport":
        node = _find_node()
        if node is None:
            raise _BrowserError(
                _transport_missing_message(
                    "未找到 node（可设置 BROWSER_TOOL_NODE 指向 node 可执行文件）。"
                ),
                "browser_transport_unavailable",
            )
        helper = _cdp_helper_path()
        if not helper.is_file():
            raise _BrowserError(
                _transport_missing_message(f"缺少 Node helper：{helper}"),
                "browser_transport_unavailable",
            )
        config = json.dumps({"chrome": chrome, "args": chrome_arguments})
        try:
            process = subprocess.Popen(
                [node, str(helper), config],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log_handle,
                env=environment,
                bufsize=0,
                creationflags=_no_window_flags(),
            )
        except OSError as exc:
            raise _BrowserError(
                _transport_missing_message(f"无法启动 Node helper：{exc}"),
                "browser_transport_unavailable",
            ) from None
        if process.stdin is None or process.stdout is None:
            try:
                process.kill()
            except OSError:
                pass
            raise _BrowserError(
                _transport_missing_message("Node helper 管道创建失败。"),
                "browser_transport_unavailable",
            )
        if _helper_identity_mismatch(process, node):
            try:
                process.kill()
                process.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
            raise _BrowserError(
                _transport_missing_message(
                    f"Node helper 进程身份校验失败（pid={process.pid}）。"
                ),
                "browser_transport_unavailable",
            )
        return cls(process)

    def send(self, payload: dict[str, Any]) -> None:
        if self.process.poll() is not None:
            raise _BrowserError(
                "Chrome/Node CDP 管道已退出。", "cdp_disconnected"
            )
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        data += _CDP_FRAME_SEPARATOR
        if self.process.stdin is None:
            raise _BrowserError("CDP 管道 stdin 已关闭。", "cdp_disconnected")
        fd = self.process.stdin.fileno()
        view = memoryview(data)
        try:
            with self._write_lock:
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("short write")
                    view = view[written:]
        except (OSError, ValueError) as exc:
            raise _BrowserError(
                f"写入 CDP 管道失败：{exc}", "cdp_disconnected"
            ) from None

    def recv(self, timeout: float) -> dict[str, Any] | None:
        try:
            item = self._queue.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None
        if item is _TRANSPORT_CLOSED:
            raise _BrowserError(
                "Chrome/Node CDP 管道已关闭。", "cdp_disconnected"
            )
        return item if isinstance(item, dict) else None

    def _read_loop(self) -> None:
        assert self.process.stdout is not None
        fd = self.process.stdout.fileno()
        buffer = b""
        try:
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                self.bytes_read += len(chunk)
                buffer += chunk
                if len(buffer) > 64 * 1024 * 1024:
                    break
                while _CDP_FRAME_SEPARATOR in buffer:
                    frame, _, buffer = buffer.partition(_CDP_FRAME_SEPARATOR)
                    if not frame:
                        continue
                    try:
                        message = json.loads(frame.decode("utf-8", errors="replace"))
                    except (TypeError, ValueError):
                        continue
                    if isinstance(message, dict):
                        self.frames_read += 1
                        self._queue.put(message)
        finally:
            self._queue.put(_TRANSPORT_CLOSED)

    def close(self, timeout: float = 5.0) -> None:
        process = self.process
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
        except Exception:  # noqa: BLE001
            pass
        try:
            if process.stdout is not None:
                process.stdout.close()
        except (OSError, ValueError):
            pass
