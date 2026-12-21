"""浏览器动作审批预检、页面求值与错误辅助（browser_tool 拆分）。"""
from __future__ import annotations

from . import _browser_state
from .path_safety import workspace_base_path
from ._browser_policy import (
    ACTION_SETTLE_TIMEOUT,
    ACT_ORIGINS_ENV,
    CDP_CALL_TIMEOUT,
    DEFAULT_MAX_CHARS,
    MAX_TEXT_CHARS,
    Path,
    _BrowserError,
    _JS_CLICK_INSPECT,
    _JS_ELEMENT_TEXT,
    _JS_PAGE_INFO,
    _JS_PAGE_TEXT,
    _MARKER_GROUPS,
    _MAX_SELECTOR_CHARS,
    _SCREENSHOT_NAME_RE,
    _act_origin_allows,
    _allowed_network_url,
    _is_real_domain_url,
    fail,
    json,
    time,
)


def _max_chars(raw: Any) -> int:
    if raw is None:
        return DEFAULT_MAX_CHARS
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _BrowserError("max_chars 必须是正整数", "invalid_params")
    if raw < 1:
        raise _BrowserError("max_chars 必须 ≥ 1", "invalid_params")
    return min(raw, MAX_TEXT_CHARS)


def _bounded(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _evaluate(cdp: _CDP, expression: str, timeout: float = CDP_CALL_TIMEOUT) -> Any:
    result = cdp.call(
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": False},
        timeout=timeout,
    )
    if result.get("exceptionDetails"):
        detail = result["exceptionDetails"].get("text") or "页面脚本异常"
        raise _BrowserError(f"页面求值失败：{detail}", "javascript_error")
    payload = result.get("result") or {}
    if payload.get("subtype") == "error":
        raise _BrowserError("页面求值返回 Error 对象", "javascript_error")
    return payload.get("value")


def _page_info(cdp: _CDP, timeout: float = CDP_CALL_TIMEOUT) -> dict[str, Any]:
    """读取当前页标题/URL/可见文本；导航中断的上下文销毁会短暂重试。"""
    deadline = time.monotonic() + timeout
    last_error: _BrowserError | None = None
    while time.monotonic() < deadline:
        try:
            value = _evaluate(cdp, _JS_PAGE_INFO, timeout=max(0.5, deadline - time.monotonic()))
            if isinstance(value, dict):
                return {
                    "title": str(value.get("title") or ""),
                    "url": str(value.get("url") or ""),
                    "text": str(value.get("text") or ""),
                    "ready": str(value.get("ready") or ""),
                }
        except _BrowserError as exc:
            last_error = exc
            if exc.code not in ("context_destroyed", "cdp_error", "timeout"):
                raise
        # 借一次 pump 处理排队中的 Fetch 事件，避免导航请求一直暂停。
        cdp.pump(min(0.1, max(0.0, deadline - time.monotonic())))
    if last_error is not None:
        raise last_error
    raise _BrowserError("读取页面信息超时", "timeout")


def _pump_until(
    cdp: _CDP, deadline: float, start_loads: int, blocked_before: int
) -> None:
    while time.monotonic() < deadline:
        if cdp.load_events > start_loads or len(cdp.blocked_documents) > blocked_before:
            return
        cdp.pump(min(0.2, max(0.0, deadline - time.monotonic())))


def _wait_navigation(
    cdp: _CDP, start_loads: int, blocked_before: int, timeout: float
) -> None:
    _pump_until(cdp, time.monotonic() + timeout, start_loads, blocked_before)
    # 给尚未送达的 load / blocked 事件一点时间；随后以实际 URL 判定。
    grace = time.monotonic() + 0.3
    while time.monotonic() < grace:
        if cdp.load_events > start_loads or len(cdp.blocked_documents) > blocked_before:
            break
        cdp.pump(0.05)


def _require_page(session: _BrowserSession) -> _CDP:
    cdp = session.cdp
    if cdp is None:
        raise _BrowserError("浏览器页面不可用，请重新调用 browser_open", "no_page")
    return cdp


# ---------------------------------------------------------------------------
# 权限闸门（第二层；第一层是 registry.check_tool_permission）
# ---------------------------------------------------------------------------
def _approved(tool_name: str) -> bool:
    try:
        from tools.registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时保守拒绝
        return False
    try:
        return bool(is_tool_call_approved(tool_name))
    except Exception:  # noqa: BLE001
        return False


def _permission_gate(
    tool_name: str,
    *,
    confirm_required: bool,
    **extra: Any,
) -> dict | None:
    try:
        from agent import config as _config

        mode = str(_config.get_permission_mode())
        readonly = _config.PERMISSION_MODE_READONLY
        ask = _config.PERMISSION_MODE_ASK
    except Exception:  # noqa: BLE001 - 配置不可用按最保守的 ask 处理
        mode, readonly, ask = "ask", "readonly", "ask"

    if mode == readonly:
        data = {
            "tool": tool_name,
            "error_code": "permission_denied",
            "permission_blocked": "readonly",
            "side_effect_state": "none",
            "truncated": False,
            "untrusted_content": False,
        }
        data.update(extra)
        return fail(
            f"当前为只读模式（PERMISSION_MODE=readonly），{tool_name} 被拒绝；"
            "如需操作本地浏览器请让用户切换权限模式（ask 或 auto）。",
            data,
        )
    if mode == ask and confirm_required and not _approved(tool_name):
        data = {
            "needs_confirmation": True,
            "action": tool_name,
            "tool": tool_name,
            "permission_mode": "ask",
            "error_code": "needs_confirmation",
            "side_effect_state": "none",
            "truncated": False,
            "untrusted_content": False,
        }
        data.update(extra)
        return {
            "ok": False,
            "data": data,
            "message": (
                f"需要用户确认后才能执行 {tool_name}；请把选择器与页面地址告知用户，"
                "等待用户在终端/界面作出决定；不要自行补 confirm 或重试"
            ),
        }
    return None


# ---------------------------------------------------------------------------
# 页面动作辅助
# ---------------------------------------------------------------------------
def _marker_hits(text: str) -> list[str]:
    """纯函数：返回文本/标记里命中的 CAPTCHA/登录/支付组。"""
    lowered = str(text or "").lower()
    hits: list[str] = []
    for group, markers in _MARKER_GROUPS.items():
        for marker in markers:
            if marker in lowered:
                hits.append(f"{group}:{marker}")
    return sorted(set(hits))


def _detect_markers(cdp: _CDP) -> list[str]:
    """返回命中的 CAPTCHA/登录/支付标记；读取失败按失败关闭处理。"""
    try:
        raw = _evaluate(cdp, _JS_PAGE_TEXT)
    except _BrowserError as exc:
        raise _BrowserError(
            f"无法检查页面是否含人工处理标记：{exc.message}", "page_inspection_failed"
        ) from None
    return _marker_hits(str(raw or ""))


_FILL_2FA_TOKENS = (
    "two-factor",
    "2fa",
    "one-time code",
    "verification code",
    "二次验证",
)


def _marker_hits_for_fill(text: str) -> list[str]:
    """F6：browser_fill 的标记过滤。

    F6 允许在登录页填写凭据（密码框只能通过 value_secret），所以仅由普通
    「login/sign in/登录」字样或 password 属性触发的标记不再阻止填写；
    CAPTCHA、支付与二次验证（2FA）标记仍然硬停 needs_human。
    """
    hits = _marker_hits(text)
    filtered: list[str] = []
    for hit in hits:
        if hit.startswith("login:"):
            lowered = hit.lower()
            if not any(token in lowered for token in _FILL_2FA_TOKENS):
                continue
        filtered.append(hit)
    return filtered


def _detect_fill_markers(cdp: _CDP) -> list[str]:
    """F6：复用 _detect_markers 的 hard-stop 检测，再过滤普通登录标记。"""
    hits = _detect_markers(cdp)
    filtered: list[str] = []
    for hit in hits:
        if hit.startswith("login:"):
            lowered = hit.lower()
            if not any(token in lowered for token in _FILL_2FA_TOKENS):
                continue
        filtered.append(hit)
    return filtered


def _real_page_url(session: "_BrowserSession | None") -> str:
    """尽量取当前会话的页面地址（优先已记录的 last_url）。"""
    if session is None:
        return ""
    if session.last_url:
        return session.last_url
    cdp = session.cdp
    if cdp is None:
        return ""
    try:
        return str(_page_info(cdp, timeout=ACTION_SETTLE_TIMEOUT).get("url") or "")
    except _BrowserError:
        return ""


def _bounded_preview_text(value: Any, limit: int = 200) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text[:limit]


def _inspect_element_text(selector: str) -> str:
    """只读查询目标元素文本（审批卡片用）；失败返回空串，绝不抛错。"""
    if not selector:
        return ""
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        if session is None or session.cdp is None:
            return ""
        try:
            outcome = _evaluate(
                session.cdp,
                _JS_ELEMENT_TEXT % json.dumps(selector),
                timeout=min(CDP_CALL_TIMEOUT, 3.0),
            )
        except Exception:  # noqa: BLE001 - 预览查询失败不得影响审批
            return ""
    if isinstance(outcome, dict) and outcome.get("ok"):
        return _bounded_preview_text(outcome.get("text"))
    return ""


def approval_preview(name: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
    """F6：生成 browser_click / browser_fill 审批卡片预览。

    绝不解析 ``value_secret``：密码只显示 ``secret://`` 引用本身，明文永远
    不进审批卡片。字段：页面 URL、目标元素文本、选择器、要填的值。
    """
    if name not in ("browser_click", "browser_fill"):
        return None
    values = params if isinstance(params, dict) else {}
    raw_selector = values.get("selector")
    selector = raw_selector.strip() if isinstance(raw_selector, str) else ""
    if len(selector) > _MAX_SELECTOR_CHARS:
        selector = selector[:_MAX_SELECTOR_CHARS]
    with _browser_state._SESSION_LOCK:
        url = _real_page_url(_browser_state._SESSION)
    element_text = _inspect_element_text(selector)
    preview: dict[str, Any] = {
        "kind": "browser_act",
        "tool": name,
        "action": name,
        "selector": selector,
        "url": _bounded_preview_text(url, 500),
        "elementText": element_text,
    }
    if name == "browser_fill":
        raw_secret = values.get("value_secret")
        if isinstance(raw_secret, str) and raw_secret.strip():
            preview["value"] = _bounded_preview_text(raw_secret, 200)
            preview["secretRef"] = _bounded_preview_text(raw_secret, 200)
        else:
            text = values.get("text")
            preview["value"] = _bounded_preview_text(text if isinstance(text, str) else "", 200)
    return preview


def _submit_needs_human(
    selector: str, outcome: dict[str, Any], *, url: str = ""
) -> dict:
    """F6：提交/支付/下单类按钮硬规则——停在提交前，不点击。"""
    text = _bounded_preview_text(outcome.get("text"))
    reason = str(outcome.get("reason") or "submit_button")
    data: dict[str, Any] = {
        "tool": "browser_click",
        "needs_human": True,
        "error_code": "needs_human",
        "reason": "submit_button",
        "submit_reason": reason,
        "markers": [f"submit:{reason}"],
        "selector": selector,
        "button_text": text,
        "form_has_payment_fields": bool(outcome.get("formHasPaymentFields")),
        "url": url,
        "side_effect_state": "none",
        "truncated": False,
        "untrusted_content": True,
    }
    return fail(
        "检测到提交/支付/下单类按钮（"
        f"按钮文本={text!r}，{reason}），按「停在提交前」硬规则已拒绝自动点击；"
        "请让用户亲自检查并提交。",
        data,
    )


def _preflight_click_denial(selector: str) -> dict | None:
    """F6：点击前的只读检查；命中提交/支付/下单类按钮立即 needs_human。"""
    if not selector:
        return None
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        if session is None or session.cdp is None:
            return None
        try:
            outcome = _evaluate(
                session.cdp,
                _JS_CLICK_INSPECT % json.dumps(selector),
                timeout=CDP_CALL_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - 预检异常交给后续正常流程/错误
            return None
        if not isinstance(outcome, dict) or not outcome.get("ok"):
            return None
        if not outcome.get("needsHuman"):
            return None
        return _submit_needs_human(selector, outcome, url=_real_page_url(session))


def preflight_action_denial(name: str, params: dict[str, Any] | None) -> dict | None:
    """全局权限闸门调用：分发前拦截 submit/pay/order 类点击（不含审批）。"""
    if name != "browser_click":
        return None
    values = params if isinstance(params, dict) else {}
    raw_selector = values.get("selector")
    if not isinstance(raw_selector, str) or not raw_selector.strip():
        return None
    if len(raw_selector.strip()) > _MAX_SELECTOR_CHARS:
        return None
    # 未列入 ACT_ORIGINS 的真实域名不预检 DOM，直接交给域名闸门拒绝。
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        if session is not None and session.cdp is not None:
            url = _real_page_url(session)
            if _is_real_domain_url(url) and not _act_origin_allows(url):
                return None
    try:
        return _preflight_click_denial(raw_selector.strip())
    except Exception:  # noqa: BLE001 - 预检失败交给 handler 正常报错
        return None


def act_origin_approval_denial(
    name: str, params: dict[str, Any] | None
) -> dict | None:
    """全局权限闸门调用：ACT_ORIGINS 真实域名上的 click/fill 任何模式都要审批。"""
    if name not in ("browser_click", "browser_fill"):
        return None
    values = params if isinstance(params, dict) else {}
    raw_selector = values.get("selector")
    selector = raw_selector.strip() if isinstance(raw_selector, str) else None
    with _browser_state._SESSION_LOCK:
        session = _browser_state._SESSION
        if session is None or session.cdp is None:
            return None
        url = _real_page_url(session)
        if not _is_real_domain_url(url):
            return None
        if not _act_origin_allows(url):
            return None
        return _real_domain_gate(name, session, selector=selector, params=values)


def _real_domain_gate(
    tool_name: str,
    session: "_BrowserSession",
    selector: str | None = None,
    params: dict[str, Any] | None = None,
) -> dict | None:
    """真实域名上的 click/fill 一律需要审批（任何权限模式都不自动交互）。

    - 域名在 ``BROWSER_ACT_ORIGINS`` 内：每次调用都需要真实用户/UI 审批；
      已获审批作用域（一次性）时放行给后续动作逻辑。
    - 未列入 ``BROWSER_ACT_ORIGINS``：保持 M15 只读阶段语义，一律拒绝。
    """
    url = _real_page_url(session)
    if not _is_real_domain_url(url):
        return None
    act_origin = _act_origin_allows(url)
    if act_origin and _approved(tool_name):
        return None
    approved = params if isinstance(params, dict) else {"selector": selector}
    preview = approval_preview(tool_name, approved) if act_origin else None
    data: dict[str, Any] = {
        "needs_confirmation": True,
        "action": tool_name,
        "tool": tool_name,
        "error_code": "needs_confirmation",
        "reason": (
            "browser_act_origin_requires_confirmation"
            if act_origin
            else "real_origin_requires_confirmation"
        ),
        "url": url,
        "permission_mode": "real_origin",
        "side_effect_state": "none",
        "truncated": False,
        "untrusted_content": True,
    }
    if selector is not None:
        data["selector"] = selector
    if preview is not None:
        data["preview"] = preview
        if preview.get("elementText"):
            data["element_text"] = preview["elementText"]
        if "value" in preview:
            data["value"] = preview["value"]
    if act_origin:
        message = (
            f"真实网页 {url} 在 {ACT_ORIGINS_ENV} 内；每次 {tool_name} 都必须经用户/UI "
            "明确审批（任何权限模式都不自动执行）。请把页面 URL、目标元素文本与要填的值"
            "告知用户并等待决定，不要自行补 confirm 或重试"
        )
    else:
        message = (
            f"真实网页上的 {tool_name} 需要确认，但当前域名未列入 {ACT_ORIGINS_ENV}"
            f"（默认空 = 不允许真实域名交互）；请让用户把精确域名加入 {ACT_ORIGINS_ENV} "
            "后再操作，不要自行补 confirm 或重试"
        )
    return {"ok": False, "data": data, "message": message}


def _workspace_root() -> Path:
    try:
        from agent import config as _config

        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except Exception:  # noqa: BLE001 - 配置不可用时回退当前目录
        pass
    return Path.cwd().resolve()


def _workspace_base() -> Path:
    """真实工作目录：截图默认落盘与相对路径展示的基准（全盘模式不是盘符根）。"""
    return workspace_base_path(_workspace_root())


def _screenshot_path(filename: Any) -> Path:
    root = _workspace_base()
    artifacts = root / "artifacts"
    if filename is None or (isinstance(filename, str) and not filename.strip()):
        name = f"browser-{time.strftime('%Y%m%d-%H%M%S')}.png"
    elif not isinstance(filename, str):
        raise _BrowserError("filename 必须是字符串", "invalid_params")
    else:
        name = filename.strip()
        if not name.lower().endswith(".png"):
            name = name + ".png"
        if (
            not _SCREENSHOT_NAME_RE.fullmatch(name)
            or "/" in name
            or "\\" in name
            or name in {".", ".."}
        ):
            raise _BrowserError(
                "filename 只能是 artifacts 目录内的简单文件名（字母/数字/._-，.png）",
                "invalid_params",
            )
    candidate = (artifacts / name).resolve()
    try:
        artifacts_root = artifacts.resolve()
        inside = candidate.is_relative_to(artifacts_root)
    except (OSError, ValueError):
        inside = False
    if not inside:
        raise _BrowserError("截图路径超出 artifacts 目录，已拒绝", "invalid_path")
    if candidate.exists():
        stem, suffix = candidate.stem, candidate.suffix
        for index in range(1, 1000):
            alt = candidate.with_name(f"{stem}-{index}{suffix}")
            if not alt.exists():
                candidate = alt
                break
    return candidate


def _needs_human(tool_name: str, markers: list[str], **extra: Any) -> dict:
    data: dict[str, Any] = {
        "tool": tool_name,
        "needs_human": True,
        "error_code": "needs_human",
        "markers": markers,
        "side_effect_state": "none",
        "truncated": False,
        "untrusted_content": True,
    }
    data.update(extra)
    return fail(
        f"页面出现 CAPTCHA/登录/支付等需要人工处理的标记（{', '.join(markers)}），"
        f"已拒绝自动执行 {tool_name}；请让用户亲自处理。",
        data,
    )


def _action_error(tool_name: str, reason: str, selector: str, **extra: Any) -> dict:
    mapping = {
        "invalid_selector": ("invalid_selector", "选择器语法无效或页面拒绝查询"),
        "not_found": ("invalid_selector", "页面上找不到匹配的元素"),
        "not_clickable": ("not_clickable", "匹配的元素不可点击"),
        "not_text_input": ("target_not_text_input", "目标不是可填写的文本输入框"),
        "not_editable": ("not_editable", "目标输入框已禁用或只读"),
        "password_field": ("password_field", "目标是密码框，已拒绝自动填写"),
    }
    error_code, description = mapping.get(reason, ("action_failed", f"动作失败：{reason}"))
    data: dict[str, Any] = {
        "tool": tool_name,
        "selector": selector,
        "error_code": error_code,
        "side_effect_state": "none",
        "truncated": False,
        "untrusted_content": True,
    }
    data.update(extra)
    if error_code in ("password_field",):
        data["needs_human"] = True
    return fail(f"{description}（selector={selector!r}）", data)


def _parse_selector(params: dict[str, Any]) -> tuple[str | None, dict | None]:
    selector = params.get("selector")
    if not isinstance(selector, str) or not selector.strip():
        return None, fail(
            "selector 必须是非空字符串",
            {"error_code": "invalid_params", "side_effect_state": "none"},
        )
    selector = selector.strip()
    if len(selector) > _MAX_SELECTOR_CHARS:
        return None, fail(
            f"selector 过长（最多 {_MAX_SELECTOR_CHARS} 字符）",
            {"error_code": "invalid_params", "side_effect_state": "none"},
        )
    return selector, None


def _check_final_url(session: _BrowserSession, *, blocked_before: int) -> None:
    """动作/导航后确认没有加载非回环文档。"""
    cdp = _require_page(session)
    if len(cdp.blocked_documents) > blocked_before:
        blocked = cdp.blocked_documents[blocked_before]
        raise _BrowserError(
            f"导航到非本地地址已被拦截：{blocked}", "navigation_blocked"
        )
    info = _page_info(cdp, timeout=ACTION_SETTLE_TIMEOUT)
    url = info["url"]
    if not _allowed_network_url(url):
        raise _BrowserError(
            f"当前页面地址不在本地 fixture 白名单内，已停止：{url}",
            "navigation_blocked",
        )


def _browser_failure(exc: _BrowserError, *, action_started: bool = False) -> dict:
    data: dict[str, Any] = {
        "error_code": exc.code,
        # 点击/填写一旦开始，后续检查失败无法排除已提交，必须按未知处理。
        "side_effect_state": "unknown" if action_started else "none",
        "retryable": False if action_started else True,
        "truncated": False,
        "untrusted_content": False,
    }
    data.update(exc.extra)
    return fail(exc.message, data)


# ---------------------------------------------------------------------------
# 工具入口
# ---------------------------------------------------------------------------
