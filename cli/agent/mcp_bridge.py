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
import importlib
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import config

logger = logging.getLogger(__name__)

# MCP 工具命名空间前缀。
MCP_TOOL_PREFIX = "mcp__"
# MCP prompt 的斜杠命令前缀（``/mcp__<server>__<prompt>``）。
MCP_PROMPT_COMMAND_PREFIX = "mcp__"
# get_prompt 失败时的错误前缀：调用方据此把返回值识别为“错误”而不是正文。
PROMPT_ERROR_PREFIX = "MCP prompt 调用失败"
# OpenAI function calling 的工具名长度上限。
MAX_TOOL_NAME_LENGTH = 64
# 二进制内容块（图片/音频）内联到结果里的最大字符数，避免撑爆上下文。
MAX_BINARY_INLINE_CHARS = 2000

# 进程内状态：连接表、初始化标记与保护锁。
_STATE_LOCK = threading.RLock()
_CONNECTIONS: dict[str, "_ServerConnection"] = {}
_INITIALIZED = False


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
# 工具命名与结果规范化
# ---------------------------------------------------------------------------
def _safe_segment(raw: str) -> str:
    """把任意名字规整成 OpenAI function 名允许的字符集。"""
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "_", str(raw or "")).strip("_")
    return cleaned or "unnamed"


def tool_full_name(server_name: str, tool_name: str) -> str:
    """生成 MCP 工具的注册名：``mcp__<server>__<tool>``。

    参数：server_name 为 server 名，tool_name 为 MCP 侧工具名。
    返回：符合 OpenAI function 名约束的注册名（长度不超过 64）。
    """
    server = _safe_segment(server_name)
    tool = _safe_segment(tool_name)
    prefix_len = len(MCP_TOOL_PREFIX) + len(server) + 2
    budget = MAX_TOOL_NAME_LENGTH - prefix_len
    if budget < 1:
        server = server[: max(1, MAX_TOOL_NAME_LENGTH - len(MCP_TOOL_PREFIX) - 3)]
        budget = max(1, MAX_TOOL_NAME_LENGTH - len(MCP_TOOL_PREFIX) - len(server) - 2)
    return f"{MCP_TOOL_PREFIX}{server}__{tool[:budget]}"


def _normalize_schema(schema: Any) -> dict[str, Any]:
    """把 MCP 的 inputSchema 规整成工具注册表要求的 object schema。"""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    normalized.setdefault("type", "object")
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    return normalized


def _block_payload(block: Any) -> dict[str, Any]:
    """把内容块转成可 JSON 序列化的字典。"""
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        try:
            payload = dump(mode="json")
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return payload
    return {}


def _normalize_block(block: Any) -> dict[str, Any]:
    """把一个 MCP 内容块规整成 ``{"type", ...}`` 形式。"""
    block_type = str(getattr(block, "type", "text") or "text")
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return {"type": block_type, "text": text}
    payload = _block_payload(block)
    if block_type in {"image", "audio"}:
        raw = str(payload.get("data") or "")
        return {
            "type": block_type,
            "mimeType": str(payload.get("mimeType") or getattr(block, "mimeType", "") or ""),
            "data": raw[:MAX_BINARY_INLINE_CHARS],
            "truncated": len(raw) > MAX_BINARY_INLINE_CHARS,
        }
    return {"type": block_type, "data": payload}


def normalize_tool_result(result: Any, display_name: str) -> dict[str, Any]:
    """把 MCP 的调用结果规范成 ``{"ok", "data", "message"}``。

    参数：result 为 SDK 的 ``CallToolResult``；display_name 为注册名（用于提示）。
    返回：统一结构的结果字典；``data.content`` 为规整后的内容块列表。
    """
    blocks = list(getattr(result, "content", []) or [])
    content = [_normalize_block(block) for block in blocks]
    data: dict[str, Any] = {"content": content}
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        data["structured"] = structured
    is_error = bool(getattr(result, "isError", False))
    text = "\n".join(
        str(item.get("text") or "")
        for item in content
        if item.get("type") == "text" and item.get("text")
    )
    if is_error:
        # 远端已处理调用并返回 isError：它可能执行了一部分副作用。MCP 工具
        # 一律按 mutating 注册，因此必须标 unknown 且禁止整轮重试重放。
        data["error_code"] = "mcp_error"
        data["retryable"] = False
        data["side_effect_state"] = "unknown"
        message = f"{display_name} 返回错误"
        if text:
            message = f"{message}：{text[:500]}"
        return {"ok": False, "data": data, "message": message}
    return {"ok": True, "data": data, "message": f"{display_name} 执行成功"}


