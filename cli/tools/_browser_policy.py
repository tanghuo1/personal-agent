"""受控浏览器常量、JS 注入脚本与 URL/origin 策略（browser_tool 拆分）。"""
from __future__ import annotations

import atexit
import base64
import binascii
import hashlib
import ipaddress
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import fail, ok, validate_params
from .invisible_chars import js_invisible_char_class
from agent import secrets as _secrets

# 页面正文 / 标题返回上限。工具级硬上限防止一次调用把上下文撑爆。
DEFAULT_MAX_CHARS = 4000
MAX_TEXT_CHARS = 20000
_MAX_TITLE_CHARS = 500
_MAX_SELECTOR_CHARS = 2000

# 超时（秒）。CDP 每次调用都受这些上限约束，Chrome 卡住不会挂死 CLI。
CDP_CALL_TIMEOUT = 10.0
CHROME_START_TIMEOUT = 25.0
# 启动阶段若持续观察到 Chrome 正在推进（进程活动/文件创建/中继推进），
# 安静超时按 CHROME_START_TIMEOUT 续期，但不超过这个硬上限。
CHROME_START_MAX_TIMEOUT = 90.0
# 启动探针：无响应时以同一请求 id 重发（只读、幂等），并周期性采样启动进展。
_CDP_STARTUP_PROBE_INTERVAL = 2.0
_CDP_STARTUP_TICK_INTERVAL = 0.2
NAVIGATION_TIMEOUT = 15.0
ACTION_SETTLE_TIMEOUT = 3.0
_POLL_INTERVAL = 0.05

# 唯一放行的页面地址族。localhost 只认字面量，不接受 ``localhost.evil``。
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_SCHEME = "http"
_DEFAULT_HTTP_PORT = 80
# 用户显式授权的 fixture origin（逗号分隔的 http://loopback:port）。
ORIGINS_ENV = "PERSONAL_AGENT_BROWSER_ORIGINS"
# M15：用户显式授权的真实网页域名（逗号分隔；默认空 = 只允许本地 fixture）。
REAL_ORIGINS_ENV = "BROWSER_ALLOWED_ORIGINS"
# F6：只有列在这里的真实域名允许 browser_fill / browser_click（默认空 = 一律拒绝）。
ACT_ORIGINS_ENV = "BROWSER_ACT_ORIGINS"
# F6：持久 profile 开关（DATA_DIR/browser-profile/；默认关 = 临时 profile）。
PERSISTENT_PROFILE_ENV = "BROWSER_PERSISTENT_PROFILE"
_ACT_ORIGIN_INVALID = "browser_act_origins_invalid"
_NODE_ENV = "BROWSER_TOOL_NODE"
_CDP_HELPER_NAME = "cdp_pipe_proxy.mjs"
# Python <-> Node helper 的帧分隔符（与 Chrome fd3/fd4 相同）。
_CDP_FRAME_SEPARATOR = b"\x00"
_MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
_SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_PATTERN = re.compile(rf"^(?:{_DOMAIN_LABEL}\.)+{_DOMAIN_LABEL}$")

# 人工处理标记：命中任意一组就拒绝自动点击/填写（真实页面上 open/read 也转人工）。
_MARKER_GROUPS: dict[str, tuple[str, ...]] = {
    "captcha": (
        "captcha",
        "recaptcha",
        "hcaptcha",
        "verify you are human",
        "i'm not a robot",
        "i am not a robot",
        "验证码",
        "人机验证",
        "安全验证",
        "滑块验证",
    ),
    "login": (
        "sign in",
        "log in",
        "login",
        "password",
        "two-factor",
        "2fa",
        "one-time code",
        "verification code",
        "登录",
        "登陆",
        "账号登录",
        "二次验证",
    ),
    "payment": (
        "payment",
        "credit card",
        "card number",
        "cvv",
        "billing",
        "checkout",
        "pay now",
        "purchase",
        "支付",
        "付款",
        "结账",
        "收银台",
        "银行卡",
    ),
}

# 允许填写的非密码输入类型（input.type 为空等价于 text）。
_TEXT_INPUT_TYPES = frozenset({"", "text", "search", "email", "tel", "url", "number"})


