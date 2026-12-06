"""安全下载工具：把 http/https 资源保存到工作区的 ``artifacts/`` 目录。

安全约束（全部由本模块强制，模型参数无法绕过）：

- 只接受 http/https；拒绝缺少主机名或带内嵌凭据的链接；
- 每次请求前都校验目标：拒绝本机/内网/链路本地/组播/保留/未指定地址；
  重定向由本模块逐跳手动校验（上限 5 次），拒绝 HTTPS→HTTP 降级、
  内嵌凭据与超长链；连接固定到已校验的解析 IP，避免 DNS 重绑定；
- 目标固定落在 ``workspace_root()/artifacts`` 内，显式文件名拒绝路径穿越，
  从 URL 推导的文件名只取最后一段并清洗非法字符；
- 响应先写入同目录临时文件，边下边校验大小与内容类型；HTML 错误页、
  超限、HTTP 错误、超时都删除临时文件，不留下半截产物；
- 成功后才用 ``os.replace`` 原子改名，默认不覆盖已存在的文件；
- 下载的内容永远不执行，也不改变权限位。

权限：``download_url`` 属于 mutating/confirm_required。``ask`` 模式下必须
已有真实用户/UI 审批作用域（``tools.registry.approved_tool_call``），
模型参数里的 ``confirm`` 不参与授权；``readonly`` 一律拒绝。

返回统一结构 ``{"ok": bool, "data": dict, "message": str}``。
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx  # pyright: ignore[reportMissingImports]

from . import fail, ok, validate_params

# 下载大小上限：默认 50 MiB，模型最多可要求 200 MiB。
DEFAULT_MAX_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
# 网络超时（秒）。连接超时单独收紧，避免连不上的主机一直占着。
DOWNLOAD_TIMEOUT = 30.0
CONNECT_TIMEOUT = 10.0
# 读取分块大小。
_CHUNK_SIZE = 64 * 1024
# 临时文件前缀/后缀，便于识别并清理残留。
_TEMP_PREFIX = ".download-"
_TEMP_SUFFIX = ".part"
# 文件名长度上限（保留扩展名）。
_MAX_NAME_LENGTH = 150
# 显式文件名中禁止的字符（路径分隔符、Windows 保留字符、控制字符）。
_INVALID_NAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
# 文件开头的 HTML 特征（用于 Content-Type 缺失/撒谎时的错误页识别）。
_HTML_PREFIXES = (b"<!doctype html", b"<html", b"<head", b"<body")
# 最多累积多少个字节做开头嗅探。
_HTML_SNIFF_BYTES = 256

# 手动跟随重定向的上限：超过即拒绝，避免重定向环/长链。
MAX_REDIRECTS = 5
# 需要逐跳跟随的 3xx；其它 3xx 按 HTTP 错误处理。
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_USER_AGENT = (
    "Mozilla/5.0 (compatible; personal-agent/1.0; "
    "+https://github.com/tanghuo1/personal-agent)"
)


class _DownloadAbort(Exception):
    """内部可读中止：携带错误码与额外结构化字段，由外层转成 fail()。"""

    def __init__(self, message: str, error_code: str, **extra: object) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.extra = dict(extra)


def _workspace_root() -> Path:
    """返回工作区根：``config.workspace_root()``，不可用时回退当前目录。"""
    try:
        from agent import config as _config

        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except (AttributeError, OSError, RuntimeError):
        pass
    return Path.cwd().resolve()


def _artifacts_dir() -> Path:
    """返回 artifacts 目录（尚不保证存在）。"""
    return _workspace_root() / "artifacts"


@dataclass(frozen=True)
class _Target:
    """一次请求经过校验的目标：保留原始 URL，连接固定到已校验的 ``ip``。"""

    url: str
    scheme: str
    host: str
    port: int
    ip: str


def _hostname_rejected(host: str) -> bool:
    """拒绝 localhost 及其子域（大小写与末尾点号不敏感）。"""
    lowered = (host or "").strip().lower().rstrip(".")
    return lowered == "localhost" or lowered.endswith(".localhost")


def _is_public_ip(raw_ip: str) -> bool:
    """判断解析结果是否为可安全访问的公网地址。

    显式排除回环、私网、链路本地、组播、未指定、保留与站点本地地址；
    IPv4-mapped IPv6 按其内嵌的 IPv4 地址重新判定，避免
    ``::ffff:127.0.0.1`` 之类绕过；其余地址一律要求 ``is_global``。
    """
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or getattr(addr, "is_site_local", False)
    ):
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return _is_public_ip(str(mapped))
    return bool(addr.is_global)


def _resolve_host(host: str, port: int) -> tuple[str, ...]:
    """解析主机的全部 IP（去掉 IPv6 scope id 并去重）。

    测试通过替换该函数注入 hosts 映射；生产默认使用系统解析。
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise _DownloadAbort(
            f"无法解析主机名 {host!r}：{exc}", "network_error", host=host
        ) from None
    ips: list[str] = []
    for info in infos:
        ip = str(info[4][0]).split("%", 1)[0]
        if ip not in ips:
            ips.append(ip)
    return tuple(ips)


