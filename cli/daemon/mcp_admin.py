"""P4-4：MCP 安装向导的配置管理（mcp.json 读写 + 单 server 连接测试）。

只负责 ``<data_dir>/mcp.json`` 的 server 声明，不碰运行中的 MCP 桥接状态：

- ``list_servers`` / ``add_server`` / ``update_server`` / ``delete_server``；
- 名称只允许 ``[A-Za-z0-9_-]`` 且大小写不敏感唯一；
- 两种 transport：stdio（``command`` + 可选 ``args``/``env``）与 http（``url``）；
- 写入使用临时文件 + ``os.replace`` 原子替换，并保留文件里其它未识别的键；
- 原文件不是合法 JSON 时，写操作直接报错，原文件保持不动；
- ``test_server`` 只连接指定 server，返回 online/degraded + 工具名/错误。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from agent import config

logger = logging.getLogger(__name__)

NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_NAME_RE = NAME_PATTERN
_KNOWN_SERVER_KEYS = {"name", "command", "args", "url", "env"}
_API_ONLY_KEYS = {"transport"}


class McpAdminError(ValueError):
    """带 HTTP 语义的配置错误（status 供 daemon 路由映射）。"""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = int(status)


def mcp_config_path(data_dir: str | Path | None = None) -> Path:
    """返回 ``mcp.json`` 路径；``data_dir`` 为空时用全局配置。"""
    base = Path(data_dir) if data_dir is not None else None
    return config.mcp_config_file(base)


def _load_document(path: Path) -> dict[str, Any]:
    """读取配置文档；缺失视为空文档，坏 JSON / 非对象直接报错。"""
    if not path.is_file():
        return {"servers": []}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise McpAdminError(f"读取 mcp.json 失败：{exc}", status=500) from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise McpAdminError(
            f"mcp.json 不是合法 JSON（未做任何修改）：{exc}", status=400
        ) from exc
    if not isinstance(payload, dict):
        raise McpAdminError("mcp.json 顶层必须是 JSON 对象（未做任何修改）", status=400)
    servers = payload.get("servers", [])
    if not isinstance(servers, list):
        raise McpAdminError("mcp.json 的 servers 必须是数组（未做任何修改）", status=400)
    return payload


def _write_document(path: Path, document: dict[str, Any]) -> None:
    """原子写回 mcp.json：同目录临时文件 + fsync + os.replace。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise McpAdminError(f"创建 mcp.json 目录失败：{exc}", status=500) from exc
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError as exc:
        raise McpAdminError(f"写入 mcp.json 失败（原文件保持不变）：{exc}", status=500) from exc
    finally:
        if tmp_name is not None:
            try:
                Path(tmp_name).unlink()
            except OSError:
                pass


def _validate_name(name: Any) -> str:
    text = str(name or "").strip()
    if not _NAME_RE.fullmatch(text):
        raise McpAdminError(
            "server 名称只允许字母、数字、下划线与短横线（1-64 位）"
        )
    return text


def _transport_of(entry: dict[str, Any]) -> str:
    if str(entry.get("url") or "").strip():
        return "http"
    if str(entry.get("command") or "").strip():
        return "stdio"
    return "invalid"


def _public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """对外展示条目（不返回 env，避免把密钥带给前端）。"""
    return {
        "name": str(entry.get("name") or ""),
        "transport": _transport_of(entry),
        "command": str(entry.get("command") or ""),
        "args": [str(item) for item in (entry.get("args") or [])]
        if isinstance(entry.get("args"), list)
        else [],
        "url": str(entry.get("url") or ""),
    }


def _find_index(servers: list[Any], name: str) -> int:
    """按名称查找下标（大小写不敏感）；找不到返回 -1。"""
    target = name.casefold()
    for index, entry in enumerate(servers):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("name") or "").strip().casefold() == target:
            return index
    return -1


