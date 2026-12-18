"""MCP 事件循环线程、SDK 动态导入与配置读取（由 :mod:`agent.mcp_bridge` re-export）。"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger("agent.mcp_bridge")



def _now_iso() -> str:
    """当前本地时间的 ISO8601 字符串（秒级），用于 last_error_at。"""
    return datetime.now().isoformat(timespec="seconds")


# 传输/会话已断开的异常类型名（SDK/anyio 的异常不一定可直接导入）。
_DISCONNECT_ERROR_NAMES = frozenset(
    {
        "BrokenResourceError",
        "ClosedResourceError",
        "EndOfStream",
        "BrokenPipeError",
        "ConnectionError",
        "EOFError",
    }
)


def _is_disconnect_error(exc: BaseException | None) -> bool:
    """异常是否表示传输/连接已断开（用于把 server 标成 degraded）。"""
    if exc is None:
        return False
    if isinstance(exc, (ConnectionError, EOFError, BrokenPipeError)):
        return True
    return type(exc).__name__ in _DISCONNECT_ERROR_NAMES


# ---------------------------------------------------------------------------
# 专用事件循环线程：把异步 SDK 与同步内核隔离开
# ---------------------------------------------------------------------------
class _EventLoopThread:
    """在独立线程里跑一个 asyncio 事件循环。

    之所以不用「在当前线程 ``asyncio.run``」：内核（LangGraph / REPL）是同步的，
    而调用方有可能已经身处一个运行中的事件循环线程，嵌套运行新循环会直接报错。
    独立线程 + 独立循环既不冲突，也便于统一管理子进程生命周期。
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    @property
    def running(self) -> bool:
        """事件循环线程是否已在运行。"""
        thread = self._thread
        return bool(thread is not None and thread.is_alive() and self._loop is not None)

    def start(self) -> None:
        """启动事件循环线程（幂等）。"""
        with self._lock:
            if self.running:
                return
            ready = threading.Event()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.close()
                    except Exception:  # pragma: no cover - 关闭失败无需处理
                        pass

            thread = threading.Thread(target=_runner, name="mcp-event-loop", daemon=True)
            thread.start()
            ready.wait(timeout=5)
            self._thread = thread

    def submit(self, coro: Any, timeout: float | None = None) -> Any:
        """把协程投递到事件循环线程并同步等待结果。

        参数：coro 为待执行的协程对象；timeout 为等待秒数。
        返回：协程的返回值；超时或协程抛异常时原样抛出。
        异常：事件循环未启动时抛 RuntimeError。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("MCP 事件循环未启动")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout)

    def stop(self) -> None:
        """停止事件循环线程（幂等）。"""
        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = None
            self._thread = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:  # pragma: no cover - 循环已关闭
                pass
        if thread is not None:
            thread.join(timeout=5)


_LOOP = _EventLoopThread()


def _mcp_sdk() -> Any:
    """返回 MCP SDK 顶层模块。

    动态导入：MCP SDK 是可选依赖，未安装时抛 ImportError，由调用方降级处理。
    模块名写成字面量，便于依赖声明与源码导入保持一致。

    返回：``mcp`` 模块对象。
    """
    return importlib.import_module("mcp")


def _mcp_stdio_module() -> Any:
    """返回 MCP SDK 的 stdio 传输模块（``mcp.client.stdio``）。"""
    return importlib.import_module("mcp.client.stdio")


def _mcp_http_module() -> Any:
    """返回 MCP SDK 的 Streamable HTTP 传输模块（``mcp.client.streamable_http``）。"""
    return importlib.import_module("mcp.client.streamable_http")


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------
def load_mcp_config(path: Path | None = None) -> dict[str, Any]:
    """读取 MCP 配置文件并做基本校验。

    参数：path 为配置文件路径，省略时用配置模块解析出的 ``<data_dir>/mcp.json``。
    返回：``{"servers": [{"name", "command"|"url", ...}, ...]}``；
          文件不存在 / 非法 / 没有可用 server 时返回空列表（只记日志，不抛异常）。
    """
    target = Path(path) if path is not None else config.mcp_config_file()
    if not target.is_file():
        return {"servers": []}
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("读取 MCP 配置失败（%s）：%s", target, exc)
        return {"servers": []}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        logger.warning("MCP 配置不是合法 JSON（%s）：%s", target, exc)
        return {"servers": []}
    if not isinstance(payload, dict):
        logger.warning("MCP 配置结构异常（应为 JSON 对象）：%s", target)
        return {"servers": []}
    servers = payload.get("servers")
    if not isinstance(servers, list):
        logger.warning("MCP 配置缺少 servers 数组：%s", target)
        return {"servers": []}

    valid: list[dict[str, Any]] = []
    for item in servers:
        if not isinstance(item, dict):
            logger.warning("忽略非法的 MCP server 条目：%r", item)
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            logger.warning("忽略缺少 name 的 MCP server 条目：%r", item)
            continue
        command = str(item.get("command") or "").strip()
        url = str(item.get("url") or "").strip()
        if not command and not url:
            logger.warning("MCP server %s 既没有 command 也没有 url，已跳过", name)
            continue
        valid.append(item)
    return {"servers": valid}

