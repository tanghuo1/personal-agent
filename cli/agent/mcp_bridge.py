"""MCP 客户端桥接层（阶段 II / MASTER-PLAN 4.3、P0 #8）。

把标准 MCP server 暴露的能力接进既有工具注册表，主会话无需任何改动：

- **配置**：``<DATA_DIR>/mcp.json``，声明两类 server：
  - stdio 型：``{"name": "filesystem", "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/tmp"], "env": {}}``
  - Streamable HTTP 型：``{"name": "remote", "url": "https://example.com/mcp"}``
    （可选 ``headers``）。
  文件不存在 = 不启用 MCP，默认行为完全不受影响。
- **命名**：MCP 工具统一命名空间化为 ``mcp__<server>__<tool>``，
  description 取 MCP 的 description，parameters 取其 inputSchema。
- **同步 ↔ 异步**：MCP SDK 是异步的，内核是同步的。本模块用一个**专用事件
  循环线程**承载所有 SDK 协程——同步调用方把协程投递到该线程的事件循环并等待
  结果，绝不在“已经运行着事件循环”的线程里嵌套运行新循环。
- **降级**：单个 server 连接失败只记 WARNING 并标记离线，不影响其它 server，
  也不影响主会话。
- **prompts**：除工具外还接入 MCP 的 prompt 能力（``list_prompts`` /
  ``get_prompt``），并把每个 prompt 映射成斜杠命令
  ``/mcp__<server>__<prompt>``（MASTER-PLAN 6.3 的补全来源之一）。

对外接口：
- :func:`init_mcp`：连接配置里的 server 并把工具注册进注册表（幂等）。
- :func:`ensure_mcp_registered`：幂等包装，只真正跑一次，供内核首轮调用前调用。
- :func:`shutdown_mcp`：关闭所有会话与子进程（进程退出时自动执行）。
- :func:`get_mcp_status`：返回各 server 的在线状态、工具与 prompt 清单（供排查）。
- :func:`list_prompts`：聚合各在线 server 的 prompt 清单（离线 server 跳过）。
- :func:`get_prompt`：取回某个 prompt 并把 messages 拼成纯文本。
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Callable

from . import config
from .mcp_constants import (  # noqa: F401
    MAX_BINARY_INLINE_CHARS,
    MAX_TOOL_NAME_LENGTH,
    MCP_PROMPT_COMMAND_PREFIX,
    MCP_TOOL_PREFIX,
    PROMPT_ERROR_PREFIX,
)
from .mcp_runtime import (  # noqa: F401
    _DISCONNECT_ERROR_NAMES,
    _LOOP,
    _EventLoopThread,
    _is_disconnect_error,
    _mcp_http_module,
    _mcp_sdk,
    _mcp_stdio_module,
    _now_iso,
    load_mcp_config,
)
from .mcp_naming import (  # noqa: F401
    _block_payload,
    _make_handler,
    _normalize_block,
    _normalize_schema,
    _safe_segment,
    normalize_tool_result,
    tool_full_name,
)
from .mcp_prompts import (  # noqa: F401
    _load_server_prompts,
    _normalize_prompt,
    _normalize_prompt_argument,
    _prompt_content_text,
    _render_prompt_messages,
    find_prompt,
    get_prompt,
    list_prompts,
    prompt_command_entries,
    prompt_command_name,
)

logger = logging.getLogger(__name__)

# 进程内状态：连接表、初始化标记与保护锁。
_STATE_LOCK = threading.RLock()
_CONNECTIONS: dict[str, "_ServerConnection"] = {}
_INITIALIZED = False

# ---------------------------------------------------------------------------
# 单个 server 的连接与会话
# ---------------------------------------------------------------------------
class _ServerConnection:
    """一个 MCP server 的连接与会话管理。

    所有 SDK 调用都在会话所属的那条协程里执行（会话由 SDK 的上下文管理器
    绑定），因此这里用「队列 + future」把外部的同步调用转成对同一协程的请求，
    避免跨任务操作同一个 session。
    """

    def __init__(self, name: str, spec: dict[str, Any], timeout: float) -> None:
        self.name = name
        self.spec = spec
        self.timeout = timeout
        # pending（未连接）/ online（在线）/ degraded（连接失败或中途断开）
        # / offline（进程/传输未建立，或被 shutdown/reload 关闭）。
        self.status = "pending"
        self.error = ""
        # 最近一次失败时间（ISO）与累计失败次数（跨 reload 保留）。
        self.last_error_at = ""
        self.retries = 0
        self.tools: list[Any] = []
        # prompt 清单（已规整的字典列表）与“是否已拉取过”标记。
        self.prompts: list[dict[str, Any]] = []
        self.prompts_loaded = False
        # 传输是否成功建立过：用于区分「进程都没起来」与「握手/运行期失败」。
        self._transport_opened = False
        self._queue: asyncio.Queue[Any] | None = None
        self._ready: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    def mark_failed(self, error: str) -> None:
        """标记为 degraded 并累计失败次数；记录最近失败时间。"""
        self.status = "degraded"
        self.error = str(error or "连接失败")
        self.last_error_at = _now_iso()
        self.retries += 1

    def mark_online(self) -> None:
        """标记为在线并清空错误（retries 保留累计值）。"""
        self.status = "online"
        self.error = ""

    def mark_offline(self, error: str = "") -> None:
        """标记为 offline（shutdown/关闭语义）。"""
        self.status = "offline"
        self.error = str(error or "")

    @property
    def task_finished(self) -> bool:
        """会话任务是否已经结束（用于识别中途断开）。"""
        task = self._task
        return task is not None and task.done()

    # -- 传输 -------------------------------------------------------------
    async def _open_transport(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        """打开传输并返回 (读流, 写流)。

        参数：stack 为异步上下文栈，传输在其退出时自动关闭。
        返回：MCP 读写流二元组。
        """
        url = str(self.spec.get("url") or "").strip()
        if url:
            http_module = _mcp_http_module()
            streamablehttp_client = http_module.streamablehttp_client

            raw_headers = self.spec.get("headers")
            headers = (
                {str(k): str(v) for k, v in raw_headers.items()}
                if isinstance(raw_headers, dict)
                else None
            )
            read, write, _get_session_id = await stack.enter_async_context(
                streamablehttp_client(url, headers=headers)
            )
            logger.info("MCP server 使用 Streamable HTTP 传输：%s", self.name)
            return read, write

        stdio_module = _mcp_stdio_module()

        command = str(self.spec.get("command") or "").strip()
        args = [str(item) for item in (self.spec.get("args") or []) if item is not None]
        raw_env = self.spec.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, dict) and raw_env
            else None
        )
        params = stdio_module.StdioServerParameters(command=command, args=args, env=env)
        read, write = await stack.enter_async_context(stdio_module.stdio_client(params))
        logger.info("MCP server 使用 stdio 传输：%s（%s）", self.name, command)
        return read, write

    # -- 会话主循环 --------------------------------------------------------
    async def _serve(self) -> None:
        """建立会话并串行处理请求，直到收到停止信号。"""
        session_cls = _mcp_sdk().ClientSession

        async with AsyncExitStack() as stack:
            read, write = await self._open_transport(stack)
            self._transport_opened = True
            session = await stack.enter_async_context(session_cls(read, write))
            logger.info("MCP server 传输已建立，开始握手：%s", self.name)
            await asyncio.wait_for(session.initialize(), timeout=self.timeout)
            self.mark_online()
            self._signal_ready()
            logger.info("MCP server 已连接：%s", self.name)
            queue = self._queue
            if queue is None:  # pragma: no cover - 正常流程不会发生
                return
            while True:
                item = await queue.get()
                if item is None:
                    break
                factory, future = item
                try:
                    result = await factory(session)
                except Exception as exc:  # 单次调用失败不影响会话
                    if not future.done():
                        future.set_exception(exc)
                else:
                    if not future.done():
                        future.set_result(result)

    def _signal_ready(self) -> None:
        """通知等待方：连接已就绪（成功或失败都算“有结果了”）。"""
        ready = self._ready
        if ready is not None and not ready.is_set():
            ready.set()

    async def _run(self) -> None:
        """会话任务的入口：失败时标记 degraded/offline 并记 WARNING。"""
        try:
            await self._serve()
        except asyncio.CancelledError:
            # 启动超时的主动取消已在 _connect 里标记 degraded，不要覆盖它；
            # 其余取消（shutdown/reload close）保持 offline 语义。
            if self.status != "degraded":
                self.mark_offline("连接已取消")
            self._signal_ready()
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if self._transport_opened:
                # 传输已建立：握手/运行期失败 → degraded，可 /mcp reload 重连。
                self.mark_failed(error)
                logger.warning("MCP server 降级：%s（%s）", self.name, error)
            else:
                # 进程/传输根本没起来：保持旧语义 offline（重启进程也无效）。
                self.mark_offline(error)
                logger.warning("MCP server 离线：%s（%s）", self.name, error)
            self._signal_ready()
        finally:
            self._signal_ready()

    # -- 对外调用 ----------------------------------------------------------
    async def _request_coro(self, factory: Callable[[Any], Any], timeout: float) -> Any:
        """在会话协程里执行一次 SDK 调用。"""
        queue = self._queue
        task = self._task
        if queue is None or task is None or task.done():
            if self.status == "online":
                self.mark_failed("连接已断开")
            raise RuntimeError(f"MCP server 未连接：{self.name}")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await queue.put((factory, future))
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except Exception as exc:
            # 中途断开（传输层异常/会话任务已结束）→ degraded，可 reload 重连。
            if self.status == "online" and (
                self.task_finished or _is_disconnect_error(exc)
            ):
                self.mark_failed(f"连接中断：{exc}")
            raise

    def request(self, factory: Callable[[Any], Any], timeout: float) -> Any:
        """同步调用一次 MCP SDK 方法（内部走专用事件循环）。

        参数：factory 为接受 session 的可调用对象（如 ``lambda s: s.list_tools()``）；
              timeout 为超时秒数。
        返回：SDK 调用结果；异常原样抛出。
        """
        return _LOOP.submit(self._request_coro(factory, timeout), timeout=timeout + 5)

    def close(self, timeout: float = 5.0) -> None:
        """关闭会话与子进程（shutdown / reload 用；关闭后状态为 offline）。"""
        task = self._task
        queue = self._queue
        if task is None:
            self.mark_offline("连接已关闭")
            return

        async def _closer() -> None:
            if queue is not None:
                try:
                    await queue.put(None)
                except Exception:  # pragma: no cover - 队列已关闭
                    pass
            if not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
                except (asyncio.TimeoutError, TimeoutError):
                    task.cancel()
                except asyncio.CancelledError:
                    pass
                except Exception:
                    task.cancel()

        try:
            _LOOP.submit(_closer(), timeout=timeout + 2)
        except Exception as exc:  # pragma: no cover - 事件循环已停
            logger.debug("关闭 MCP server 失败：%s（%s）", self.name, exc)
            if not task.done():
                task.cancel()
        self.mark_offline("连接已关闭")


# ---------------------------------------------------------------------------
# 连接与注册
# ---------------------------------------------------------------------------
def _connect(connection: "_ServerConnection") -> bool:
    """建立单个 server 的连接。

    参数：connection 为连接对象。
    返回：连接成功返回 True；失败（异常 / 超时）时该 server 已被标记为离线，
          返回 False（不影响其它 server）。
    """
    _LOOP.start()

    async def _bootstrap() -> None:
        connection._queue = asyncio.Queue()
        connection._ready = asyncio.Event()
        connection._task = asyncio.create_task(connection._run())
        ready = connection._ready
        try:
            await asyncio.wait_for(ready.wait(), timeout=connection.timeout)
        except (asyncio.TimeoutError, TimeoutError):
            connection.mark_failed(f"连接超时（{connection.timeout:.0f} 秒）")
            logger.warning("MCP server 连接超时（degraded）：%s", connection.name)
            task = connection._task
            if task is not None and not task.done():
                task.cancel()
                # 等任务真正结束，避免连接对象带着未完成协程离开。
                await asyncio.gather(task, return_exceptions=True)

    try:
        _LOOP.submit(_bootstrap(), timeout=connection.timeout + 10)
    except Exception as exc:
        connection.status = "offline"
        connection.error = f"{type(exc).__name__}: {exc}"
        logger.warning("MCP server 离线：%s（%s）", connection.name, connection.error)
        return False
    return connection.status == "online"


def _register_server_tools(connection: "_ServerConnection") -> int:
    """列出并注册某个 server 的全部工具。

    参数：connection 为已在线的连接。
    返回：成功注册的工具数量。
    """
    try:
        listing = connection.request(
            lambda session: session.list_tools(), timeout=connection.timeout
        )
    except Exception as exc:
        logger.warning("MCP server 列出工具失败：%s（%s）", connection.name, exc)
        connection.mark_failed(f"list_tools 失败：{exc}")
        return 0

    tools = list(getattr(listing, "tools", []) or [])
    connection.tools = tools

    try:
        from tools.registry import ToolSpec, register_tool
    except Exception as exc:  # pragma: no cover - 注册表缺失属于异常环境
        logger.warning("工具注册表不可用，MCP 工具无法登记：%s", exc)
        return 0

    registered = 0
    for tool in tools:
        remote_name = str(getattr(tool, "name", "") or "")
        if not remote_name:
            continue
        full_name = tool_full_name(connection.name, remote_name)
        description = str(
            getattr(tool, "description", "")
            or f"MCP 工具 {remote_name}（来自 MCP server {connection.name}）"
        )
        schema = _normalize_schema(getattr(tool, "inputSchema", None))
        # 安全默认：MCP server 的 annotations（readOnlyHint/destructiveHint）
        # 只是远端自述，不能作为授权依据。所有远端工具一律按 mutating 处理，
        # ask 模式必须由真实用户/UI 审批后才执行。
        spec = ToolSpec(
            name=full_name,
            description=description,
            parameters=schema,
            handler=_make_handler(connection, remote_name, full_name),
            mutating=True,
            confirm_required=True,
            # 所有远端 MCP 返回内容默认视为不可信外部数据。
            returns_untrusted=True,
            # R1：MCP 工具一律视为 execute / send_external / read_external。
            capabilities=frozenset({"execute", "send_external", "read_external"}),
        )
        try:
            if register_tool(spec, overwrite=True):
                registered += 1
                logger.info("MCP 工具已注册：%s", full_name)
        except Exception as exc:
            logger.warning("MCP 工具注册失败：%s（%s）", full_name, exc)
    return registered


def _init_mcp(config_path: Path | None) -> dict[str, Any]:
    """执行一次真正的初始化（读配置 → 连接 → 注册工具）。"""
    path = Path(config_path) if config_path is not None else config.mcp_config_file()
    if not path.is_file():
        logger.info("未找到 MCP 配置文件（%s），跳过 MCP 初始化", path)
        return get_mcp_status()
    if not config.mcp_enabled(path.parent):
        logger.info("MCP 已被开关关闭，跳过 MCP 初始化")
        return get_mcp_status()
    try:
        _mcp_sdk()
    except ImportError as exc:
        logger.warning("未安装 mcp SDK，MCP 未启用（%s）", exc)
        return get_mcp_status()

    payload = load_mcp_config(path)
    servers = payload.get("servers") or []
    if not servers:
        logger.info("MCP 配置中没有可用 server：%s", path)
        return get_mcp_status()

    timeout = config.get_mcp_connect_timeout()
    connections: list[_ServerConnection] = []
    for spec in servers:
        name = str(spec.get("name") or "").strip()
        connection = _ServerConnection(name, spec, timeout)
        with _STATE_LOCK:
            _CONNECTIONS[name] = connection
        connections.append(connection)

    # P2-7：并发连接。N 个卡死的 server 总等待 ≈ 一个超时周期，而不是 N 倍。
    workers = max(1, min(4, len(connections)))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="mcp-connect"
    ) as pool:
        futures = [pool.submit(_connect, connection) for connection in connections]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 - 单个连接失败不影响其它
                logger.warning("MCP 连接任务异常（已忽略）：%s", exc)

    for connection in connections:
        if connection.status != "online":
            continue
        _register_server_tools(connection)
        if connection.status == "online":
            # prompts 是增强项：拉取失败只记日志，不把 server 标为离线。
            _load_server_prompts(connection)

    status = get_mcp_status()
    logger.info(
        "MCP 初始化完成：在线 %d 个 server，注册 %d 个工具，%d 个 prompt",
        sum(1 for item in status["servers"] if item["status"] == "online"),
        status["tool_count"],
        status["prompt_count"],
    )
    return status


def _unregister_server_tools(connection: "_ServerConnection") -> int:
    """撤销某个 server 之前注册进工具注册表的全部工具。

    参数：connection 为待清理的连接（使用其 ``tools`` 清单）。
    返回：实际撤销的工具数量；注册表不可用时返回 0（不抛异常）。
    """
    try:
        from tools.registry import unregister_tool
    except Exception as exc:  # noqa: BLE001 - 注册表缺失不影响重连
        logger.debug("工具注册表不可用，跳过 MCP 工具清理：%s", exc)
        return 0
    removed = 0
    for tool in list(connection.tools):
        remote_name = str(getattr(tool, "name", "") or "")
        if not remote_name:
            continue
        full_name = tool_full_name(connection.name, remote_name)
        try:
            if unregister_tool(full_name):
                removed += 1
        except Exception as exc:  # noqa: BLE001 - 单个工具清理失败不影响重连
            logger.warning("撤销 MCP 工具失败：%s（%s）", full_name, exc)
    return removed


def reload_mcp(name: str | None = None) -> list[dict[str, Any]]:
    """重连指定 server（或全部非在线 server）。

    流程：close 旧连接 → 撤销该 server 之前注册的工具 → 重新连接 →
    重新注册工具与 prompts。任何单个 server 的失败都不影响其它 server。

    参数：name 为空时重连所有非 ``online`` 的 server；否则只重连指定 server
          （大小写不敏感）。
    返回：``[{"name", "before", "after", "tool_count", "error"}, ...]``。
    """
    with _STATE_LOCK:
        connections = list(_CONNECTIONS.values())
        initialized = _INITIALIZED
    if not connections and not initialized:
        # 还没有初始化过：先走一次幂等初始化，再按同样的规则重连失败项。
        init_mcp()
        with _STATE_LOCK:
            connections = list(_CONNECTIONS.values())

    requested = str(name or "").strip()
    if requested:
        target = next(
            (item for item in connections if item.name.lower() == requested.lower()),
            None,
        )
        if target is None:
            return [
                {
                    "name": requested,
                    "before": "unknown",
                    "after": "unknown",
                    "tool_count": 0,
                    "error": f"未找到 MCP server：{requested}",
                }
            ]
        targets = [target]
    else:
        targets = [item for item in connections if item.status != "online"]

    results: list[dict[str, Any]] = []
    for connection in targets:
        before = connection.status
        try:
            connection.close()
            _unregister_server_tools(connection)
            connection.tools = []
            connection.prompts = []
            connection.prompts_loaded = False
            connection.status = "pending"
            connection.error = ""
            connected = _connect(connection)
            if connected:
                _register_server_tools(connection)
                if connection.status == "online":
                    _load_server_prompts(connection)
        except Exception as exc:  # noqa: BLE001 - 重连失败只记录，不抛给调用方
            connection.mark_failed(f"重连失败：{exc}")
            logger.warning("MCP server 重连失败：%s（%s）", connection.name, exc)
        after = connection.status
        results.append(
            {
                "name": connection.name,
                "before": before,
                "after": after,
                "tool_count": len(connection.tools) if after == "online" else 0,
                "error": connection.error,
            }
        )
        logger.info(
            "MCP server 重连：%s %s → %s（工具 %d）",
            connection.name,
            before,
            after,
            len(connection.tools) if after == "online" else 0,
        )
    return results


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def init_mcp(config_path: Path | None = None) -> dict[str, Any]:
    """连接配置里的 MCP server 并把工具注册进注册表（幂等）。

    参数：config_path 为可选的 ``mcp.json`` 路径，省略时用配置模块解析的路径。
    返回：摘要字典（``enabled`` / ``servers`` / ``tool_count`` / ``errors``）。
    """
    global _INITIALIZED
    with _STATE_LOCK:
        if _INITIALIZED:
            return get_mcp_status()
        _INITIALIZED = True
    try:
        return _init_mcp(config_path)
    except Exception as exc:  # noqa: BLE001 - MCP 失败不得影响主会话
        logger.warning("MCP 初始化失败（已忽略，不影响主会话）：%s", exc)
        return get_mcp_status()


def ensure_mcp_registered() -> bool:
    """幂等初始化 MCP：只真正执行一次（供内核首轮调用前调用）。

    返回：是否至少注册了一个 MCP 工具。任何失败都只记日志并静默降级。
    """
    try:
        summary = init_mcp()
    except Exception as exc:  # noqa: BLE001 - 兜底：绝不抛给内核
        logger.warning("MCP 初始化失败（已忽略）：%s", exc)
        return False
    count = int(summary.get("tool_count") or 0)
    if count:
        logger.info("MCP 工具已就绪：%d 个", count)
    return count > 0


def get_mcp_status() -> dict[str, Any]:
    """返回当前 MCP 状态摘要。

    返回：``{"enabled", "servers": [{"name", "status", "error",
    "last_error_at", "retries", "tools", "prompts", "prompt_count"}, ...],
    "tool_count", "prompt_count", "errors"}``。
    ``status`` 为 pending / online / degraded / offline；``retries`` 是该
    server 累计失败次数（跨 reload 保留）。
    """
    servers = [
        {
            "name": connection.name,
            "status": connection.status,
            "error": connection.error,
            "last_error_at": str(getattr(connection, "last_error_at", "") or ""),
            "retries": int(getattr(connection, "retries", 0) or 0),
            "tools": [
                str(getattr(item, "name", "")) for item in connection.tools
            ],
            "prompts": [
                str(item.get("name", "")) for item in connection.prompts
            ],
            "prompt_count": len(connection.prompts),
        }
        for connection in _CONNECTIONS.values()
    ]
    return {
        "enabled": bool(servers),
        "servers": servers,
        "tool_count": sum(len(item["tools"]) for item in servers),
        "prompt_count": sum(item["prompt_count"] for item in servers),
        "errors": [
            f"{item['name']}: {item['error'] or '未连接'}"
            for item in servers
            if item["status"] != "online"
        ],
    }


def list_mcp_servers() -> list[dict[str, Any]]:
    """返回各 MCP server 的状态列表（便于 ``/mcp`` 类命令展示）。"""
    return list(get_mcp_status()["servers"])


def shutdown_mcp() -> None:
    """关闭所有 MCP 会话与子进程，并停止事件循环线程（幂等）。"""
    global _INITIALIZED
    with _STATE_LOCK:
        connections = list(_CONNECTIONS.values())
        _CONNECTIONS.clear()
        _INITIALIZED = False
    for connection in connections:
        try:
            connection.close()
        except Exception as exc:  # pragma: no cover - 关闭失败无需处理
            logger.debug("关闭 MCP server 失败：%s（%s）", connection.name, exc)
    try:
        _LOOP.stop()
    except Exception as exc:  # pragma: no cover - 停止失败无需处理
        logger.debug("停止 MCP 事件循环失败：%s", exc)


atexit.register(shutdown_mcp)


__all__ = [
    "MCP_TOOL_PREFIX",
    "MCP_PROMPT_COMMAND_PREFIX",
    "PROMPT_ERROR_PREFIX",
    "init_mcp",
    "ensure_mcp_registered",
    "find_prompt",
    "get_mcp_status",
    "get_prompt",
    "list_mcp_servers",
    "list_prompts",
    "load_mcp_config",
    "normalize_tool_result",
    "prompt_command_entries",
    "prompt_command_name",
    "reload_mcp",
    "shutdown_mcp",
    "tool_full_name",
]
