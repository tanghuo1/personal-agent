"""浏览器会话生命周期、持久 profile 与单例管理（browser_tool 拆分）。"""
from __future__ import annotations

from . import _browser_state
from ._browser_policy import (
    CHROME_START_TIMEOUT,
    PERSISTENT_PROFILE_ENV,
    Path,
    _BrowserError,
    _chrome_missing_message,
    _find_chrome,
    _host_resolver_rules,
    atexit,
    fail,
    json,
    ok,
    os,
    shutil,
    tempfile,
    time,
)
from ._browser_cdp import (
    _CDP,
    _CDPTransport,
    _harden_profile_acl,
    _kill_process_tree,
)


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
        """在启动超时内等待管道上的 Chrome 响应（Browser.getVersion）。

        只发送一次探测并等满整个启动预算。以前每 1 秒重发一个新 id 并丢弃
        迟到响应：Chrome 启动慢时（冷盘/runner 负载高）每条响应都可能略慢于
        1 秒，旧响应被丢弃、新探测又超时，形成永久失败直到 25 秒超时。
        """
        assert self.cdp is not None
        transport = self.transport
        try:
            self.cdp.call(
                "Browser.getVersion",
                timeout=CHROME_START_TIMEOUT,
                session_id=None,
            )
            return
        except _BrowserError as exc:
            exit_code = (
                transport.process.poll()
                if transport is not None and transport.process is not None
                else None
            )
            tail = self._read_log_tail()
            detail = (
                f"（helper exit={exit_code}）" if exit_code is not None else ""
            )
            if tail:
                detail += f"；stderr 尾部：{tail}"
            if exc.code in ("cdp_disconnected", "browser_transport_unavailable"):
                if exit_code is not None:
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
