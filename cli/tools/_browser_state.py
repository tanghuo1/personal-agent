"""浏览器会话全局状态容器（browser_tool 拆分）。"""
from __future__ import annotations

import threading

_SESSION_LOCK = threading.RLock()
_SESSION: "_BrowserSession | None" = None