def _validate_args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise McpAdminError("args 必须是字符串数组")
    args: list[str] = []
    for item in raw:
        if isinstance(item, (dict, list)):
            raise McpAdminError("args 的每一项必须是字符串")
        args.append(str(item))
    return args


def _validate_env(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise McpAdminError("env 必须是字符串键值对象")
    return {str(key): str(value) for key, value in raw.items()}


def _build_entry(
    payload: dict[str, Any], name: str, existing: dict[str, Any] | None
) -> dict[str, Any]:
    """按 payload 生成待写入条目；现有条目的未知键会被保留。"""
    if not isinstance(payload, dict):
        raise McpAdminError("请求体必须是 JSON 对象")

    transport = str(payload.get("transport") or "").strip().lower()
    if transport not in {"", "stdio", "http"}:
        raise McpAdminError("transport 只支持 stdio 或 http")
    has_command = "command" in payload and str(payload.get("command") or "").strip()
    has_url = "url" in payload and str(payload.get("url") or "").strip()
    if has_command and has_url:
        raise McpAdminError("command 与 url 不能同时提供")
    if not transport:
        if has_command:
            transport = "stdio"
        elif has_url:
            transport = "http"
        elif existing is not None:
            transport = _transport_of(existing)
        else:
            raise McpAdminError("需要提供 command（stdio）或 url（http）")

    same_transport = (
        existing is not None and _transport_of(existing) == transport
    )
    unknown = {
        key: value
        for key, value in (existing or {}).items()
        if key not in _KNOWN_SERVER_KEYS and key not in _API_ONLY_KEYS
    }
    entry: dict[str, Any] = dict(unknown)

    if transport == "http":
        url = (
            str(payload.get("url") or "").strip()
            if "url" in payload
            else str(existing.get("url") or "").strip()
            if same_transport and existing is not None
            else ""
        )
        if not url.lower().startswith(("http://", "https://")):
            raise McpAdminError("http transport 需要合法的 url（http:// 或 https://）")
        if str(payload.get("command") or "").strip():
            raise McpAdminError("http transport 不能同时提供 command")
        entry.update({"name": name, "url": url})
        return entry

    command = (
        str(payload.get("command") or "").strip()
        if "command" in payload
        else str(existing.get("command") or "").strip()
        if same_transport and existing is not None
        else ""
    )
    if not command:
        raise McpAdminError("stdio transport 需要非空的 command")
    if "args" in payload:
        args = _validate_args(payload.get("args"))
    elif same_transport and isinstance(existing.get("args"), list):
        args = [str(item) for item in existing.get("args") or []]
    else:
        args = []
    if "env" in payload:
        env = _validate_env(payload.get("env"))
    elif same_transport and isinstance(existing.get("env"), dict):
        env = {str(k): str(v) for k, v in existing["env"].items()}
    else:
        env = None
    entry.update({"name": name, "command": command, "args": args})
    if env:
        entry["env"] = env
    return entry


def list_servers(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """列出配置里的 server 声明（不返回 env）。"""
    document = _load_document(mcp_config_path(data_dir))
    return [
        _public_entry(entry)
        for entry in document["servers"]
        if isinstance(entry, dict) and str(entry.get("name") or "").strip()
    ]


def add_server(
    payload: dict[str, Any], data_dir: str | Path | None = None
) -> dict[str, Any]:
    """新增一个 server；名称重复或配置非法时报错且不写文件。"""
    if not isinstance(payload, dict):
        raise McpAdminError("请求体必须是 JSON 对象")
    name = _validate_name(payload.get("name"))
    path = mcp_config_path(data_dir)
    document = _load_document(path)
    if _find_index(document["servers"], name) >= 0:
        raise McpAdminError(f"MCP server 名称已存在：{name}")
    entry = _build_entry(payload, name, None)
    document["servers"].append(entry)
    _write_document(path, document)
    logger.info("已添加 MCP server：%s（%s）", name, _transport_of(entry))
    return _public_entry(entry)


def update_server(
    name: str, payload: dict[str, Any], data_dir: str | Path | None = None
) -> dict[str, Any]:
    """更新指定 server；未知名称 404，且不允许改名。"""
    target = _validate_name(name)
    if not isinstance(payload, dict):
        raise McpAdminError("请求体必须是 JSON 对象")
    body_name = str(payload.get("name") or "").strip()
    if body_name and body_name != target:
        raise McpAdminError("不支持修改 server 名称；请删除后重新添加")
    path = mcp_config_path(data_dir)
    document = _load_document(path)
    index = _find_index(document["servers"], target)
    if index < 0:
        raise McpAdminError(f"MCP server 不存在：{target}", status=404)
    existing = document["servers"][index]
    entry = _build_entry(payload, target, existing if isinstance(existing, dict) else None)
    document["servers"][index] = entry
    _write_document(path, document)
    logger.info("已更新 MCP server：%s（%s）", target, _transport_of(entry))
    return _public_entry(entry)


def delete_server(
    name: str, data_dir: str | Path | None = None
) -> dict[str, Any]:
    """删除指定 server；未知名称 404，其它条目与顶层未知键保持不变。"""
    target = _validate_name(name)
    path = mcp_config_path(data_dir)
    document = _load_document(path)
    index = _find_index(document["servers"], target)
    if index < 0:
        raise McpAdminError(f"MCP server 不存在：{target}", status=404)
    removed = document["servers"].pop(index)
    _write_document(path, document)
    logger.info("已删除 MCP server：%s", target)
    return _public_entry(removed if isinstance(removed, dict) else {"name": target})


def test_server(
    name: str,
    data_dir: str | Path | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """只连接指定 server 并列出工具；返回 online/degraded 结果。"""
    target = _validate_name(name)
    document = _load_document(mcp_config_path(data_dir))
    index = _find_index(document["servers"], target)
    if index < 0:
        raise McpAdminError(f"MCP server 不存在：{target}", status=404)
    entry = document["servers"][index]
    if not isinstance(entry, dict) or _transport_of(entry) == "invalid":
        return {
            "name": target,
            "transport": "invalid",
            "status": "degraded",
            "tools": [],
            "toolCount": 0,
            "error": "server 声明缺少 command 或 url",
        }

    from agent import mcp_bridge

    effective_timeout = (
        max(0.1, float(timeout))
        if timeout is not None
        else config.get_mcp_connect_timeout()
    )
    connection = mcp_bridge._ServerConnection(
        str(entry.get("name") or target), entry, effective_timeout
    )
    transport = _transport_of(entry)
    try:
        connected = mcp_bridge._connect(connection)
        if not connected:
            return {
                "name": target,
                "transport": transport,
                "status": "degraded",
                "tools": [],
                "toolCount": 0,
                "error": connection.error or "连接失败",
            }
        try:
            listing = connection.request(
                lambda session: session.list_tools(), timeout=effective_timeout
            )
        except Exception as exc:  # noqa: BLE001 - 列工具失败按降级返回
            connection.mark_failed(f"list_tools 失败：{exc}")
            return {
                "name": target,
                "transport": transport,
                "status": "degraded",
                "tools": [],
                "toolCount": 0,
                "error": connection.error,
            }
        tools = [
            str(getattr(tool, "name", "") or "")
            for tool in (getattr(listing, "tools", []) or [])
            if str(getattr(tool, "name", "") or "")
        ]
        return {
            "name": target,
            "transport": transport,
            "status": "online",
            "tools": tools,
            "toolCount": len(tools),
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - 测试连接失败不得变成 500
        logger.warning("MCP server 连接测试异常：%s（%s）", target, exc, exc_info=True)
        return {
            "name": target,
            "transport": transport,
            "status": "degraded",
            "tools": [],
            "toolCount": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响测试结果
            logger.debug("关闭 MCP 测试连接失败：%s", target)


__all__ = [
    "McpAdminError",
    "NAME_PATTERN",
    "add_server",
    "delete_server",
    "list_servers",
    "mcp_config_path",
    "test_server",
    "update_server",
]