def _resolve_target(url: str, *, previous_scheme: str | None = None) -> _Target:
    """在每次请求（含每一跳重定向）前校验目标并固定一个已检查的 IP。

    任何非公网解析结果都会抛 ``blocked_private_target``；跳转相关的违规
    （协议、降级、内嵌凭据、超长链）统一抛 ``redirect_blocked``。
    """
    redirecting = previous_scheme is not None
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as exc:
        raise _DownloadAbort(
            f"URL 解析失败：{exc}",
            "redirect_blocked" if redirecting else "invalid_url",
        ) from None

    if scheme not in ("http", "https"):
        raise _DownloadAbort(
            f"仅支持 http/https 链接，已拒绝 {scheme or '无协议'} 协议：{url}",
            "redirect_blocked" if redirecting else "invalid_scheme",
            target_url=url,
        )
    if previous_scheme == "https" and scheme == "http":
        raise _DownloadAbort(
            f"拒绝从 HTTPS 降级到 HTTP 的跳转：{url}",
            "redirect_blocked",
            reason="https_downgrade",
            target_url=url,
        )
    if parsed.username is not None or parsed.password is not None:
        raise _DownloadAbort(
            "URL 不允许内嵌用户名/密码，拒绝下载",
            "redirect_blocked" if redirecting else "invalid_url",
            reason="embedded_credentials",
            target_url=url,
        )
    if not host:
        raise _DownloadAbort(
            f"URL 缺少主机名：{url}",
            "redirect_blocked" if redirecting else "invalid_url",
            target_url=url,
        )
    if _hostname_rejected(host):
        raise _DownloadAbort(
            f"拒绝访问本机主机名 {host!r}（可能是回环/内网地址）",
            "blocked_private_target",
            host=host,
            target_url=url,
        )

    port = port or _DEFAULT_PORTS[scheme]
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        ips = _resolve_host(host, port)
    else:
        ips = (str(literal),)

    if not ips:
        raise _DownloadAbort(
            f"主机名 {host!r} 未解析到任何地址，拒绝下载",
            "network_error",
            host=host,
            target_url=url,
        )
    for ip in ips:
        if not _is_public_ip(ip):
            raise _DownloadAbort(
                f"拒绝访问非公网地址：{host} 解析到 {ip}",
                "blocked_private_target",
                host=host,
                resolved_ip=ip,
                target_url=url,
            )
    return _Target(url=url, scheme=scheme, host=host, port=port, ip=ips[0])


def _pinned_url(target: _Target) -> str:
    """把请求 URL 的主机替换为已校验 IP，避免连接时再次做 DNS 解析。

    残余风险：已校验的公网 IP 仍可能是把内网资源对外暴露的开放代理/
    反向代理，或网络层在连接后改变路由；本模块能保证的是不再做第二次
    DNS 解析（消除校验与连接之间的重绑定窗口），并继续依赖 HTTPS 证书
    校验来确认对端身份。
    """
    return str(httpx.URL(target.url).copy_with(host=target.ip))


def _host_header(target: _Target) -> str:
    """保留原始 Host（含非默认端口），维持虚拟主机与证书语义。"""
    host = f"[{target.host}]" if ":" in target.host else target.host
    if target.port == _DEFAULT_PORTS[target.scheme]:
        return host
    return f"{host}:{target.port}"


def _make_transport() -> httpx.BaseTransport:
    """生产传输层：直连，禁用环境代理与 netrc（测试可替换该函数）。

    固定 IP 依赖连接不再二次解析；若允许环境代理，代理可能按原始主机名
    重新解析，因此这里始终信任自身配置而不是 ``HTTP(S)_PROXY``。
    """
    return httpx.HTTPTransport(trust_env=False)