def _make_handler(
    connection: "_ServerConnection", tool_name: str, display_name: str
) -> Callable[[dict], dict]:
    """生成 MCP 工具的 handler：调用 SDK 并规范结果。"""

    def handler(params: dict) -> dict:
        arguments = params if isinstance(params, dict) else {}
        timeout = config.get_mcp_call_timeout()
        try:
            result = connection.request(
                lambda session: session.call_tool(tool_name, dict(arguments)),
                timeout=timeout,
            )
        except Exception as exc:
            # 远端调用可能已在 server 上执行（超时/传输中断）或状态未知：
            # 一律标 unknown 且 retryable=False，避免整轮重试重放副作用。
            # MCP 工具默认按 mutating 处理，不依据 server 自述的只读标注。
            error_code = (
                "mcp_timeout" if isinstance(exc, TimeoutError) else "mcp_transport_error"
            )
            logger.warning(
                "MCP 工具调用失败：%s（%s，%s）", display_name, error_code, exc
            )
            return {
                "ok": False,
                "data": {
                    "error_code": error_code,
                    "retryable": False,
                    "side_effect_state": "unknown",
                },
                "message": f"MCP 工具 {display_name} 调用失败：{exc}",
            }
        return normalize_tool_result(result, display_name)

    return handler


# ---------------------------------------------------------------------------
# MCP prompts（MASTER-PLAN 4.3：list_prompts / get_prompt）
# ---------------------------------------------------------------------------
def _normalize_prompt_argument(argument: Any) -> dict[str, Any]:
    """把一个 MCP prompt 参数规整成 ``{"name", "description", "required"}``。

    参数：argument 为 SDK 的 ``PromptArgument`` 或等价的字典。
    返回：规整后的参数字典（缺名字时名字为空串）。
    """
    name = getattr(argument, "name", None)
    description = getattr(argument, "description", None)
    required = getattr(argument, "required", None)
    if isinstance(argument, dict):
        name = argument.get("name") if name is None else name
        description = argument.get("description") if description is None else description
        required = argument.get("required") if required is None else required
    return {
        "name": str(name or "").strip(),
        "description": str(description or "").strip(),
        "required": bool(required),
    }


def _normalize_prompt(prompt: Any, server_name: str) -> dict[str, Any] | None:
    """把 MCP 的 prompt 条目规整成统一字典。

    参数：prompt 为 SDK 的 ``Prompt``（或等价字典）；server_name 为所属 server。
    返回：``{"server", "name", "title", "description", "arguments"}``；
          条目缺少名字时返回 ``None``（丢弃）。
    """
    name = getattr(prompt, "name", None)
    title = getattr(prompt, "title", None)
    description = getattr(prompt, "description", None)
    raw_arguments = getattr(prompt, "arguments", None)
    if isinstance(prompt, dict):
        name = prompt.get("name") if name is None else name
        title = prompt.get("title") if title is None else title
        description = prompt.get("description") if description is None else description
        raw_arguments = prompt.get("arguments") if raw_arguments is None else raw_arguments
    prompt_name = str(name or "").strip()
    if not prompt_name:
        return None
    arguments = [
        _normalize_prompt_argument(item) for item in (raw_arguments or [])
    ]
    return {
        "server": str(server_name),
        "name": prompt_name,
        "title": str(title or "").strip(),
        "description": str(description or "").strip(),
        "arguments": arguments,
    }


def prompt_command_name(server_name: Any, prompt_name: Any) -> str:
    """生成 prompt 的斜杠命令名：``mcp__<server>__<prompt>``。

    参数：server_name 为 server 名，prompt_name 为 MCP 侧的 prompt 名。
    返回：命令名（不带前导斜杠；非法字符按工具命名规则清洗）。
    """
    server = _safe_segment(server_name)
    prompt = _safe_segment(prompt_name)
    return f"{MCP_PROMPT_COMMAND_PREFIX}{server}__{prompt}"


def _load_server_prompts(connection: "_ServerConnection") -> list[dict[str, Any]]:
    """拉取并缓存某个 server 的 prompt 清单。

    server 未实现 prompts 能力（老版本 SDK / 纯工具型 server）时按空清单处理，
    **不会**把 server 标为离线——工具能力才是 MCP 的必需项，prompts 是增强项。

    参数：connection 为已在线的连接。
    返回：规整后的 prompt 字典列表（同时写入 ``connection.prompts``）。
    """
    try:
        listing = connection.request(
            lambda session: session.list_prompts(), timeout=connection.timeout
        )
    except Exception as exc:  # noqa: BLE001 - 不支持 prompts 的 server 按空处理
        logger.debug(
            "MCP server 列出 prompts 失败（按空清单处理）：%s（%s）",
            connection.name,
            exc,
        )
        connection.prompts = []
        connection.prompts_loaded = True
        return []

    raw = getattr(listing, "prompts", None)
    if raw is None and isinstance(listing, dict):
        raw = listing.get("prompts")
    prompts: list[dict[str, Any]] = []
    for item in list(raw or []):
        normalized = _normalize_prompt(item, connection.name)
        if normalized is not None:
            prompts.append(normalized)
    connection.prompts = prompts
    connection.prompts_loaded = True
    return prompts