_JS_PAGE_INFO = r"""
(() => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  let text = '';
  try {
    text = clean(document.body ? document.body.innerText : document.documentElement.innerText);
  } catch (error) {
    text = '';
  }
  return {
    title: String(document.title || ''),
    url: String(location.href || ''),
    text: text,
    ready: String(document.readyState || ''),
  };
})()
"""

_JS_PAGE_TEXT = r"""
(() => {
  let visible = '';
  let markup = '';
  try { visible = document.body ? document.body.innerText : ''; } catch (error) { visible = ''; }
  try { markup = document.documentElement ? document.documentElement.innerHTML : ''; } catch (error) { markup = ''; }
  return (String(visible) + ' ' + String(markup)).toLowerCase().slice(0, 400000);
})()
"""

_JS_CLICK = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  if (typeof element.click !== 'function') { return {ok: false, reason: 'not_clickable'}; }
  try { element.scrollIntoView({block: 'center', inline: 'center'}); } catch (error) {}
  // 异步触发：点击可能立即销毁执行上下文（表单导航），先让 CDP 拿到返回值。
  setTimeout(() => { try { element.click(); } catch (error) {} }, 0);
  return {ok: true, tag: String(element.tagName || '').toLowerCase()};
})()
"""

_JS_CLICK_INSPECT_TEMPLATE = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  const tag = String(element.tagName || '').toLowerCase();
  const isButton = tag === 'button' || tag === 'input';
  const type = isButton ? String(element.type || '').toLowerCase() : '';
  const attr = (name) => (typeof element.getAttribute === 'function' ? element.getAttribute(name) : '');
  const stripZeroWidth = (value) => String(value || '')
    .replace(/__INVISIBLE_CHAR_CLASS__/gu, '');
  // A7：匹配前先做 NFKC 规范化，全角写法（如 Ｓｅｎｄ）还原成半角再判断。
  // 第五轮 A7：去掉零宽/Cf/变体选择符，并去掉两个中文字符之间的空白。
  // 第六轮 A7：两个中文字符之间的「·」「•」「・」与空白一样去掉；每个字段各截 200 字。
  // 第七轮 A6：不可见字符表统一由 tools.invisible_chars 生成（Cf + 组合符/变体选择符/填充符）。
  const normalizeField = (value) => {
    const stripped = stripZeroWidth(value);
    const normalized = typeof stripped.normalize === 'function' ? stripped.normalize('NFKC') : stripped;
    const compacted = normalized.replace(
      /([\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF])[\s\u00B7\u2022\u30FB]+(?=[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF])/g,
      '$1'
    );
    return compacted.replace(/\s+/g, ' ').trim().slice(0, 200);
  };
  const textFields = [
    element.innerText, element.textContent, element.value, attr('aria-label'), attr('title')
  ].map((part) => normalizeField(part)).filter((part) => part !== '');
  // 第六轮 A7：五个字段各自匹配（各截 200 字），任一命中即拦，不再拼接后截断。
  const matchesSubmitLike = (value) => {
    const text = value;
    const submitLike = /(提交|支付|付款|下单|下單|购买|購買|结账|結賬|結帳|结算|立即支付|去支付|确认支付|確認支付|确认下单|確認下單|发送|發送|确认|確認|保存|儲存|确定|確定|发布|發布|發佈|删除|刪除|转账|轉賬|轉帳|submit|\bsend\b|\bconfirm\b|\bsave\b|\bdelete\b|\bpublish\b|\btransfer\b|\bpay\b|purchase|\bbuy\b|\border\b|checkout|place order)/i.test(text);
    return submitLike;
  };
  const matchedField = textFields.find((value) => matchesSubmitLike(value));
  const text = matchedField !== undefined ? matchedField : (textFields[0] || '');
  const submitLike = matchedField !== undefined;
  const isSubmit = isButton && (type === 'submit' || type === 'image');
  let form = null;
  try {
    form = element.form || (typeof element.closest === 'function' ? element.closest('form') : null);
  } catch (error) { form = null; }
  const paymentPattern = /(card|cc-num|cvv|cvc|csc|expir|credit|银行卡|信用卡|卡号|有效期|支付密码|支付|payment)/i;
  let formHasPaymentFields = false;
  if (form && typeof form.querySelectorAll === 'function') {
    const fields = form.querySelectorAll('input, select, textarea');
    for (const field of fields) {
      if (field === element) continue;
      const blob = [
        field.getAttribute('name'), field.getAttribute('id'), field.getAttribute('placeholder'),
        field.getAttribute('autocomplete'), field.getAttribute('aria-label'), field.getAttribute('type')
      ].filter(Boolean).join(' ');
      if (paymentPattern.test(blob)) { formHasPaymentFields = true; break; }
    }
  }
  const needsHuman = Boolean(submitLike || (isSubmit && (formHasPaymentFields || !text)));
  const reason = needsHuman
    ? (submitLike ? 'submit_like_text' : 'submit_with_payment_fields')
    : '';
  return {
    ok: true,
    tag: tag,
    type: type,
    text: text,
    isSubmit: Boolean(isSubmit),
    formHasPaymentFields: Boolean(formHasPaymentFields),
    needsHuman: needsHuman,
    reason: reason
  };
})()
"""
# 模板仍只保留一个 %s（供 % json.dumps(selector) 填充），不可见字符类在此一次性嵌入。
_JS_CLICK_INSPECT = _JS_CLICK_INSPECT_TEMPLATE.replace(
    "__INVISIBLE_CHAR_CLASS__", js_invisible_char_class()
)