def _client_options() -> dict:
    """构造 httpx 客户端参数：禁止自动重定向，由本模块逐跳手动校验。"""
    return {
        "timeout": httpx.Timeout(DOWNLOAD_TIMEOUT, connect=CONNECT_TIMEOUT),
        "headers": {"User-Agent": _USER_AGENT},
        "follow_redirects": False,
        "trust_env": False,
    }


def _approved() -> bool:
    """当前调用是否已获真实用户/UI 批准（B01 审批作用域）。"""
    try:
        from tools.registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时保守拒绝
        return False
    try:
        return bool(is_tool_call_approved("download_url"))
    except Exception:  # noqa: BLE001 - 判定异常按未批准处理
        return False


def _permission_gate(url: str) -> dict | None:
    """按权限模式判断下载是否放行；返回 None 表示放行。"""
    try:
        from agent import config as _config

        mode = _config.get_permission_mode()
        readonly = _config.PERMISSION_MODE_READONLY
        ask = _config.PERMISSION_MODE_ASK
    except Exception:  # noqa: BLE001 - 配置不可用时按 ask 处理
        mode, readonly, ask = "ask", "readonly", "ask"

    if mode == readonly:
        return fail(
            "当前为只读模式（PERMISSION_MODE=readonly），拒绝下载文件；"
            "如需下载请把权限模式切换为 ask 或 auto",
            {
                "url": url,
                "error_code": "permission_denied",
                "side_effect_state": "none",
                "truncated": False,
                "permission_blocked": "readonly",
            },
        )
    if mode == ask and not _approved():
        return {
            "ok": False,
            "data": {
                "url": url,
                "needs_confirmation": True,
                "action": "download_url",
                "tool": "download_url",
                "permission_mode": "ask",
                "error_code": "needs_confirmation",
                "side_effect_state": "none",
                "truncated": False,
            },
            "message": (
                "需要用户确认后才能下载文件；请先把要下载的 URL 与保存位置告知用户，"
                "并等待用户在终端/界面作出决定；不要自行补 confirm 或反复重试"
            ),
        }
    return None


def _validate_url(raw_url: str) -> tuple[str | None, dict | None]:
    """校验 URL，返回 (规范化 URL, 失败结果)。"""
    url = raw_url.strip()
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        return None, fail(
            f"URL 解析失败：{exc}",
            {"error_code": "invalid_url", "side_effect_state": "none"},
        )
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        shown = scheme or "无协议"
        return None, fail(
            f"仅支持 http/https 链接，已拒绝 {shown} 协议：{url}",
            {"url": url, "error_code": "invalid_scheme", "side_effect_state": "none"},
        )
    if not parsed.hostname:
        return None, fail(
            f"URL 缺少主机名：{url}",
            {"url": url, "error_code": "invalid_url", "side_effect_state": "none"},
        )
    if parsed.username is not None or parsed.password is not None:
        return None, fail(
            "URL 不允许内嵌用户名/密码，拒绝下载",
            {"url": url, "error_code": "invalid_url", "side_effect_state": "none"},
        )
    return url, None


def _explicit_filename(raw: str) -> str:
    """校验调用方显式给出的文件名；拒绝路径穿越与非法字符。"""
    name = raw.strip()
    if not name:
        raise _DownloadAbort("filename 必须是非空字符串", "invalid_filename")
    if name in (".", ".."):
        raise _DownloadAbort("filename 不能是 . 或 ..", "invalid_path")
    if "/" in name or "\\" in name or ".." in Path(name).parts:
        raise _DownloadAbort(
            "filename 不允许包含路径分隔符或 ..（拒绝路径穿越）", "invalid_path"
        )
    if _INVALID_NAME_CHARS.search(name):
        raise _DownloadAbort("filename 含非法字符（<>:\"|?* 或控制字符）", "invalid_filename")
    if len(name) > _MAX_NAME_LENGTH:
        raise _DownloadAbort(
            f"filename 过长（最多 {_MAX_NAME_LENGTH} 个字符）", "invalid_filename"
        )
    return name


