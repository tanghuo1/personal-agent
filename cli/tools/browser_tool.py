"""B11：仅限已授权本地 fixture 的浏览器能力（Chrome DevTools Protocol）。

安全边界（全部由本模块强制，模型参数无法绕过）：

- 页面地址只允许用户通过 ``PERSONAL_AGENT_BROWSER_ORIGINS`` 显式授权的
  ``http://<loopback>:<port>`` 精确 origin（逗号分隔；回环主机 + 显式端口）；
  不再有“任意回环端口”通配。未配置时 ``browser_open`` 返回
  ``browser_origins_unconfigured``，绝不回退到宽松策略；内嵌凭据、非 http(s)、
  file://、外部域名与其它 IP 字面量一律拒绝；
- 每次导航与每个网络请求（文档、重定向、子资源）都经 CDP ``Fetch`` 复核
  **精确 origin**：未授权请求直接 ``failRequest``，因此 302/JS 跳转或页面内的
  子资源都无法接触未授权端口；
- Chrome 以 ``--headless`` 启动，使用临时 ``--user-data-dir``，并带
  ``--host-resolver-rules`` 阻断非回环 DNS；``--no-proxy-server`` 禁止环境代理；
- Chrome 只通过 ``--remote-debugging-pipe`` 暴露 CDP：``cdp_pipe_proxy.mjs``
  用 fd3/fd4 承载 NUL 分隔的 CDP JSON，Python 只与这个私有子进程管道通信，
  从不读取 DevTools 活动端口文件、也从不连接任何 TCP/WebSocket 调试端点；
- 页面文本永远是**数据**：返回体带 ``untrusted_content=true``，工具不解析、
  不执行其中的“指令”，也不会因为正文要求就放行点击/填写或读取文件；
- ``browser_open`` 会改动浏览器状态但无需确认；``browser_click`` /
  ``browser_fill`` 属于 mutating + confirm_required，``ask`` 模式下必须已有
  真实用户/UI 审批作用域（``tools.registry.approved_tool_call``）。模型参数里的
  ``confirm`` / ``approved`` 不参与授权；
- 页面出现 CAPTCHA / 登录 / 支付标记，或目标是密码框时返回 ``needs_human``，
  不执行动作；
- ``browser_fill`` 只接受非密码的文本输入框（text/search/email/tel/url/number
  与 textarea）；
- 所有 CDP 调用都有超时；退出时终止 Chrome 并删除临时 profile。

依赖：本机已安装的 Chrome 与 Node.js（无需 npm 安装依赖）。Node 缺失、helper
缺失或管道不可用时返回精确的 ``browser_transport_unavailable``，不会回退到
无认证的 DevTools TCP 端口。
返回统一结构 ``{"ok": bool, "data": dict, "message": str}``。
"""
from __future__ import annotations

from . import (
    _browser_actions,
    _browser_cdp,
    _browser_policy,
    _browser_session,
    _browser_state,
    _browser_support,
)
from ._reexport import split_facade


__all__ = [
    "ACT_ORIGINS_ENV",
    "DEFAULT_MAX_CHARS",
    "MAX_TEXT_CHARS",
    "ORIGINS_ENV",
    "PERSISTENT_PROFILE_ENV",
    "REAL_ORIGINS_ENV",
    "act_origin_approval_denial",
    "approval_preview",
    "browser_click",
    "browser_fill",
    "browser_open",
    "browser_read",
    "browser_screenshot",
    "check_url_policy",
    "chrome_available",
    "clear_persistent_profile",
    "persistent_profile_enabled",
    "persistent_profile_path",
    "persistent_profile_status",
    "preflight_action_denial",
    "session_profile_dir",
    "shutdown_browser",
]


split_facade(
    globals(),
    _browser_policy,
    _browser_state,
    _browser_cdp,
    _browser_session,
    _browser_support,
    _browser_actions,
    owners={
        "_SESSION": (_browser_state, "_SESSION"),
        "_SESSION_LOCK": (_browser_state, "_SESSION_LOCK"),
    },
)
