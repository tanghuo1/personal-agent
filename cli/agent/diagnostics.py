"""CLI-P0-01/05：桌面端只读自检报告（``GET /api/diagnostics``）。

所有检查都在本地完成，不写用户文件（只在数据目录 / 会话目录 / 工作区里
创建并删除一个临时探针文件），也不会把任何密钥写进报告：

- 数据目录 / 会话目录：路径与可写性；
- 工作区：工具可访问的沙箱根、来源（覆盖 / 打包默认 / cwd）与可写性；
- 模型网关：地址、是否配置密钥、是否可达、HTTP 状态；
- 搜索：提供商、是否配置密钥、``web_search`` / ``fetch_url`` 是否注册；
- 出站工具：``fetch_url`` / ``download_url`` 默认直连，配置 ``OUTBOUND_PROXY``
  时走显式代理（凭据打码）；探测会被忽略的代理环境变量（只报变量名与
  布尔值，不报代理 URL / 凭据）；
- 工具：可见工具数量与名称（不含 handler / 参数）；
- 技能：系统提示注入钩子（``skills-injected``）是否已安装；
- 守护进程：版本、pid、协议版本；
- 安全体检（C3）：固定 8 项只读检查，不做网络探活，不返回任何密钥原文。

报告形如::

    {"ok": false,
     "checks": [{"id", "status", "summary", "detail"}],
     "security": [{"id", "title", "status", "summary", "why", "howToFix", "detail"}],
     "generatedAt"}

``status`` 为 ``ok`` / ``warn`` / ``error``，只有出现 ``error`` 时 ``ok`` 为
``False``；``security`` 条目的 ``warn``（界面显示「注意」）不影响 ``ok``。
重网络检查（网关探活）使用 3 秒超时，本机地址绕过系统代理。
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import config as agent_config
from . import provider
from .security_checks import collect_security_checks
from tools import outbound_policy

#: 网关探活超时：自检必须在桌面端可接受的时间内返回。
GATEWAY_TIMEOUT_S = 3.0

#: 搜索提供商与联网工具（与 ``tools.web_tools`` 的配置口径保持一致）。
SEARCH_PROVIDERS = ("tavily", "brave")
WEB_TOOL_NAMES = ("web_search", "fetch_url")

#: 探针文件前缀；只在目标目录存在期间短暂存在。
_PROBE_PREFIX = ".diagnostics-"


def collect_diagnostics(
    *,
    data_dir: str | Path | None = None,
    settings: agent_config.Settings | None = None,
    protocol_version: int | None = None,
    gateway_timeout: float = GATEWAY_TIMEOUT_S,
) -> dict[str, Any]:
    """执行全部自检并返回报告。

    参数：
        data_dir 为要检查的数据目录；省略时取 ``settings.data_dir``。
        settings 为配置快照；省略时调用 :func:`agent.config.get_settings`
            （因此环境变量 / ``.env`` 在调用时读取，便于测试）。
        protocol_version 为桌面协议版本；省略时尝试从
            :mod:`daemon.protocol` 读取（失败则报告为未知）。
        gateway_timeout 为网关探活超时（秒），默认 3 秒。

    返回：``{"ok": bool, "checks": [...], "generatedAt": str}``。
    """
    settings = settings or agent_config.get_settings()
    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)

    checks = [
        _run_check("data-dir", lambda: _directory_check(root, "data-dir")),
        _run_check(
            "sessions-dir",
            lambda: _directory_check(root / agent_config.SESSIONS_DIRNAME, "sessions-dir"),
        ),
        _run_check("workspace", _workspace_check),
        _run_check(
            "model-gateway",
            lambda: _gateway_check(settings, timeout=gateway_timeout),
        ),
        _run_check("search", _search_check),
        _run_check("outbound", lambda: _outbound_check(settings)),
        _run_check("tools", _tools_check),
        _run_check("skills-injected", _skills_injected_check),
        _run_check("daemon", lambda: _daemon_check(protocol_version)),
    ]
    security = collect_security_checks(data_dir=root, settings=settings)
    return {
        "ok": not any(check["status"] == "error" for check in checks),
        "checks": checks,
        "security": security,
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------
# 单项检查
# ---------------------------------------------------------------------------
def _run_check(check_id: str, check: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """执行单项检查；任何未预料的异常都转成一个 error，不拖垮整份报告。"""
    try:
        return check()
    except Exception as exc:  # noqa: BLE001 - 自检本身不能抛异常
        return {
            "id": check_id,
            "status": "error",
            "summary": "检查执行失败",
            "detail": {"error": exc.__class__.__name__},
        }


def _directory_check(directory: Path, check_id: str) -> dict[str, Any]:
    """检查目录存在且可写：创建目录并写入 / 删除一个临时探针文件。"""
    is_sessions = check_id == "sessions-dir"
    label = "会话目录" if is_sessions else "数据目录"
    detail: dict[str, Any] = {"path": str(directory), "writable": False}

    try:
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            raise NotADirectoryError("目标不是目录")
        fd, name = tempfile.mkstemp(
            prefix=_PROBE_PREFIX, suffix=".tmp", dir=str(directory)
        )
        os.close(fd)
        probe = Path(name)
    except OSError as exc:
        detail["error"] = f"{exc.__class__.__name__}: {exc}"
        return {
            "id": check_id,
            "status": "error",
            "summary": f"{label}不可写",
            "detail": detail,
        }

    try:
        probe.unlink()
    except OSError as exc:
        detail["error"] = f"探针文件无法删除：{exc.__class__.__name__}: {exc}"
        return {
            "id": check_id,
            "status": "error",
            "summary": f"{label}可写但无法清理临时文件",
            "detail": detail,
        }

    detail["writable"] = True
    return {
        "id": check_id,
        "status": "ok",
        "summary": f"{label}可写",
        "detail": detail,
    }


def _workspace_check() -> dict[str, Any]:
    """检查工具工作区（文件 / shell 工具的沙箱根）：路径、来源、可写性。"""
    workspace, source = _workspace_location()
    # 全盘模式：报告的是盘符根，但可写性必须探真实工作目录（盘符根通常不可写）。
    probe_target = (
        agent_config.workspace_base()
        if source == "unrestricted"
        else workspace
    )
    detail: dict[str, Any] = {
        "path": str(workspace),
        "source": source,
        "exists": probe_target.exists(),
        "writable": False,
    }
    if probe_target != workspace:
        detail["probePath"] = str(probe_target)

    if not detail["exists"]:
        return {
            "id": "workspace",
            "status": "warn",
            "summary": "工作区不存在",
            "detail": detail,
        }
    if not probe_target.is_dir():
        detail["error"] = "目标不是目录"
        return {
            "id": "workspace",
            "status": "error",
            "summary": "工作区不是目录",
            "detail": detail,
        }

    try:
        fd, name = tempfile.mkstemp(
            prefix=_PROBE_PREFIX, suffix=".tmp", dir=str(probe_target)
        )
        os.close(fd)
        probe = Path(name)
    except OSError as exc:
        detail["error"] = f"{exc.__class__.__name__}: {exc}"
        return {
            "id": "workspace",
            "status": "error",
            "summary": "工作区不可写",
            "detail": detail,
        }

    try:
        probe.unlink()
    except OSError as exc:
        detail["error"] = f"探针文件无法删除：{exc.__class__.__name__}: {exc}"
        return {
            "id": "workspace",
            "status": "error",
            "summary": "工作区可写但无法清理临时文件",
            "detail": detail,
        }

    detail["writable"] = True
    return {
        "id": "workspace",
        "status": "ok",
        "summary": "工作区可写",
        "detail": detail,
    }


def _gateway_check(
    settings: agent_config.Settings, *, timeout: float
) -> dict[str, Any]:
    """探活模型网关：``GET {base_url}/models``，不返回密钥。"""
    kind, base_url, api_key = _gateway_target(settings)
    base_url = (base_url or "").strip()
    key_configured = bool(api_key)
    detail: dict[str, Any] = {
        "provider": kind,
        "baseUrl": _safe_url(base_url),
        "keyConfigured": key_configured,
        "reachable": False,
        "statusCode": None,
        "latencyMs": None,
        "error": None,
    }

    if not base_url:
        detail["error"] = "未配置模型网关地址"
        return {
            "id": "model-gateway",
            "status": "error",
            "summary": "模型网关未配置",
            "detail": detail,
        }

    url = base_url.rstrip("/") + "/models"
    headers = _gateway_headers(settings, kind, api_key)
    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if provider.is_local_base_url(base_url):
        # 本机网关不走系统代理（与 provider 的请求口径一致）。
        client_kwargs["trust_env"] = False

    started = time.monotonic()
    try:
        with httpx.Client(**client_kwargs) as client:
            response = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        detail["latencyMs"] = _elapsed_ms(started)
        detail["error"] = _redact(
            f"{exc.__class__.__name__}: {exc}", api_key
        )
        return {
            "id": "model-gateway",
            "status": "warn",
            "summary": "模型网关不可达",
            "detail": detail,
        }
    except Exception as exc:  # noqa: BLE001 - 未知网络错误同样只降级为 warn
        detail["latencyMs"] = _elapsed_ms(started)
        detail["error"] = _redact(f"{exc.__class__.__name__}: {exc}", api_key)
        return {
            "id": "model-gateway",
            "status": "warn",
            "summary": "模型网关探活失败",
            "detail": detail,
        }

    detail["latencyMs"] = _elapsed_ms(started)
    detail["reachable"] = True
    detail["statusCode"] = int(response.status_code)
    if 200 <= response.status_code < 300:
        summary = "模型网关可达"
        if not key_configured:
            summary += "（未配置密钥）"
        return {"id": "model-gateway", "status": "ok", "summary": summary, "detail": detail}

    detail["error"] = f"HTTP {int(response.status_code)}"
    return {
        "id": "model-gateway",
        "status": "error",
        "summary": f"模型网关返回异常状态码 {int(response.status_code)}",
        "detail": detail,
    }


def _search_check() -> dict[str, Any]:
    """检查搜索配置与联网工具注册情况。"""
    provider_name = (os.getenv("SEARCH_PROVIDER") or "tavily").strip().lower()
    key_configured, key_source = _search_key(provider_name)
    tools = _tool_names()
    missing_tools = [name for name in WEB_TOOL_NAMES if name not in tools]
    detail: dict[str, Any] = {
        "provider": provider_name,
        "keyConfigured": key_configured,
        "keySource": key_source,
        "webSearch": "web_search" in tools,
        "fetchUrl": "fetch_url" in tools,
    }

    if missing_tools:
        detail["missingTools"] = missing_tools
        return {
            "id": "search",
            "status": "error",
            "summary": "联网工具未完整注册",
            "detail": detail,
        }
    if provider_name not in SEARCH_PROVIDERS:
        detail["error"] = "SEARCH_PROVIDER 仅支持 tavily 或 brave"
        return {
            "id": "search",
            "status": "warn",
            "summary": "搜索提供商不受支持",
            "detail": detail,
        }
    if not key_configured:
        detail["error"] = "未配置搜索 API Key"
        return {
            "id": "search",
            "status": "warn",
            "summary": "搜索密钥未配置",
            "detail": detail,
        }
    return {
        "id": "search",
        "status": "ok",
        "summary": "搜索已就绪",
        "detail": detail,
    }


def _outbound_check(
    settings: agent_config.Settings | None = None,
) -> dict[str, Any]:
    """检查联网工具的代理策略：默认直连；显式 OUTBOUND_PROXY 时走代理。"""
    proxy_env = outbound_policy.proxy_environment()
    configured = [name for name, present in proxy_env.items() if present]
    proxy = (
        settings.outbound_proxy
        if settings is not None
        else agent_config.get_outbound_proxy()
    ).strip()
    masked = outbound_policy.mask_proxy_url(proxy)
    mode_line = f"出站方式 = 代理（{masked}）" if proxy else "出站方式 = 直连"
    detail: dict[str, Any] = {
        "mode": (
            outbound_policy.OUTBOUND_MODE_PROXY
            if proxy
            else outbound_policy.OUTBOUND_MODE
        ),
        "outbound": mode_line,
        "proxyConfigured": bool(proxy),
        "proxy": masked,
        "proxyEnv": proxy_env,
        "proxyEnvConfigured": configured,
    }
    if proxy:
        return {
            "id": "outbound",
            "status": "ok",
            "summary": mode_line,
            "detail": detail,
        }
    if configured:
        detail["guidance"] = outbound_policy.PROXY_GUIDANCE
        return {
            "id": "outbound",
            "status": "warn",
            "summary": "出站工具直连：检测到环境代理变量（不会生效）",
            "detail": detail,
        }
    return {
        "id": "outbound",
        "status": "ok",
        "summary": "出站工具直连，未检测到环境代理变量",
        "detail": detail,
    }


def _tools_check() -> dict[str, Any]:
    """列出模型可见工具（hidden 不计入，且不返回 handler / 参数）。"""
    names = _tool_names()
    detail: dict[str, Any] = {"count": len(names), "names": names}
    if not names:
        return {
            "id": "tools",
            "status": "error",
            "summary": "工具注册表为空",
            "detail": detail,
        }
    return {
        "id": "tools",
        "status": "ok",
        "summary": f"已注册 {len(names)} 个工具",
        "detail": detail,
    }


def _skills_injected_check() -> dict[str, Any]:
    """检查技能清单是否已注入系统提示（skills 提示钩子是否安装）。

    不能直接 import ``agent.skills``：该模块“导入即安装”，导入本身就会把
    钩子装上，检查将永远为 true。这里只读取已加载模块的钩子状态。
    """
    installed = False
    module = sys.modules.get("agent.skills")
    checker = getattr(module, "system_prompt_hook_installed", None) if module else None
    if callable(checker):
        try:
            installed = bool(checker())
        except Exception:  # noqa: BLE001 - 状态查询失败按未安装处理
            installed = False
    detail = {"installed": installed}
    if installed:
        return {
            "id": "skills-injected",
            "status": "ok",
            "summary": "技能清单已注入系统提示",
            "detail": detail,
        }
    return {
        "id": "skills-injected",
        "status": "warn",
        "summary": "技能清单未注入系统提示",
        "detail": detail,
    }


def _mobile_host_detail() -> dict[str, Any]:
    """手机端启用时的监听地址诊断；未启用只报告 enabled=false。"""
    raw_enabled = os.getenv("MOBILE_ENABLED", "").strip().lower()
    if raw_enabled not in {"1", "true", "yes", "on"}:
        return {"enabled": False}
    raw_host = os.getenv("MOBILE_HOST", "").strip() or "auto"
    try:
        from daemon import mobile as mobile_ui

        host = mobile_ui.resolve_mobile_host(raw_host, warn_on_wildcard=False)
    except Exception as exc:  # noqa: BLE001 - 诊断要把配置问题转成可读错误
        return {"enabled": True, "host": raw_host, "error": str(exc)}
    return {"enabled": True, "host": host}


def _daemon_check(protocol_version: int | None) -> dict[str, Any]:
    """报告 CLI 版本、pid 与桌面协议版本。"""
    version = _package_version()
    if protocol_version is None:
        protocol_version = _protocol_version()
    detail: dict[str, Any] = {
        "version": version,
        "pid": os.getpid(),
        "protocolVersion": protocol_version,
        "mobile": _mobile_host_detail(),
    }
    mobile_error = detail["mobile"].get("error")
    if mobile_error:
        return {
            "id": "daemon",
            "status": "warn",
            "summary": f"守护进程运行中；手机端配置异常：{mobile_error}",
            "detail": detail,
        }
    if protocol_version is None:
        return {
            "id": "daemon",
            "status": "warn",
            "summary": "守护进程运行中，协议版本未知",
            "detail": detail,
        }
    return {
        "id": "daemon",
        "status": "ok",
        "summary": "守护进程运行中",
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# 配置与工具辅助
# ---------------------------------------------------------------------------
def _gateway_target(settings: agent_config.Settings) -> tuple[str, str, str]:
    """选择实际使用的网关：Magpie 优先，未配置时回退 OpenAI 兼容连接。"""
    magpie_base = (settings.magpie_base_url or "").strip()
    magpie_key = (settings.magpie_api_key or "").strip()
    if magpie_base or magpie_key:
        return "magpie", magpie_base, magpie_key
    return (
        "openai-compatible",
        (settings.base_url or "").strip(),
        (settings.api_key or "").strip(),
    )


def _gateway_headers(
    settings: agent_config.Settings, kind: str, api_key: str
) -> dict[str, str]:
    """构造与真实请求一致的鉴权头；仅用于探活，回包不会输出这些值。"""
    if kind == "magpie":
        return provider.gateway_headers(
            getattr(settings, "magpie_caller_id", ""), api_key
        )
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    return {}


def _search_key(provider_name: str) -> tuple[bool, str]:
    """按 ``web_tools`` 的优先级解析搜索密钥，只返回是否存在与来源名。"""
    if _env("SEARCH_API_KEY"):
        return True, "SEARCH_API_KEY"
    if provider_name in SEARCH_PROVIDERS:
        env_name = f"{provider_name.upper()}_API_KEY"
        if _env(env_name):
            return True, env_name
    return False, ""


def _tool_names() -> list[str]:
    """模型可见工具名（``get_tool_schemas`` 已排除 hidden 工具）。"""
    from tools import registry as tool_registry

    names: list[str] = []
    for schema in tool_registry.get_tool_schemas():
        function = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def _package_version() -> str | None:
    """``personal-agent-cli`` 的安装版本；源码态未安装时返回 None。"""
    try:
        return importlib.metadata.version("personal-agent-cli")
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - 版本元数据损坏不应影响自检
        return None


def _protocol_version() -> int | None:
    """延迟读取 daemon 协议版本；保持 agent → daemon 不产生模块级依赖。"""
    try:
        from daemon import protocol as daemon_protocol

        return int(daemon_protocol.PROTOCOL_VERSION)
    except Exception:  # noqa: BLE001 - 独立运行时允许缺失
        return None


def _workspace_location() -> tuple[Path, str]:
    """解析工作区路径与来源，只用于报告展示。

    与 :func:`agent.config.workspace_root` 的口径一致：开发态固定为仓库根；
    打包态才是 ``PERSONAL_AGENT_WORKSPACE`` 覆盖 / ``AGENT_WORKSPACE``（桌面壳
    传入的默认「文档/Personal Agent」）/ ``cwd``。
    """
    override = _env("PERSONAL_AGENT_WORKSPACE")
    if override:
        # 桌面壳的显式目录覆盖优先于全盘模式。
        return _path_from_env(override), "PERSONAL_AGENT_WORKSPACE"
    if agent_config.workspace_unrestricted():
        # 全盘模式：报告盘符根 + 来源标记，避免把 "*" 当成相对路径拼出来。
        return agent_config.workspace_root(), "unrestricted"
    if not agent_config.is_frozen():
        return agent_config.workspace_base(), "cwd"
    if _env(agent_config.WORKSPACE_ENV):
        return _path_from_env(_env(agent_config.WORKSPACE_ENV)), "packaged default"
    return agent_config.workspace_base(), "cwd"


def _path_from_env(value: str) -> Path:
    """把环境变量里的路径转成绝对路径；解析失败也返回一个 Path，不抛错。"""
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(value).expanduser().absolute()


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _safe_url(base_url: str) -> str:
    """去掉 URL 中的账号密码与查询串，避免把凭据带进报告。"""
    if not base_url:
        return ""
    try:
        parts = urlsplit(base_url)
    except ValueError:
        return ""
    if not parts.netloc:
        # 裸主机写法没有 netloc；带 ``@`` 的串可能含账号密码，宁可留空。
        return "" if "@" in base_url else base_url
    hostname = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        # 端口非法时不要把原始地址（可能含账号密码）带回去。
        return ""
    if port is not None:
        hostname = f"{hostname}:{port}"
    # 查询串 / 片段可能携带密钥（例如 ?key=...），展示时一律丢弃。
    return urlunsplit((parts.scheme, hostname, parts.path, "", ""))


def _redact(text: str, secret: str) -> str:
    """把已知密钥从错误文本里抹掉（错误信息不保证不含请求头）。"""
    if secret:
        text = text.replace(secret, "***")
    return text


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


