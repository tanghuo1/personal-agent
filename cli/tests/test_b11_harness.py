"""B11 启动环境与计数契约（不重复验收用例本身）。

覆盖 0.1.11 review 暴露的两类不稳定：

1. **整类跳过不可见**：0.1.11 review 里 ``BrowserToolTest.setUpClass`` 缺
   Chrome/Node 时只留下一条 ``setUpClass (...)`` 伪跳过，25 个 B11 用例从计数里
   消失。验收用例已改为逐用例 skip；本文件同时提供不运行测试的预检清单
   （``b11_status()`` / ``--manifest``），把同一原因展开成每个测试 ID 并断言。
2. **USERPROFILE 被启动器改写**：Chrome 158 即使收到显式非默认
   ``--user-data-dir``，只要子进程的 ``USERPROFILE`` 不能规范化为 OS 用户目录，
   就拒绝 ``--remote-debugging-pipe`` 并输出 ``DevTools remote debugging
   requires a non-default data directory``。这里固定启动环境契约（应用状态目录
  一律沙箱化，USERPROFILE 保持 OS 真值），并连续跑 3 次全新 profile 验证：
   管道握手、本地 fixture、无 ``DevToolsActivePort``、无 TCP 回退、Chrome/Node
   退出、profile 清理。

诊断入口（不访问真实站点/账号，仅本机回环 fixture）::

    python tests/test_b11_harness.py --manifest
    python tests/test_b11_harness.py --repro-synthetic-userprofile
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

_CLI_ROOT = Path(__file__).resolve().parents[1]
if str(_CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(_CLI_ROOT))

# 与验收用例相同的初始化顺序：先建 graph，避免注册表缓存“不可用”状态。
import agent.graph  # noqa: F401,E402
from tools import browser_tool  # noqa: E402

try:  # discover -s tests 时按顶层模块导入
    from tests import test_browser_tool as browser_acceptance
except ImportError:  # pragma: no cover - 直接运行本文件时
    import test_browser_tool as browser_acceptance  # type: ignore[no-redef]

_ENV_KEYS = (
    "SystemRoot",
    "windir",
    "COMSPEC",
    "ComSpec",
    "PATHEXT",
    "PATH",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "USERNAME",
    "USERDOMAIN",
    "USERPROFILE",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)
_PROXY_KEYS = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
)
_DEVTOOLS_REFUSAL = "DevTools remote debugging requires a non-default data directory"


def _env_get(name: str) -> str:
    """Windows 环境变量大小写不敏感；统一按名字取值。"""
    for key, value in os.environ.items():
        if key.lower() == name.lower():
            return value
    return ""


def _sandbox_dirs(root: Path) -> dict[str, Path]:
    dirs = {
        "data": root / "data",
        "appdata": root / "appdata",
        "home": root / "home",
        "localappdata": root / "localappdata",
        "temp": root / "temp",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def _same_path(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    return browser_acceptance._same_path(left, right)


def _canonical_user_profile() -> str | None:
    return browser_acceptance._os_user_profile()


def _userprofile_mismatch() -> bool:
    """未设置 USERPROFILE 时 Chrome 接受；存在但为空/指向别处才算不匹配。"""
    real = _canonical_user_profile()
    if not real:
        return False
    if not any(key.lower() == "userprofile" for key in os.environ):
        return False
    return not _same_path(_env_get("USERPROFILE"), real)


def b11_test_ids() -> list[str]:
    """``BrowserToolTest`` 的全部具体测试 ID（按加载顺序）。"""
    case = browser_acceptance.BrowserToolTest
    names = unittest.TestLoader().getTestCaseNames(case)
    return [f"{case.__module__}.{case.__name__}.{name}" for name in names]


def _blockers() -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []
    chrome = browser_tool._find_chrome()
    if chrome is None:
        blockers.append(
            {
                "code": "chrome_missing",
                "detail": browser_tool._chrome_missing_message(),
            }
        )
    node = browser_tool._find_node()
    if node is None:
        blockers.append(
            {
                "code": "node_missing",
                "detail": (
                    f"未找到 node（可设置 {browser_tool._NODE_ENV} 指向 node 可执行文件）。"
                ),
            }
        )
    helper = browser_tool._cdp_helper_path()
    if not helper.is_file():
        blockers.append(
            {
                "code": "cdp_helper_missing",
                "detail": f"缺少 Node helper：{helper}",
            }
        )
    return blockers


def b11_status() -> dict[str, Any]:
    """当前环境下 B11 的可运行性与**逐测试 ID** 的跳过清单。"""
    ids = b11_test_ids()
    blockers = _blockers()
    warnings: list[dict[str, str]] = []
    if _userprofile_mismatch():
        warnings.append(
            {
                "code": "userprofile_mismatch",
                "detail": (
                    "USERPROFILE 不是 OS 用户目录；Chrome 158 会拒绝 "
                    "--remote-debugging-pipe。验收用例启动前会临时还原为 OS 真值。"
                ),
            }
        )
    chrome = browser_tool._find_chrome()
    node = browser_tool._find_node()
    runnable = not blockers
    return {
        "class": "BrowserToolTest",
        "testCount": len(ids),
        "runnable": runnable,
        "reason": blockers[0]["code"] if blockers else None,
        "detail": blockers[0]["detail"] if blockers else None,
        "blockers": blockers,
        "warnings": warnings,
        "skippedTestIds": [] if runnable else ids,
        "environment": {
            "chrome": chrome,
            "node": node,
            "helper": str(browser_tool._cdp_helper_path()),
            "programFiles": _env_get("PROGRAMFILES") or None,
            "userProfile": _env_get("USERPROFILE") or None,
            "osUserProfile": _canonical_user_profile(),
        },
    }


def launch_env(root: Path, *, minimal: bool = False) -> dict[str, str]:
    """B11 启动环境：应用状态目录全沙箱化，USERPROFILE 保持 OS 真值。

    ``minimal=True`` 只保留启动 Chrome/Node 必需的系统变量（诊断用）；
    ``minimal=False`` 在调用方当前环境上覆盖同样的键（单元测试进程内用）。
    """
    dirs = _sandbox_dirs(root)
    if minimal:
        env: dict[str, str] = {}
        for name in _ENV_KEYS:
            value = _env_get(name)
            if value:
                env[name] = value
        for name in _PROXY_KEYS:
            env.pop(name, None)
    else:
        env = dict(os.environ)
        for name in list(env):
            if name.lower() in {key.lower() for key in _PROXY_KEYS}:
                env.pop(name, None)
    real = _canonical_user_profile()
    if real:
        env["USERPROFILE"] = real
    env.update(
        {
            "DATA_DIR": str(dirs["data"]),
            "APPDATA": str(dirs["appdata"]),
            "HOME": str(dirs["home"]),
            "TEMP": str(dirs["temp"]),
            "TMP": str(dirs["temp"]),
            "LOCALAPPDATA": str(dirs["localappdata"]),
        }
    )
    chrome = browser_tool._find_chrome()
    if chrome:
        env["BROWSER_TOOL_CHROME"] = chrome
    node = browser_tool._find_node()
    if node:
        env["BROWSER_TOOL_NODE"] = node
    return env


@contextmanager
def isolated_browser_env(root: Path, *, minimal: bool = False) -> Iterator[dict[str, Path]]:
    """应用 :func:`launch_env`，并把 ``tempfile`` 缓存指向沙箱 TEMP。"""
    dirs = _sandbox_dirs(root)
    env = launch_env(root, minimal=minimal)
    previous_temp = tempfile.tempdir
    saved_proxies = {
        key: os.environ.pop(key)
        for key in list(os.environ)
        if key.lower() in {name.lower() for name in _PROXY_KEYS}
    }
    tempfile.tempdir = str(dirs["temp"])
    try:
        with patch.dict(os.environ, env, clear=minimal):
            yield dirs
    finally:
        tempfile.tempdir = previous_temp
        os.environ.update(saved_proxies)


def _wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes

        synchronize = 0x00100000
        query_limited = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(synchronize | query_limited, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def classify_launch_failure(
    message: str,
    *,
    userprofile: str | None,
    os_userprofile: str | None,
) -> str | None:
    """把启动失败归类；Chrome 158 的 USERPROFILE 拒绝是环境问题，不是产品缺陷。"""
    if _DEVTOOLS_REFUSAL not in message:
        return None
    if not os_userprofile or userprofile is None:
        return "chrome_refuses_remote_debugging"
    if not _same_path(userprofile, os_userprofile):
        return "userprofile_mismatch"
    return "chrome_refuses_remote_debugging"


class B11HarnessTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        browser_tool.shutdown_browser()
        self.addCleanup(browser_tool.shutdown_browser)

    # -- 计数/清单 --------------------------------------------------------
    def test_skip_manifest_lists_every_test_id(self) -> None:
        ids = b11_test_ids()
        self.assertGreaterEqual(len(ids), 20)
        with patch.object(browser_tool, "_find_chrome", return_value=None):
            status = b11_status()
        self.assertIs(status["runnable"], False)
        self.assertEqual(status["reason"], "chrome_missing")
        self.assertEqual(status["skippedTestIds"], ids)
        self.assertEqual(status["testCount"], len(ids))
        for test_id in status["skippedTestIds"]:
            self.assertIn(".BrowserToolTest.", test_id)
            self.assertNotIn("setUpClass", test_id)

    def test_manifest_reports_userprofile_mismatch_as_warning_not_skip(self) -> None:
        with patch.object(
            browser_tool, "_find_chrome", return_value=str(Path(browser_tool.__file__))
        ), patch.object(browser_tool, "_find_node", return_value=sys.executable):
            if _canonical_user_profile() is None:
                self.skipTest("当前平台没有 OS 用户目录真值，跳过 USERPROFILE 分类")
            fake_home = Path(tempfile.mkdtemp(prefix="b11-fake-home-"))
            self.addCleanup(shutil.rmtree, str(fake_home), True)
            for value in (str(fake_home), ""):
                with self.subTest(userprofile=value or "<empty>"):
                    with patch.dict(os.environ, {"USERPROFILE": value}):
                        status = b11_status()
                        classified = classify_launch_failure(
                            f"启动失败；{_DEVTOOLS_REFUSAL}。",
                            userprofile=os.environ["USERPROFILE"],
                            os_userprofile=_canonical_user_profile(),
                        )
                    self.assertIs(status["runnable"], True)
                    self.assertEqual(
                        [warning["code"] for warning in status["warnings"]],
                        ["userprofile_mismatch"],
                    )
                    self.assertEqual(classified, "userprofile_mismatch")

    # -- 环境契约 ---------------------------------------------------------
    def test_launch_env_isolates_app_state_and_preserves_launch_inputs(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="b11-env-contract-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        env = launch_env(root, minimal=True)
        dirs = _sandbox_dirs(root)
        for key in ("DATA_DIR", "APPDATA", "HOME", "TEMP", "TMP", "LOCALAPPDATA"):
            self.assertIn(key, env)
            self.assertTrue(
                Path(env[key]).resolve().is_relative_to(root.resolve()),
                f"{key} 未落进沙箱：{env[key]}",
            )
        self.assertEqual(env["TEMP"], str(dirs["temp"]))
        self.assertFalse(any(key.lower() in {k.lower() for k in _PROXY_KEYS} for key in env))
        real = _canonical_user_profile()
        if real:
            self.assertTrue(_same_path(env.get("USERPROFILE"), real))
        chrome = browser_tool._find_chrome()
        if chrome:
            self.assertEqual(env["BROWSER_TOOL_CHROME"], chrome)
        node = browser_tool._find_node()
        if node:
            self.assertEqual(env["BROWSER_TOOL_NODE"], node)
        for key in ("SystemRoot", "PATH"):
            if _env_get(key):
                self.assertEqual(env.get(key), _env_get(key))
        self.assertNotIn("OPENAI_API_KEY", env)

    # -- 3 次全新 profile 的端到端 -------------------------------------------------
    def test_three_consecutive_fresh_profile_pipe_runs(self) -> None:
        status = b11_status()
        if not status["runnable"]:
            self.skipTest(f"{status['reason']}: {status['detail']}")

        root = Path(tempfile.mkdtemp(prefix="b11-harness-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        server = browser_acceptance._QuietServer(
            ("127.0.0.1", 0), browser_acceptance._FixtureHandler
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop_server() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop_server)
        _, port = server.server_address[:2]
        origin = f"http://127.0.0.1:{port}"
        tmp_profile_prefix = "b11-chrome-"

        with isolated_browser_env(root) as dirs:
            if _canonical_user_profile():
                self.assertTrue(
                    _same_path(os.environ.get("USERPROFILE"), _canonical_user_profile())
                )
            self.assertEqual(tempfile.gettempdir(), str(dirs["temp"]))
            with patch.dict(os.environ, {browser_tool.ORIGINS_ENV: origin}):
                seen_profiles: set[str] = set()
                for index in range(3):
                    with self.subTest(run=index):
                        browser_tool.shutdown_browser()
                        opened = browser_tool.browser_open(
                            {"url": f"{origin}/hello", "max_chars": 200}
                        )
                        self.assertIs(opened["ok"], True, opened["message"])
                        session = browser_tool._SESSION
                        self.assertIsNotNone(session)
                        assert session is not None
                        profile = browser_tool.session_profile_dir()
                        self.assertIsNotNone(profile)
                        assert profile is not None
                        profile_path = Path(profile)
                        self.assertTrue(profile_path.name.startswith(tmp_profile_prefix))
                        self.assertTrue(
                            profile_path.resolve().is_relative_to(
                                dirs["temp"].resolve()
                            ),
                            f"profile 未使用沙箱 TEMP：{profile}",
                        )
                        self.assertNotIn(profile, seen_profiles)
                        seen_profiles.add(profile)
                        self.assertFalse((profile_path / "DevToolsActivePort").exists())

                        log = (profile_path / "chrome-stderr.log").read_text(
                            encoding="utf-8", errors="replace"
                        )
                        self.assertIn('"transport": "pipe"', log)
                        self.assertIn("--remote-debugging-pipe", log)
                        self.assertNotIn("--remote-debugging-port", log)
                        self.assertNotIn(_DEVTOOLS_REFUSAL, log)
                        chrome_pid_match = re.search(
                            r"cdp_pipe_proxy: spawned Chrome pid=(\d+)", log
                        )
                        self.assertIsNotNone(chrome_pid_match, log[-500:])
                        assert chrome_pid_match is not None
                        chrome_pid = int(chrome_pid_match.group(1))
                        helper_process = session.process
                        self.assertIsNotNone(helper_process)
                        assert helper_process is not None
                        helper_pid = helper_process.pid
                        self.assertTrue(_pid_alive(helper_pid))
                        self.assertTrue(_pid_alive(chrome_pid))

                        version = session.cdp.call(
                            "Browser.getVersion", session_id=None
                        )
                        self.assertIn("product", version)
                        read = browser_tool.browser_read({})
                        self.assertIs(read["ok"], True, read["message"])
                        self.assertIn("loopback fixture", read["data"]["text"])
                        self.assertFalse((profile_path / "DevToolsActivePort").exists())

                        browser_tool.shutdown_browser()
                        self.assertFalse(profile_path.exists(), f"profile 未清理：{profile}")
                        self.assertTrue(
                            _wait_until(
                                lambda: helper_process.poll() is not None, 10
                            )
                        )
                        self.assertTrue(
                            _wait_until(lambda: not _pid_alive(helper_pid), 10),
                            f"Node helper 进程未退出：pid={helper_pid}",
                        )
                        self.assertTrue(
                            _wait_until(lambda: not _pid_alive(chrome_pid), 10),
                            f"Chrome 进程未退出：pid={chrome_pid}",
                        )

    def test_wait_for_cdp_accepts_slow_response_without_resending(self) -> None:
        """启动探测只发一次并等满启动预算，不因单次响应慢于 1 秒反复丢弃重发。"""
        from tools import _browser_session
        from tools._browser_policy import _BrowserError

        class _SlowCDP:
            def __init__(self, delay: float) -> None:
                self.delay = delay
                self.calls = 0

            def call(self, method, params=None, *, timeout=10.0, session_id=None):
                del params, session_id
                self.calls += 1
                if timeout < self.delay:
                    time.sleep(timeout)
                    raise _BrowserError(
                        f"CDP 调用超时（>{timeout:g} 秒）：{method}", "timeout"
                    )
                time.sleep(self.delay)
                return {"product": "Chrome/test"}

        class _StubSession(_browser_session._BrowserSession):
            def __init__(self) -> None:
                super().__init__()
                self.cdp = _SlowCDP(1.1)

            def _read_log_tail(self, limit: int = 1500) -> str:
                del limit
                return ""

        session = _StubSession()
        with patch.object(_browser_session, "CHROME_START_TIMEOUT", 3.0):
            session._wait_for_cdp()
        self.assertEqual(session.cdp.calls, 1)

    def test_startup_probe_resends_same_id_and_recovers_dropped_probe(self) -> None:
        """启动探针未送达时以同一请求 id 重发；迟到响应仍按同一 id 接受。"""
        from tools._browser_cdp import _CDP

        class _PipeTransport:
            def __init__(self, *, drop_first: bool, answer_after: float) -> None:
                self.sent: list[dict[str, Any]] = []
                self.sent_at: list[float] = []
                self.answer_after = answer_after
                self.drop_first = drop_first

            def send(self, payload: dict[str, Any]) -> None:
                self.sent.append(dict(payload))
                self.sent_at.append(time.monotonic())

            def recv(self, timeout: float) -> dict[str, Any] | None:
                deadline = time.monotonic() + timeout
                while True:
                    now = time.monotonic()
                    threshold = 2 if self.drop_first else 1
                    if len(self.sent) >= threshold:
                        if now - self.sent_at[threshold - 1] >= self.answer_after:
                            return {
                                "id": self.sent[-1]["id"],
                                "result": {"product": "Chrome/test"},
                            }
                    if now >= deadline:
                        return None
                    time.sleep(min(0.01, max(0.0, deadline - now)))

            def stats(self) -> dict[str, Any]:
                return {"stdout_bytes_read": 0, "stdout_frames_read": 1}

        # 第一帧“丢失”：重发同一个 id 的探针后拿到响应。
        dropped = _PipeTransport(drop_first=True, answer_after=0.05)
        result = _CDP(dropped).call_startup(
            "Browser.getVersion",
            timeout=2.0,
            hard_timeout=2.0,
            resend_interval=0.1,
            tick_interval=0.02,
            on_tick=lambda: False,
        )
        self.assertEqual(result, {"product": "Chrome/test"})
        self.assertGreaterEqual(len(dropped.sent), 2)
        self.assertEqual({item["id"] for item in dropped.sent}, {dropped.sent[0]["id"]})

        # 迟到的响应：期间发生同 id 重发，但响应仍按原 id 命中，绝不换新 id。
        late = _PipeTransport(drop_first=False, answer_after=0.25)
        result = _CDP(late).call_startup(
            "Browser.getVersion",
            timeout=2.0,
            hard_timeout=2.0,
            resend_interval=0.1,
            tick_interval=0.02,
            on_tick=lambda: False,
        )
        self.assertEqual(result, {"product": "Chrome/test"})
        self.assertGreaterEqual(len(late.sent), 2)
        self.assertEqual({item["id"] for item in late.sent}, {late.sent[0]["id"]})

    def test_startup_wait_extends_quiet_deadline_only_while_progressing(self) -> None:
        """安静超时到期前，只有观察到启动进展才延长；无进展立即失败。"""
        from tools._browser_cdp import _CDP
        from tools._browser_policy import _BrowserError

        class _SlowPipeTransport:
            def __init__(self, answer_after: float) -> None:
                self.answer_after = answer_after
                self.started: float | None = None
                self.sent = 0

            def send(self, payload: dict[str, Any]) -> None:
                del payload
                self.sent += 1
                if self.started is None:
                    self.started = time.monotonic()

            def recv(self, timeout: float) -> dict[str, Any] | None:
                deadline = time.monotonic() + timeout
                while True:
                    now = time.monotonic()
                    if self.started is not None and now - self.started >= self.answer_after:
                        return {"id": 1, "result": {"product": "Chrome/test"}}
                    if now >= deadline:
                        return None
                    time.sleep(min(0.01, max(0.0, deadline - now)))

        ticks = {"count": 0}

        def progress_tick() -> bool:
            ticks["count"] += 1
            return ticks["count"] % 2 == 0

        transport = _SlowPipeTransport(answer_after=0.7)
        began = time.monotonic()
        result = _CDP(transport).call_startup(
            "Browser.getVersion",
            timeout=0.25,
            hard_timeout=2.0,
            resend_interval=0.5,
            tick_interval=0.05,
            on_tick=progress_tick,
        )
        self.assertEqual(result, {"product": "Chrome/test"})
        self.assertGreaterEqual(time.monotonic() - began, 0.65)

        hung = _SlowPipeTransport(answer_after=5.0)
        began = time.monotonic()
        with self.assertRaises(_BrowserError) as caught:
            _CDP(hung).call_startup(
                "Browser.getVersion",
                timeout=0.25,
                hard_timeout=5.0,
                resend_interval=0.5,
                tick_interval=0.05,
                on_tick=lambda: False,
            )
        self.assertEqual(caught.exception.code, "timeout")
        self.assertLess(time.monotonic() - began, 1.5)

    def _diag_session(
        self,
        log_text: str,
        *,
        state: dict[str, Any] | None = None,
    ) -> tuple[Any, Any]:
        from tools import _browser_cdp, _browser_session

        class _Proc:
            pid = 4321

            def poll(self):
                return None

        class _Transport:
            def __init__(self) -> None:
                self.process = _Proc()
                self.sent: list[dict[str, Any]] = []

            def send(self, payload: dict[str, Any]) -> None:
                self.sent.append(dict(payload))

            def recv(self, timeout: float) -> None:
                time.sleep(timeout)
                return None

            def stats(self) -> dict[str, Any]:
                return {"stdout_bytes_read": 12, "stdout_frames_read": 0}

        root = Path(tempfile.mkdtemp(prefix="b11-diag-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        log_path = root / "chrome-stderr.log"
        body = log_text
        if state is not None:
            body += "cdp_pipe_proxy: " + json.dumps(state) + "\n"
        log_path.write_text(body, encoding="utf-8")
        profile = root / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "Local State").write_text("{}", encoding="utf-8")

        transport = _Transport()
        session = _browser_session._BrowserSession()
        session.transport = transport  # type: ignore[assignment]
        session.process = transport.process  # type: ignore[assignment]
        session.cdp = _browser_cdp._CDP(transport)  # type: ignore[arg-type]
        session._log_path = str(log_path)
        session.profile_dir = str(profile)
        return session, transport

    def test_wait_for_cdp_failure_reports_helper_chrome_stdout_and_log(self) -> None:
        from tools import _browser_session
        from tools._browser_policy import _BrowserError

        session, transport = self._diag_session(
            '{"event": "browser_tool_launch", "transport": "pipe"}\n'
            "cdp_pipe_proxy: spawned Chrome pid=5976\n",
            state={
                "event": "state",
                "helperPid": 4321,
                "chromePid": 5976,
                "chromeExitCode": None,
                "chromeExitSignal": None,
                "ready": True,
                "parentFramesIn": 2,
                "parentBytesIn": 90,
                "chromeFramesIn": 2,
                "chromeBytesIn": 90,
                "chromeFlushConfirmed": True,
                "chromeFramesOut": 0,
                "chromeBytesOut": 0,
                "parentFramesOut": 0,
                "parentBytesOut": 0,
            },
        )
        with patch.object(_browser_session, "CHROME_START_TIMEOUT", 0.3), patch.object(
            _browser_session, "CHROME_START_MAX_TIMEOUT", 0.6
        ), patch.object(
            _browser_session, "_CDP_STARTUP_PROBE_INTERVAL", 0.05
        ), patch.object(
            _browser_session, "_CDP_STARTUP_TICK_INTERVAL", 0.02
        ), patch.object(
            _browser_session, "_process_activity", return_value=None
        ):
            with self.assertRaises(_BrowserError) as caught:
                session._wait_for_cdp()
        exc = caught.exception
        self.assertEqual(exc.code, "browser_transport_unavailable")
        message = exc.message
        self.assertIn("Chrome 未在", message)
        self.assertIn("helper pid=4321", message)
        self.assertIn("Chrome pid=5976", message)
        self.assertIn("stdout", message)
        self.assertIn("12 字节", message)
        self.assertIn("探针", message)
        self.assertIn("stderr 尾部", message)
        self.assertIn("spawned Chrome pid=5976", message)
        self.assertGreaterEqual(len(transport.sent), 2)
        self.assertEqual(
            {item["id"] for item in transport.sent}, {transport.sent[0]["id"]}
        )

    def test_wait_for_cdp_fails_fast_when_chrome_exits(self) -> None:
        from tools import _browser_session
        from tools._browser_policy import _BrowserError

        session, _ = self._diag_session(
            "cdp_pipe_proxy: spawned Chrome pid=5976\n"
            "cdp_pipe_proxy: Chrome exited (code=3 signal=none)\n",
            state={
                "event": "state",
                "helperPid": 4321,
                "chromePid": 5976,
                "chromeExitCode": 3,
                "chromeExitSignal": None,
                "ready": True,
                "parentFramesIn": 1,
                "chromeFramesIn": 1,
                "chromeFlushConfirmed": True,
                "chromeFramesOut": 0,
                "chromeBytesOut": 0,
            },
        )
        began = time.monotonic()
        with patch.object(_browser_session, "CHROME_START_TIMEOUT", 5.0), patch.object(
            _browser_session, "CHROME_START_MAX_TIMEOUT", 10.0
        ), patch.object(
            _browser_session, "_CDP_STARTUP_PROBE_INTERVAL", 0.05
        ), patch.object(
            _browser_session, "_CDP_STARTUP_TICK_INTERVAL", 0.02
        ), patch.object(
            _browser_session, "_process_activity", return_value=None
        ):
            with self.assertRaises(_BrowserError) as caught:
                session._wait_for_cdp()
        self.assertLess(time.monotonic() - began, 1.5)
        exc = caught.exception
        self.assertEqual(exc.code, "chrome_unavailable")
        self.assertIn("Chrome 启动后立即退出", exc.message)
        self.assertIn("exit=3", exc.message)
        self.assertIn("Chrome pid=5976", exc.message)
        self.assertIn("stderr 尾部", exc.message)

    def test_wait_for_cdp_fails_fast_on_chrome_startup_refusal(self) -> None:
        """Chrome 明确报错拒绝管道时立即失败，不拖到启动超时/硬上限。"""
        from tools import _browser_session
        from tools._browser_policy import _BrowserError

        refusal = (
            "DevTools remote debugging requires a non-default data directory. "
            "Specify this using --user-data-dir."
        )
        session, _ = self._diag_session(
            "cdp_pipe_proxy: spawned Chrome pid=5976\n" + refusal + "\n",
            state={
                "event": "state",
                "helperPid": 4321,
                "chromePid": 5976,
                "chromeExitCode": None,
                "chromeExitSignal": None,
                "ready": True,
                "parentFramesIn": 1,
                "chromeFramesIn": 1,
                "chromeFlushConfirmed": True,
                "chromeFramesOut": 0,
                "chromeBytesOut": 0,
            },
        )
        began = time.monotonic()
        with patch.object(_browser_session, "CHROME_START_TIMEOUT", 5.0), patch.object(
            _browser_session, "CHROME_START_MAX_TIMEOUT", 10.0
        ), patch.object(
            _browser_session, "_CDP_STARTUP_PROBE_INTERVAL", 0.05
        ), patch.object(
            _browser_session, "_CDP_STARTUP_TICK_INTERVAL", 0.02
        ), patch.object(
            _browser_session, "_process_activity", return_value=None
        ):
            with self.assertRaises(_BrowserError) as caught:
                session._wait_for_cdp()
        self.assertLess(time.monotonic() - began, 1.5)
        exc = caught.exception
        self.assertEqual(exc.code, "browser_transport_unavailable")
        self.assertIn("Chrome 启动失败", exc.message)
        self.assertIn(refusal, exc.message)
        self.assertIn("Chrome pid=5976", exc.message)
        self.assertIn("stderr 尾部", exc.message)

    def test_helper_identity_check_queries_image_without_spawning_subprocess(self) -> None:
        """身份校验直接查询进程映像，不启动 tasklist（启动路径少一次子进程）。"""
        from tools import _browser_cdp

        class _Proc:
            pid = os.getpid()

            def poll(self):
                return None

        calls: list[Any] = []

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            calls.append(args)
            raise AssertionError("身份校验不应启动外部命令")

        with patch.object(_browser_cdp.subprocess, "run", side_effect=_forbid):
            self.assertFalse(
                _browser_cdp._helper_identity_mismatch(_Proc(), sys.executable)
            )
            self.assertTrue(
                _browser_cdp._helper_identity_mismatch(
                    _Proc(), "definitely-not-current-image.exe"
                )
            )
        self.assertEqual(calls, [])

    def test_helper_reports_structured_startup_diagnostics(self) -> None:
        """真实 helper 把 helper/Chrome pid、中继帧数与就绪状态写进日志。"""
        from tools import _browser_session

        status = b11_status()
        if not status["runnable"]:
            self.skipTest(f"{status['reason']}: {status['detail']}")
        session = _browser_session._BrowserSession()
        try:
            session.start()
            log_path = Path(session._log_path or "")
            log = log_path.read_text(encoding="utf-8", errors="replace")
            states = [
                json.loads(line.split("cdp_pipe_proxy: ", 1)[1])
                for line in log.splitlines()
                if line.startswith("cdp_pipe_proxy: {")
            ]
            self.assertTrue(states, log[-500:])
            latest = states[-1]
            self.assertEqual(latest.get("event"), "state")
            self.assertIsInstance(latest.get("helperPid"), int)
            self.assertIsInstance(latest.get("chromePid"), int)
            self.assertIs(latest.get("ready"), True)
            self.assertGreaterEqual(int(latest.get("parentFramesIn") or 0), 1)
            self.assertGreaterEqual(int(latest.get("chromeFramesIn") or 0), 1)
            self.assertGreaterEqual(int(latest.get("chromeFramesOut") or 0), 1)
            stats = session.transport.stats()
            self.assertGreater(stats["stdout_bytes_read"], 0)
            self.assertGreaterEqual(stats["stdout_frames_read"], 1)
        finally:
            session.stop()

    # -- 诊断：PATH 发现缺口 ----------------------------------------------
    def test_windows_chrome_discovery_path_fallback(self) -> None:
        """Windows ``_find_chrome`` 在标准安装目录缺失时必须回退 PATH。"""
        if not sys.platform.startswith("win"):
            self.skipTest("仅 Windows 探测 PATH 回退")
        gap = _path_fallback_gap()
        if not gap.get("probed"):
            self.skipTest("本机没有可用的 Chrome，跳过 PATH 回退探测")
        self.assertIsNotNone(gap["chromeOnPath"])
        self.assertIsNotNone(gap["foundByProduct"])
        self.assertFalse(gap["gap"])


# ---------------------------------------------------------------------------
# 诊断入口
# ---------------------------------------------------------------------------
def diagnose_manifest() -> dict[str, Any]:
    status = b11_status()
    return {
        "mode": "manifest",
        "status": status,
        "pathFallbackGap": _path_fallback_gap(),
    }


def _path_fallback_gap() -> dict[str, Any]:
    chrome = browser_tool._find_chrome()
    if not sys.platform.startswith("win") or not chrome:
        return {"probed": False}
    stripped = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432"}
        and key.upper() not in {"BROWSER_TOOL_CHROME", "CHROME_PATH"}
    }
    stripped["PATH"] = str(Path(chrome).parent) + os.pathsep + os.environ.get("PATH", "")
    with patch.dict(os.environ, stripped, clear=True):
        on_path = shutil.which("chrome") or shutil.which("chrome.exe")
        found = browser_tool._find_chrome()
    return {
        "probed": True,
        "chromeOnPath": on_path,
        "foundByProduct": found,
        "gap": bool(on_path and not found),
        "source": "browser_tool._find_chrome",
    }


def _redact(text: str, root: Path, profile: Path | None) -> str:
    redacted = text
    replacements: list[tuple[str, str]] = [(str(root), "<B11_SANDBOX>")]
    if profile is not None:
        replacements.append((str(profile), "<B11_PROFILE>"))
    real = _canonical_user_profile()
    if real:
        replacements.append((real, "<OS_PROFILE>"))
    for value, label in replacements:
        if not value:
            continue
        redacted = redacted.replace(value, label)
        escaped = json.dumps(value)[1:-1]
        if escaped != value:
            redacted = redacted.replace(escaped, label)
    return redacted


def diagnose_synthetic_userprofile() -> dict[str, Any]:
    """复现：USERPROFILE 指向合成 home 时 Chrome 158 拒绝私有管道 CDP。"""
    chrome = browser_tool._find_chrome()
    node = browser_tool._find_node()
    if chrome is None or node is None:
        return {"mode": "repro", "skipped": "chrome_missing_or_node_missing"}
    root = Path(tempfile.mkdtemp(prefix="b11-repro-"))
    dirs = _sandbox_dirs(root)
    synthetic_profile = str(dirs["home"])
    env = launch_env(root, minimal=True)
    env["USERPROFILE"] = synthetic_profile  # 故意制造启动器式改写
    server = browser_acceptance._QuietServer(
        ("127.0.0.1", 0), browser_acceptance._FixtureHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _, port = server.server_address[:2]
    origin = f"http://127.0.0.1:{port}"
    recorded: dict[str, Any] = {"profile": None, "helper_pid": None}
    real_mkdtemp = tempfile.mkdtemp
    original_timeout = browser_tool.CHROME_START_TIMEOUT
    original_remove = browser_tool._BrowserSession._remove_profile
    original_start = browser_tool._CDPTransport.__dict__["start"]
    previous_tempdir = tempfile.tempdir

    def _record_mkdtemp(prefix: str = "", *args: Any, **kwargs: Any) -> str:
        path = real_mkdtemp(prefix=prefix, *args, **kwargs)
        recorded["profile"] = path
        return path

    def _wrap_start(
        cls: Any,
        chrome_path: str,
        chrome_arguments: list[str],
        environment: dict[str, str],
        log_handle: Any,
    ) -> Any:
        transport = original_start.__func__(
            cls, chrome_path, chrome_arguments, environment, log_handle
        )
        recorded["helper_pid"] = transport.process.pid
        return transport

    def _keep_profile(self: Any) -> None:
        del self

    opened: dict[str, Any] | None = None
    launch_error: str | None = None
    profile_path: Path | None = None
    entries: list[str] = []
    log = ""
    devtools_active_port = False
    existed_before_cleanup = False
    try:
        browser_tool.CHROME_START_TIMEOUT = 8.0
        browser_tool._BrowserSession._remove_profile = _keep_profile
        tempfile.tempdir = str(dirs["temp"])
        with patch.dict(os.environ, env, clear=True):
            with patch.dict(os.environ, {browser_tool.ORIGINS_ENV: origin}):
                with patch.object(
                    browser_tool._CDPTransport, "start", classmethod(_wrap_start)
                ), patch.object(
                    browser_tool.tempfile, "mkdtemp", side_effect=_record_mkdtemp
                ):
                    try:
                        opened = browser_tool.browser_open(
                            {"url": f"{origin}/hello"}
                        )
                    except Exception as exc:  # noqa: BLE001 - 诊断要保留证据
                        launch_error = f"{type(exc).__name__}: {exc}"
        raw_profile = recorded["profile"]
        if raw_profile:
            profile_path = Path(raw_profile)
        if profile_path and profile_path.is_dir():
            existed_before_cleanup = True
            log_path = profile_path / "chrome-stderr.log"
            if log_path.is_file():
                log = log_path.read_text(encoding="utf-8", errors="replace")
            entries = sorted(os.listdir(profile_path))
            devtools_active_port = (profile_path / "DevToolsActivePort").exists()
    finally:
        tempfile.tempdir = previous_tempdir
        browser_tool._BrowserSession._remove_profile = original_remove
        browser_tool.CHROME_START_TIMEOUT = original_timeout
        browser_tool.shutdown_browser()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    argv: list[str] = []
    for line in log.splitlines():
        if not line.startswith("{"):
            continue
        with suppress(ValueError):
            event = json.loads(line)
            if event.get("event") == "browser_tool_launch":
                argv = list(event.get("args") or [])
    chrome_pid_match = re.search(r"cdp_pipe_proxy: spawned Chrome pid=(\d+)", log)
    helper_pid = recorded["helper_pid"]
    chrome_pid = int(chrome_pid_match.group(1)) if chrome_pid_match else None
    helper_exited = _wait_until(
        lambda: helper_pid is not None and not _pid_alive(helper_pid), 15
    )
    chrome_exited = _wait_until(
        lambda: chrome_pid is not None and not _pid_alive(chrome_pid), 15
    )
    message = "" if opened is None else opened.get("message", "")
    classification = classify_launch_failure(
        message,
        userprofile=synthetic_profile,
        os_userprofile=_canonical_user_profile(),
    )
    profile_cleaned = True
    if profile_path and profile_path.exists():
        shutil.rmtree(profile_path, ignore_errors=True)
        profile_cleaned = not profile_path.exists()
    shutil.rmtree(root, ignore_errors=True)
    return {
        "mode": "repro-synthetic-userprofile",
        "osUserProfile": _canonical_user_profile(),
        "syntheticUserProfile": _redact(synthetic_profile, root, profile_path),
        "userProfileMatchesOs": False,
        "openOk": None if opened is None else opened["ok"],
        "errorCode": None
        if opened is None
        else opened.get("data", {}).get("error_code"),
        "launchError": launch_error,
        "classification": classification,
        "messageTail": _redact(message[-700:], root, profile_path),
        "argv": [_redact(arg, root, profile_path) for arg in argv],
        "argvHasPipe": any("--remote-debugging-pipe" in arg for arg in argv),
        "argvHasDebugPort": any("--remote-debugging-port" in arg for arg in argv),
        "stderrTail": _redact(log[-1200:], root, profile_path),
        "profile": {
            "path": "<B11_PROFILE>" if profile_path else None,
            "existedBeforeCleanup": existed_before_cleanup,
            "entryCount": len(entries),
            "entriesSample": entries[:12],
            "devToolsActivePort": devtools_active_port,
        },
        "processes": {
            "helperPid": helper_pid,
            "chromePid": chrome_pid,
            "helperExited": helper_exited,
            "chromeExited": chrome_exited,
        },
        "profileCleanedUp": profile_cleaned,
    }


def _main(argv: list[str]) -> int:
    if "--manifest" in argv:
        print(json.dumps(diagnose_manifest(), ensure_ascii=False, indent=2))
        return 0
    if "--repro-synthetic-userprofile" in argv:
        print(
            json.dumps(
                diagnose_synthetic_userprofile(),
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
        return 0
    unittest.main(argv=[sys.argv[0], *argv], verbosity=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