def _derive_filename(url: str) -> str:
    """从 URL 路径推导文件名；只取最后一段并清洗非法字符。"""
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        path = ""
    name = path.rsplit("/", 1)[-1].strip()
    name = _INVALID_NAME_CHARS.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        name = "download"
    if len(name) > _MAX_NAME_LENGTH:
        stem, dot, suffix = name.rpartition(".")
        if dot and len(suffix) <= 20:
            name = stem[: _MAX_NAME_LENGTH - len(suffix) - 1] + "." + suffix
        else:
            name = name[:_MAX_NAME_LENGTH]
    return name


def _target_for(filename: str, *, overwrite: bool) -> tuple[Path, bool]:
    """把文件名解析为 artifacts 目录内的目标路径，并检查越界与覆盖。

    返回：(目标路径, 覆盖前是否已存在)。
    """
    root = _artifacts_dir()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _DownloadAbort(f"无法创建 artifacts 目录：{exc}", "io_error") from None

    target = (root / filename).resolve()
    try:
        inside = target.is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        inside = False
    if not inside:
        raise _DownloadAbort("目标路径超出 artifacts 目录，拒绝下载", "invalid_path")
    existed = target.exists()
    if existed and not overwrite:
        raise _DownloadAbort(
            f"文件已存在：{target.name}；如需覆盖请把 overwrite 设为 true",
            "exists",
            path=_relative(target),
            filename=filename,
        )
    return target, existed


def _relative(path: Path) -> str:
    """返回相对 workspace 根的 posix 风格路径。"""
    try:
        return path.relative_to(_workspace_root()).as_posix()
    except ValueError:
        return str(path)


def _media_type(content_type: str) -> str:
    """取 Content-Type 的媒体类型部分（小写）。"""
    return (content_type.split(";")[0] or "").strip().lower()


def _looks_html(content_type: str, head: bytes) -> bool:
    """判断响应是否为 HTML（错误页）。头优先，其次嗅探开头字节。"""
    if _media_type(content_type) in ("text/html", "application/xhtml+xml"):
        return True
    sample = head.lstrip(b"\xef\xbb\xbf \t\r\n")[:64].lower()
    return any(sample.startswith(prefix) for prefix in _HTML_PREFIXES)


def _remove_quietly(path: str | None) -> None:
    """删除临时文件；失败不影响主流程。"""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _invalid(message: str, error_code: str, url: str = "") -> dict:
    """参数校验失败（尚未接触网络）的统一结果。"""
    return fail(
        message,
        {
            "url": url,
            "error_code": error_code,
            "side_effect_state": "none",
            "truncated": False,
        },
    )


def _failure(
    message: str,
    error_code: str,
    *,
    url: str,
    final_url: str = "",
    **extra: object,
) -> dict:
    """构造失败结果，统一补齐 error_code / side_effect_state / truncated。"""
    data = {
        "url": url,
        "final_url": final_url or url,
        "error_code": error_code,
        "side_effect_state": "none",
        "truncated": bool(extra.pop("truncated", False)),
    }
    data.update(extra)
    return fail(message, data)