def list_prompts(refresh: bool = False) -> list[dict[str, Any]]:
    """聚合各 MCP server 的 prompt 清单。

    参数：refresh 为 True 时强制重新向 server 拉取（默认用初始化时的缓存）。
    返回：``[{"server", "name", "title", "description", "arguments"}, ...]``；
          离线 server 被跳过（不产生条目）。
    """
    with _STATE_LOCK:
        connections = list(_CONNECTIONS.values())
    result: list[dict[str, Any]] = []
    for connection in connections:
        if connection.status != "online":
            continue
        prompts = connection.prompts
        if refresh or not connection.prompts_loaded:
            prompts = _load_server_prompts(connection)
        result.extend(dict(item) for item in prompts)
    return result


def find_prompt(server: str, name: str) -> dict[str, Any] | None:
    """按 server + prompt 名查找 prompt 条目（大小写不敏感）。

    参数：server 为 server 名；name 为 prompt 名。
    返回：匹配的 prompt 字典；找不到返回 ``None``。
    """
    server_key = str(server or "").strip().lower()
    name_key = str(name or "").strip().lower()
    for item in list_prompts():
        if str(item.get("server") or "").strip().lower() != server_key:
            continue
        if str(item.get("name") or "").strip().lower() == name_key:
            return item
    return None


def _prompt_content_text(content: Any) -> str:
    """把一条 prompt 消息的 content 拼成纯文本。

    参数：content 可能是 ``TextContent``、字典或内容块列表。
    返回：文本（没有可读文本时为空串）。
    """
    if content is None:
        return ""
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return text
    if isinstance(content, dict):
        raw = content.get("text")
        return raw if isinstance(raw, str) else ""
    if isinstance(content, (list, tuple)):
        parts = [_prompt_content_text(item) for item in content]
        return "\n".join(part for part in parts if part)
    return ""


def _render_prompt_messages(result: Any) -> str:
    """把 ``get_prompt`` 的结果拼成纯文本。

    规则：逐条消息取文本内容；``role`` 非 ``user`` 时加 ``[role]`` 前缀；
    消息之间用空行分隔。
    """
    messages = getattr(result, "messages", None)
    if messages is None and isinstance(result, dict):
        messages = result.get("messages")
    parts: list[str] = []
    for message in list(messages or []):
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        text = _prompt_content_text(content)
        if not text.strip():
            continue
        role = getattr(message, "role", None)
        if role is None and isinstance(message, dict):
            role = message.get("role")
        role = str(role or "").strip()
        if role and role != "user":
            parts.append(f"[{role}]\n{text.strip()}")
        else:
            parts.append(text.strip())
    return "\n\n".join(parts)


def get_prompt(
    server: str, name: str, arguments: dict[str, Any] | None = None
) -> str:
    """取回一个 MCP prompt 并把 messages 拼成纯文本。

    参数：server 为 server 名；name 为 prompt 名；arguments 为 prompt 参数表
          （缺省为空表）。
    返回：messages 拼成的纯文本；失败时返回以 :data:`PROMPT_ERROR_PREFIX`
          开头的可读错误（不抛异常）。
    """
    server_name = str(server or "").strip()
    prompt_name = str(name or "").strip()
    if not server_name:
        return f"{PROMPT_ERROR_PREFIX}：未指定 MCP server。"
    if not prompt_name:
        return f"{PROMPT_ERROR_PREFIX}：未指定 prompt 名。"

    with _STATE_LOCK:
        connection = _CONNECTIONS.get(server_name)
        if connection is None:
            connection = next(
                (
                    item
                    for item in _CONNECTIONS.values()
                    if item.name.lower() == server_name.lower()
                ),
                None,
            )
    if connection is None:
        return f"{PROMPT_ERROR_PREFIX}：未找到 MCP server「{server_name}」。"
    if connection.status != "online":
        detail = connection.error or "未连接"
        return (
            f"{PROMPT_ERROR_PREFIX}：server「{connection.name}」当前离线（{detail}）。"
        )

    params = dict(arguments) if isinstance(arguments, dict) else {}
    timeout = config.get_mcp_call_timeout()
    try:
        result = connection.request(
            lambda session: session.get_prompt(prompt_name, params),
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 失败转可读错误
        logger.warning(
            "MCP prompt 调用失败：%s/%s（%s）", connection.name, prompt_name, exc
        )
        return (
            f"{PROMPT_ERROR_PREFIX}：{connection.name}/{prompt_name} 调用失败：{exc}"
        )

    text = _render_prompt_messages(result)
    if not text.strip():
        return f"{PROMPT_ERROR_PREFIX}：{connection.name}/{prompt_name} 返回了空内容。"
    return text


def prompt_command_entries() -> list[tuple[str, str, str]]:
    """``/mcp__<server>__<prompt>`` 形式的命令候选（供补全表注入）。

    返回：``[(命令名, 说明, 来源标记), ...]``；MCP 不可用时返回空列表。
    """
    entries: list[tuple[str, str, str]] = []
    for item in list_prompts():
        command = prompt_command_name(item.get("server"), item.get("name"))
        description = (
            item.get("description")
            or item.get("title")
            or f"MCP prompt {item.get('name')}"
        )
        entries.append((command, str(description), "mcp"))
    return entries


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