_JS_ELEMENT_TEXT = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, text: ''}; }
  if (!element) { return {ok: false, text: ''}; }
  const text = String(
    element.innerText || element.textContent || element.value ||
    element.getAttribute('aria-label') || element.getAttribute('title') || ''
  ).replace(/\s+/g, ' ').trim().slice(0, 200);
  return {ok: true, text: text};
})()
"""

_JS_FILL = r"""
(() => {
  const selector = %s;
  const text = %s;
  const allowPassword = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  const tag = String(element.tagName || '').toLowerCase();
  const isTextarea = tag === 'textarea';
  const isInput = tag === 'input';
  if (!isInput && !isTextarea) { return {ok: false, reason: 'not_text_input'}; }
  const inputType = isInput ? String(element.type || '').toLowerCase() : '';
  if (inputType === 'password' && !allowPassword) { return {ok: false, reason: 'password_field'}; }
  if (isInput && inputType !== 'password' && !%s.includes(inputType)) { return {ok: false, reason: 'not_text_input'}; }
  if (element.disabled || element.readOnly) { return {ok: false, reason: 'not_editable'}; }
  try { element.focus(); } catch (error) {}
  const prototype = isTextarea ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(prototype, 'value').set;
  setter.call(element, text);
  element.dispatchEvent(new Event('input', {bubbles: true}));
  element.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, tag: tag, type: inputType};
})()
"""


class _BrowserError(Exception):
    """浏览器层可读失败；``code`` 映射到结果的 error_code。"""

    def __init__(self, message: str, code: str = "browser_error", **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.extra = extra


# ---------------------------------------------------------------------------
# URL 策略
# ---------------------------------------------------------------------------
_OriginKey = tuple[str, str, int]
_ORIGIN_UNCONFIGURED = "browser_origins_unconfigured"
_ORIGIN_INVALID = "browser_origins_invalid"
_REAL_ORIGIN_INVALID = "browser_allowed_origins_invalid"


def _origin_key(parsed: Any) -> _OriginKey | None:
    """把已解析 URL 归一为 ``(scheme, host, port)``；非法输入返回 None。"""
    try:
        if parsed.scheme.lower() != _ALLOWED_SCHEME:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        host = parsed.hostname
        if not host or host not in _ALLOWED_HOSTS:
            return None
        port = parsed.port
    except (AttributeError, ValueError, TypeError):
        return None
    if port is None:
        port = _DEFAULT_HTTP_PORT
    if not (1 <= port <= 65535):
        return None
    return (_ALLOWED_SCHEME, host.lower(), port)


def _url_origin(url: str) -> _OriginKey | None:
    """归一任意 http/https URL 为 ``(scheme, host, port)``（不限制回环）。"""
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        host = parsed.hostname
        if not host:
            return None
        port = parsed.port
    except (AttributeError, ValueError, TypeError):
        return None
    if port is None:
        port = 443 if scheme == "https" else _DEFAULT_HTTP_PORT
    if not (1 <= port <= 65535):
        return None
    return (scheme, host.lower(), port)


def _configured_origins() -> frozenset[_OriginKey]:
    """读取用户显式授权的 fixture origin 列表；未配置/非法时抛可读错误。"""
    raw = os.environ.get(ORIGINS_ENV, "")
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if not entries:
        raise _BrowserError(
            f"浏览器 fixture origin 未配置：请在环境变量 {ORIGINS_ENV} 中设置逗号分隔的"
            "精确 origin，例如 http://127.0.0.1:8765；本工具不再接受任意回环端口，"
            "也不会回退到宽松白名单。",
            _ORIGIN_UNCONFIGURED,
        )
    origins: set[_OriginKey] = set()
    for entry in entries:
        try:
            parsed = urlsplit(entry)
            port = parsed.port
        except ValueError as exc:
            raise _BrowserError(
                f"{ORIGINS_ENV} 中的 origin {entry!r} 非法：{exc}；"
                "每一项必须是 http://<loopback>:<显式端口>。",
                _ORIGIN_INVALID,
            ) from None
        if (
            parsed.scheme.lower() != _ALLOWED_SCHEME
            or parsed.username is not None
            or parsed.password is not None
            or parsed.hostname not in _ALLOWED_HOSTS
            or port is None
            or not (1 <= port <= 65535)
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise _BrowserError(
                f"{ORIGINS_ENV} 中的 origin {entry!r} 非法；只接受精确的 "
                "http://127.0.0.1:<端口>、http://localhost:<端口> 或 "
                "http://[::1]:<端口>（必须显式写端口，不能带路径/查询/凭据）。",
                _ORIGIN_INVALID,
            )
        origins.add((_ALLOWED_SCHEME, parsed.hostname.lower(), port))
    return frozenset(origins)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _parse_real_origin_entry(entry: str) -> list[_OriginKey]:
    """解析 BROWSER_ALLOWED_ORIGINS 的一项为具体 origin 元组列表。

    接受 ``example.com``（同时匹配 http:80 与 https:443）、
    ``https://example.com``（仅 https:443）、``example.com:8443``（两种协议该端口）
    或 ``https://example.com:8443``。拒绝通配符、IP 字面量、回环主机、
    内嵌凭据、路径/查询/片段。
    """
    raw = entry.strip()
    candidate = raw if "://" in raw else "//" + raw
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 非法：{exc}；"
            "每一项应为 example.com、https://example.com 或 https://example.com:8443。",
            _REAL_ORIGIN_INVALID,
        ) from None
    scheme = parsed.scheme.lower()
    if scheme and scheme not in ("http", "https"):
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 非法；协议只允许 http/https。",
            _REAL_ORIGIN_INVALID,
        )
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.hostname is None
    ):
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 非法；不能带凭据、路径、查询或片段。",
            _REAL_ORIGIN_INVALID,
        )
    host = parsed.hostname.lower()
    if (
        not host.isascii()
        or host in _ALLOWED_HOSTS
        or _is_ip_literal(host)
        or "*" in host
        or not _DOMAIN_PATTERN.fullmatch(host)
    ):
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 非法；只接受真实域名"
            "（例如 example.com 或 https://example.com:8443），不接受通配符、"
            "IP 字面量或本地回环主机。",
            _REAL_ORIGIN_INVALID,
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 端口非法：{exc}",
            _REAL_ORIGIN_INVALID,
        ) from None
    if port is not None and not (1 <= port <= 65535):
        raise _BrowserError(
            f"{REAL_ORIGINS_ENV} 中的域名 {entry!r} 端口越界：{port}",
            _REAL_ORIGIN_INVALID,
        )
    if scheme:
        default_port = 443 if scheme == "https" else _DEFAULT_HTTP_PORT
        return [(scheme, host, port if port is not None else default_port)]
    if port is not None:
        return [("http", host, port), ("https", host, port)]
    return [("http", host, _DEFAULT_HTTP_PORT), ("https", host, 443)]


def _parse_act_origin_entry(entry: str) -> list[_OriginKey]:
    """解析 BROWSER_ACT_ORIGINS 的一项（与 ALLOWED 同一口径，错误码独立）。"""
    try:
        return _parse_real_origin_entry(entry)
    except _BrowserError as exc:
        raise _BrowserError(
            exc.message.replace(REAL_ORIGINS_ENV, ACT_ORIGINS_ENV),
            _ACT_ORIGIN_INVALID,
        ) from None


def _configured_real_origins() -> frozenset[_OriginKey]:
    """读取 M15 真实网页域名白名单；默认空 = 不允许任何真实域名。"""
    raw = os.environ.get(REAL_ORIGINS_ENV, "")
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if not entries:
        return frozenset()
    origins: set[_OriginKey] = set()
    for entry in entries:
        origins.update(_parse_real_origin_entry(entry))
    return frozenset(origins)


def _configured_act_origins() -> frozenset[_OriginKey]:
    """F6：允许 click/fill 的真实域名白名单；默认空 = 一律拒绝。"""
    raw = os.environ.get(ACT_ORIGINS_ENV, "")
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if not entries:
        return frozenset()
    origins: set[_OriginKey] = set()
    for entry in entries:
        origins.update(_parse_act_origin_entry(entry))
    return frozenset(origins)


def _configured_all_real_origins() -> frozenset[_OriginKey]:
    """可访问的真实域名：ALLOWED（只读）∪ ACT（允许交互）。"""
    origins = set(_configured_real_origins())
    origins.update(_configured_act_origins())
    return frozenset(origins)


def _act_origin_allows(url: Any) -> bool:
    """URL 是否为 BROWSER_ACT_ORIGINS 明确列出的真实域名 origin。"""
    if not _is_real_domain_url(url):
        return False
    try:
        act_origins = _configured_act_origins()
    except _BrowserError:
        return False
    origin = _url_origin(url)
    return origin is not None and origin in act_origins


def _url_uses_act_origin(url: Any) -> bool:
    """该真实域名 URL 是否在 ACT 白名单内（配置非法时按不在处理）。"""
    return _act_origin_allows(url)


def _is_real_domain_url(url: Any) -> bool:
    """URL 是否指向非回环真实域名（用于只读/强制确认判断）。"""
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if not host:
        return False
    return host.lower() not in _ALLOWED_HOSTS


def _origin_failure(exc: _BrowserError) -> dict:
    return _invalid_url(exc.message, exc.code, origins_env=ORIGINS_ENV)


def check_url_policy(raw_url: Any) -> dict | None:
    """校验页面 URL；允许返回 None，拒绝返回可直接使用的 ``fail`` 结果。

    本地 fixture 仍只接受用户通过 ``PERSONAL_AGENT_BROWSER_ORIGINS`` 显式授权的
    精确 ``http://<loopback>:<port>``；真实域名只接受 ``BROWSER_ALLOWED_ORIGINS``
    中显式配置的域名（默认空 = 全部拒绝）。
    """
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return _invalid_url("url 必须是非空的 http 地址", "invalid_url")
    if len(url) > 4096 or any(ord(char) < 0x20 or char.isspace() for char in url):
        return _invalid_url("url 含空白/控制字符或长度超限，已拒绝", "invalid_url")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        return _invalid_url(f"URL 解析失败：{exc}", "invalid_url")

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return _invalid_url(
            f"仅允许用户授权的 http/https 地址，已拒绝 {scheme or '无协议'}://",
            "invalid_scheme",
            url=url,
        )
    if parsed.username is not None or parsed.password is not None:
        return _invalid_url("URL 不允许内嵌用户名/密码，已拒绝", "credentials_not_allowed", url=url)
    host = parsed.hostname
    if not host:
        return _invalid_url("URL 缺少主机名，已拒绝", "invalid_url", url=url)
    try:
        port = parsed.port
    except ValueError as exc:
        return _invalid_url(f"URL 端口非法：{exc}", "invalid_url", url=url)
    if port is not None and not (1 <= port <= 65535):
        return _invalid_url(f"URL 端口越界：{port}", "invalid_url", url=url)

    if host in _ALLOWED_HOSTS:
        if scheme != _ALLOWED_SCHEME:
            return _invalid_url(
                f"仅允许用户授权的本地 http fixture 地址，已拒绝 {scheme or '无协议'}://",
                "invalid_scheme",
                url=url,
            )
        try:
            origins = _configured_origins()
        except _BrowserError as exc:
            return _origin_failure(exc)
        origin = _origin_key(parsed)
        if origin is None or origin not in origins:
            allowed = ", ".join(
                f"http://{'[' + host + ']' if ':' in host else host}:{origin_port}"
                for _scheme, host, origin_port in sorted(origins)
            )
            return _invalid_url(
                f"origin {scheme}://{host}:{port or _DEFAULT_HTTP_PORT} 不在用户授权的 "
                f"fixture 列表内；已配置：{allowed}。请让用户把该精确 origin 加入 "
                f"{ORIGINS_ENV} 后再试。",
                "origin_not_allowed",
                url=url,
                origins_env=ORIGINS_ENV,
            )
        return None

    try:
        real_origins = _configured_all_real_origins()
    except _BrowserError as exc:
        env_name = ACT_ORIGINS_ENV if exc.code == _ACT_ORIGIN_INVALID else REAL_ORIGINS_ENV
        return _invalid_url(exc.message, exc.code, url=url, origins_env=env_name)
    origin = _url_origin(url)
    if origin is None or origin not in real_origins:
        if not real_origins:
            reason = (
                f"外部主机/IP 字面量 {host!r} 不在本地 fixture 范围内，且 "
                f"{REAL_ORIGINS_ENV} 未配置（默认空 = 只允许本地 fixture），已拒绝"
            )
        else:
            allowed = ", ".join(
                f"{item_scheme}://{'[' + item_host + ']' if ':' in item_host else item_host}"
                f":{item_port}"
                for item_scheme, item_host, item_port in sorted(real_origins)
            )
            reason = (
                f"外部主机 {host!r} 不在 {REAL_ORIGINS_ENV} 授权的域名列表内；"
                f"已配置：{allowed}。请让用户把该域名加入环境变量后再试"
            )
        return _invalid_url(
            reason,
            "url_not_allowed",
            url=url,
            origins_env=REAL_ORIGINS_ENV,
        )
    return None


def _invalid_url(message: str, error_code: str, **extra: Any) -> dict:
    data: dict[str, Any] = {
        "error_code": error_code,
        "side_effect_state": "none",
        "truncated": False,
        "untrusted_content": False,
    }
    data.update(extra)
    return fail(message, data)


def _allowed_network_url(url: str) -> bool:
    """CDP Fetch 拦截用：网络请求必须匹配授权 fixture origin 或真实域名白名单。"""
    try:
        origins = _configured_origins()
    except _BrowserError:
        origins = frozenset()
    try:
        real_origins = _configured_all_real_origins()
    except _BrowserError:
        real_origins = frozenset()
    origin = _url_origin(url)
    return origin is not None and (origin in origins or origin in real_origins)


def _host_resolver_rules() -> str:
    """只解析本地回环与已授权真实域名；其余 DNS 一律失败。"""
    rules = ["MAP * ~NOTFOUND", "EXCLUDE 127.0.0.1", "EXCLUDE localhost"]
    try:
        real_origins = _configured_all_real_origins()
    except _BrowserError:
        real_origins = frozenset()
    seen: set[str] = set()
    for _scheme, host, _port in sorted(real_origins):
        if host in seen:
            continue
        seen.add(host)
        rules.append(f"EXCLUDE {host}")
    return ", ".join(rules)


# ---------------------------------------------------------------------------
# Chrome 定位 / CDP 客户端
# ---------------------------------------------------------------------------
def _find_chrome() -> str | None:
    """返回 Chrome 可执行文件路径；不存在时返回 None。"""
    override = os.environ.get("BROWSER_TOOL_CHROME") or os.environ.get("CHROME_PATH")
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
    candidates: list[Path] = []
    if sys.platform.startswith("win"):
        for root in (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ):
            if root:
                candidates.append(Path(root) / "Google/Chrome/Application/chrome.exe")
    elif sys.platform == "darwin":
        candidates.append(
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        )
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    if sys.platform.startswith("win"):
        for name in ("chrome", "chrome.exe", "chromium", "chromium.exe"):
            found = shutil.which(name)
            if found:
                return found
    return None


def chrome_available() -> bool:
    """本机是否存在可用的 Chrome（tests 与启动前检查共用）。"""
    return _find_chrome() is not None


def _chrome_missing_message() -> str:
    return (
        "未找到可用的 Chrome，无法启动本地浏览器。已查找 Windows 的 "
        "PROGRAMFILES/PROGRAMFILES(X86)/LOCALAPPDATA 下 Google\\Chrome\\Application\\"
        "chrome.exe 以及 PATH 中的 chrome/chromium；可用环境变量 "
        "BROWSER_TOOL_CHROME 指定 chrome.exe 的绝对路径。"
    )