def _download(
    url: str,
    *,
    filename: str | None,
    max_bytes: int,
    overwrite: bool,
) -> dict:
    """执行下载（异常由 :func:`download_url` 兜底）。"""
    temp_path: str | None = None
    digest = hashlib.sha256()
    total = 0
    current_url = url
    final_url = url
    media_type = ""
    previous_scheme: str | None = None
    redirects = 0
    name = ""
    target_path: Path | None = None
    existed_before = False

    try:
        with httpx.Client(transport=_make_transport(), **_client_options()) as client:
            while True:
                # 每一跳（含首跳）都先校验目标，拒绝本机/内网/保留地址。
                target = _resolve_target(current_url, previous_scheme=previous_scheme)
                final_url = current_url
                with client.stream(
                    "GET",
                    _pinned_url(target),
                    headers={"Host": _host_header(target)},
                    extensions={"sni_hostname": target.host},
                ) as response:
                    media_type = _media_type(response.headers.get("content-type", ""))
                    status = response.status_code

                    if status in _REDIRECT_STATUSES:
                        # 手动跟随：每一跳都回到循环顶部重新校验，绝不交给 httpx。
                        location = (response.headers.get("location") or "").strip()
                        if not location:
                            raise _DownloadAbort(
                                f"跳转响应缺少 Location 头（{current_url}）",
                                "redirect_blocked",
                                reason="missing_location",
                                status_code=status,
                                target_url=current_url,
                            )
                        redirects += 1
                        if redirects > MAX_REDIRECTS:
                            raise _DownloadAbort(
                                f"重定向次数超过上限 {MAX_REDIRECTS}，已拒绝下载",
                                "redirect_blocked",
                                reason="too_many_redirects",
                                redirects=MAX_REDIRECTS,
                                status_code=status,
                                target_url=current_url,
                            )
                        try:
                            next_url = urljoin(current_url, location)
                        except ValueError as exc:
                            raise _DownloadAbort(
                                f"跳转 Location 无法解析：{exc}",
                                "redirect_blocked",
                                reason="invalid_location",
                                status_code=status,
                                target_url=current_url,
                            ) from None
                        previous_scheme = target.scheme
                        current_url = next_url
                        final_url = next_url
                        continue

                    if status < 200 or status >= 300:
                        reason = (response.reason_phrase or "").strip()
                        shown = f"HTTP {status}" + (f" {reason}" if reason else "")
                        raise _DownloadAbort(
                            f"下载失败：{shown}（{current_url}）",
                            "http_error",
                            status_code=status,
                        )

                    header_type = response.headers.get("content-type", "")
                    if _looks_html(header_type, b""):
                        raise _DownloadAbort(
                            "响应是 HTML 页面（可能是错误页/登录页），已拒绝保存为下载文件",
                            "html_error",
                            bytes_downloaded=0,
                        )

                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise _DownloadAbort(
                            f"响应过大：Content-Length {declared} 超过上限 {max_bytes} 字节",
                            "too_large",
                            max_bytes=max_bytes,
                            bytes_downloaded=0,
                            truncated=True,
                        )

                    name = (
                        _explicit_filename(filename)
                        if filename is not None
                        else _derive_filename(final_url)
                    )
                    target_path, existed_before = _target_for(name, overwrite=overwrite)

                    fd, temp_path = tempfile.mkstemp(
                        prefix=_TEMP_PREFIX,
                        suffix=_TEMP_SUFFIX,
                        dir=str(target_path.parent),
                    )
                    head = b""
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in response.iter_bytes(_CHUNK_SIZE):
                            if not chunk:
                                continue
                            if len(head) < _HTML_SNIFF_BYTES:
                                head = (head + chunk[: _HTML_SNIFF_BYTES])[
                                    :_HTML_SNIFF_BYTES
                                ]
                                if _looks_html(header_type, head):
                                    raise _DownloadAbort(
                                        "响应是 HTML 页面（可能是错误页/登录页），已拒绝保存为下载文件",
                                        "html_error",
                                        bytes_downloaded=total,
                                    )
                            total += len(chunk)
                            if total > max_bytes:
                                raise _DownloadAbort(
                                    f"响应超过大小上限 {max_bytes} 字节，已中止且未保存任何文件",
                                    "too_large",
                                    max_bytes=max_bytes,
                                    bytes_downloaded=total,
                                    truncated=True,
                                )
                            digest.update(chunk)
                            handle.write(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    break

        # 连接关闭后再落盘：避免响应收尾异常时把已完成的文件误报为失败。
        # 原子替换前再检查一次：下载期间若目标被并发创建，默认禁止覆盖的语义仍然成立。
        assert target_path is not None  # 成功分支一定已确定保存路径
        if not overwrite and target_path.exists():
            raise _DownloadAbort(
                f"文件已存在：{target_path.name}；如需覆盖请把 overwrite 设为 true",
                "exists",
                path=_relative(target_path),
                filename=name,
            )
        os.replace(temp_path, target_path)
        temp_path = None
    except _DownloadAbort as exc:
        _remove_quietly(temp_path)
        return _failure(
            exc.message,
            exc.error_code,
            url=url,
            final_url=final_url,
            content_type=media_type,
            **exc.extra,
        )
    except httpx.TimeoutException:
        _remove_quietly(temp_path)
        return _failure(
            f"下载超时（>{DOWNLOAD_TIMEOUT:g} 秒）：{url}",
            "timeout",
            url=url,
            final_url=final_url,
            content_type=media_type,
            bytes_downloaded=total,
        )
    except httpx.HTTPError as exc:
        _remove_quietly(temp_path)
        return _failure(
            f"下载失败：网络请求异常 {exc.__class__.__name__}: {exc}",
            "network_error",
            url=url,
            final_url=final_url,
            content_type=media_type,
            bytes_downloaded=total,
        )
    except OSError as exc:
        _remove_quietly(temp_path)
        return _failure(
            f"下载失败：文件写入异常 {exc.__class__.__name__}: {exc}",
            "io_error",
            url=url,
            final_url=final_url,
            content_type=media_type,
            bytes_downloaded=total,
        )
    except Exception as exc:  # noqa: BLE001 - 工具层不向内核抛栈
        _remove_quietly(temp_path)
        return _failure(
            f"下载失败：{exc.__class__.__name__}: {exc}",
            "internal_error",
            url=url,
            final_url=final_url,
            content_type=media_type,
            bytes_downloaded=total,
        )

    # os.replace 之后 temp_path 已置空；此时 target_path 一定存在。
    if temp_path is not None:  # pragma: no cover - 防御性分支
        _remove_quietly(temp_path)
        return _failure(
            "下载失败：临时文件未完成改名", "io_error", url=url, final_url=final_url
        )

    assert target_path is not None
    data = {
        "path": _relative(target_path),
        "url": url,
        "final_url": final_url,
        "bytes": total,
        "sha256": digest.hexdigest(),
        "content_type": media_type or "application/octet-stream",
        "filename": target_path.name,
        "truncated": False,
        "error_code": "",
        "side_effect_state": "overwritten" if existed_before else "created",
    }
    return ok(
        data,
        f"已下载 {target_path.name}（{total} 字节）到 artifacts/{target_path.name}",
    )


def download_url(params: dict) -> dict:
    """下载 http/https 资源到工作区的 ``artifacts/`` 目录。

    参数：params = {
        "url": str,                     # 必填，仅 http/https
        "filename": str（可选）,        # 仅文件名，不允许路径；省略时从 URL 推导
        "max_bytes": int（可选）,       # 默认 50 MiB，最多 200 MiB
        "overwrite": bool（可选）,      # 默认 False，已存在则失败
    }。
    返回：成功时 data = {"path", "url", "final_url", "bytes", "sha256",
          "content_type", "filename", "truncated", "error_code",
          "side_effect_state"}；失败时 data 带 error_code（invalid_scheme /
          invalid_path / exists / http_error / html_error / too_large /
          blocked_private_target / redirect_blocked / timeout /
          network_error / io_error 等）与 side_effect_state="none"，
          且不会留下半截文件。重定向最多跟随 ``MAX_REDIRECTS`` 跳，逐跳校验。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_url = checked.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return _invalid("url 必须是非空字符串", "invalid_url")
    url, invalid = _validate_url(raw_url)
    if invalid is not None:
        return invalid
    assert url is not None

    raw_filename = checked.get("filename")
    filename: str | None = None
    if raw_filename is not None:
        if not isinstance(raw_filename, str):
            return _invalid("filename 必须是字符串", "invalid_filename", url)
        try:
            filename = _explicit_filename(raw_filename)
        except _DownloadAbort as exc:
            return _failure(exc.message, exc.error_code, url=url)

    raw_max = checked.get("max_bytes")
    max_bytes = DEFAULT_MAX_BYTES
    if raw_max is not None:
        if isinstance(raw_max, bool) or not isinstance(raw_max, int):
            return _invalid("max_bytes 必须是整数", "invalid_max_bytes", url)
        if raw_max <= 0:
            return _invalid("max_bytes 必须大于 0", "invalid_max_bytes", url)
        if raw_max > MAX_DOWNLOAD_BYTES:
            return _invalid(
                f"max_bytes 不能超过 {MAX_DOWNLOAD_BYTES} 字节", "invalid_max_bytes", url
            )
        max_bytes = raw_max

    overwrite = checked.get("overwrite", False)
    if not isinstance(overwrite, bool):
        return _invalid("overwrite 必须是布尔值", "invalid_overwrite", url)

    # 先完成本地参数校验，再要求审批：非法请求不应弹出无意义的确认框。
    blocked = _permission_gate(url)
    if blocked is not None:
        return blocked

    return _download(
        url,
        filename=filename,
        max_bytes=max_bytes,
        overwrite=overwrite,
    )


__all__ = [
    "download_url",
    "DEFAULT_MAX_BYTES",
    "MAX_DOWNLOAD_BYTES",
    "DOWNLOAD_TIMEOUT",
]
