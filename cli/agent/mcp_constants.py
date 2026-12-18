"""MCP 桥接层常量（由 :mod:`agent.mcp_bridge` 集中 re-export）。"""

from __future__ import annotations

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
