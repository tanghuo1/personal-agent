"""CLI 渲染层：状态栏、颜色开关、工具调用展示与结果摘要（规格 3.2 / 3.4 / 3.5）。

本模块只做格式化，不做业务判断，也不直接读写记忆文件：
- 状态栏数据由调用方（模型名、工作目录、待办数）传入；
- 工具结果摘要只提取关键业务字段，默认不暴露原始 JSON；
- 颜色仅用标准库 ANSI 转义序列，``NO_COLOR`` 或配置关闭时全部退化为纯文本。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from agent import config

# ---------------------------------------------------------------------------
# 颜色开关（规格 3.5）
# ---------------------------------------------------------------------------
_ANSI_RESET = "\033[0m"
_ANSI_CODES: dict[str, str] = {
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
}

# 视为“关闭”的字符串取值
_FALSE_VALUES = {"0", "false", "no", "off", "none", "disable", "disabled"}


def color_enabled() -> bool:
    """判断当前是否允许输出 ANSI 颜色。

    关闭条件（规格 3.5）：
    - 环境变量 ``NO_COLOR`` 非空且不是假值；
    - 配置层提供 ``color`` 字段且为假值（当前配置层尚未提供该字段，
      预留读取以便后续开启）；配置层未提供时回退看环境变量 ``COLOR``。

    返回：True 表示允许输出颜色。
    """
    no_color = os.environ.get("NO_COLOR", "").strip()
    if no_color and no_color.lower() not in _FALSE_VALUES:
        return False

    setting: Any = getattr(config.get_settings(), "color", None)
    if setting is None:
        setting = os.environ.get("COLOR", "")
    if isinstance(setting, bool):
        return setting
    if isinstance(setting, str) and setting.strip():
        return setting.strip().lower() not in _FALSE_VALUES
    return True


class Style:
    """简易 ANSI 样式包装；关闭颜色时原样返回文本。"""

    def __init__(self, enabled: bool | None = None) -> None:
        self.enabled = color_enabled() if enabled is None else bool(enabled)

    def _wrap(self, text: str, code: str) -> str:
        if not self.enabled or not text:
            return text
        return f"{code}{text}{_ANSI_RESET}"

    def bold(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["bold"])

    def dim(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["dim"])

    def red(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["red"])

    def green(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["green"])

    def yellow(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["yellow"])

    def cyan(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["cyan"])


def debug_enabled() -> bool:
    """判断是否开启调试输出（调试时输出工具原始 JSON）。

    开关来源：环境变量 ``PERSONAL_AGENT_DEBUG``（规格 CLI v2 3.4 / 5.6）；
    另兼容 ``AGENT_DEBUG`` / ``DEBUG``。未开启时为 False。
    """
    for name in ("PERSONAL_AGENT_DEBUG", "AGENT_DEBUG", "DEBUG"):
        value = os.environ.get(name, "").strip()
        if value and value.lower() not in _FALSE_VALUES:
            return True
    return False


# ---------------------------------------------------------------------------
# 状态栏（规格 3.2）
# ---------------------------------------------------------------------------
def render_status_bar(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    style: Style | None = None,
) -> str:
    """生成每轮对话前显示的状态栏。

    参数：
        model 为当前模型名；cwd 为当前工作目录；
        pending_todos 为待办中 pending 条数。
    返回：形如 ``🤖 私人助理 | 模型: gpt-4o-mini | 目录: /path | 待办: 3`` 的一行文本。
    """
    st = style or Style()
    model_text = model or "未配置"
    line = (
        f"🤖 私人助理 | 模型: {model_text} | "
        f"目录: {str(cwd)} | 待办: {max(0, int(pending_todos))}"
    )
    return st.dim(line)


# 兼容旧名：status_bar 与 render_status_bar 等价。
status_bar = render_status_bar


# ---------------------------------------------------------------------------
# 工具调用与结果摘要（规格 3.4）
# ---------------------------------------------------------------------------
def _shorten(text: str, limit: int = 60) -> str:
    """把长文本截断到指定长度，超出部分用省略号标注。"""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


def _summarize_summarize_items(data: dict[str, Any]) -> str:
    """summarize_items：展示主题、条目数、待跟进与后续动作等业务字段。"""
    topic = str(data.get("topic") or "").strip()
    count = data.get("count")
    follow_ups = data.get("follow_ups")
    actions = data.get("actions")
    parts = []
    if topic:
        parts.append(f"主题：{_shorten(topic)}")
    if isinstance(count, int):
        parts.append(f"条目数：{count}")
    if isinstance(follow_ups, list) and follow_ups:
        parts.append(f"待跟进：{_shorten(str(follow_ups[0]))}")
    if isinstance(actions, list) and actions:
        parts.append(f"后续动作：{len(actions)} 项")
    return "；".join(parts)


def _summarize_todo_entry(data: dict[str, Any]) -> str:
    """add_todo / complete_todo：展示待办条目关键字段。"""
    parts = []
    todo_id = str(data.get("id") or "").strip()
    text = str(data.get("text") or "").strip()
    status = str(data.get("status") or "").strip()
    if todo_id:
        parts.append(todo_id)
    if text:
        parts.append(_shorten(text))
    if status:
        parts.append(status)
    return " ".join(parts)


def _summarize_list_todos(data: dict[str, Any]) -> str:
    """list_todos：展示待办条数。"""
    todos = data.get("todos")
    count = data.get("count")
    if isinstance(count, int):
        return f"共 {count} 条待办"
    if isinstance(todos, list):
        return f"共 {len(todos)} 条待办"
    return ""


def _summarize_read_text_file(data: dict[str, Any]) -> str:
    """read_text_file：展示路径与字符数。"""
    parts = []
    path = str(data.get("path") or "").strip()
    total = data.get("total_chars")
    if path:
        parts.append(path)
    if isinstance(total, int):
        parts.append(f"{total} 字符")
    if data.get("truncated"):
        parts.append("已截断")
    return "，".join(parts)


# 工具名 → 业务摘要提取函数
_TOOL_SUMMARIZERS = {
    "summarize_items": _summarize_summarize_items,
    "list_todos": _summarize_list_todos,
    "add_todo": _summarize_todo_entry,
    "complete_todo": _summarize_todo_entry,
    "read_text_file": _summarize_read_text_file,
}


def tool_call_line(name: str, style: Style | None = None) -> str:
    """工具调用前的提示行：只显示工具名，不展示参数原文。"""
    st = style or Style()
    return st.cyan(f"🔧 调用工具：{name}")


def tool_result_line(name: str, result: dict[str, Any], style: Style | None = None) -> str:
    """工具完成后的业务摘要行（规格 3.4：默认不暴露原始 JSON）。"""
    st = style or Style()
    ok = bool(result.get("ok"))
    message = str(result.get("message") or "").strip()
    data = result.get("data")
    data = data if isinstance(data, dict) else {}

    summary = ""
    summarizer = _TOOL_SUMMARIZERS.get(name)
    if summarizer is not None:
        summary = summarizer(data).strip()
    if not summary:
        # 未知工具：只回退到 message，不整体倾倒 data。
        summary = message

    if not ok:
        detail = message or "执行失败"
        return st.red(f"✗ 工具 {name} 失败：{detail}")
    return st.green(f"✓ 工具 {name}{'：' + summary if summary else ''}")


def tool_debug_json(result: dict[str, Any]) -> str:
    """调试开关开启时输出工具原始 JSON。"""
    try:
        return json.dumps(result, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):  # 极端情况：结果不可序列化
        return repr(result)


# ---------------------------------------------------------------------------
# 回复文本
# ---------------------------------------------------------------------------
def reply_line(text: str, style: Style | None = None) -> str:
    """格式化助理回复：去掉首尾空白并统一前缀。"""
    st = style or Style()
    body = str(text or "").strip()
    if not body:
        return ""
    return st.bold(f"助理：{body}")


def error_line(text: str, style: Style | None = None) -> str:
    """格式化错误提示行。"""
    st = style or Style()
    return st.red(str(text or "").strip())
