"""LLM 消息与流式回调数据类型（由 :mod:`agent.llm` 集中 re-export）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, cast

logger = logging.getLogger("agent.llm")


AUTH_ERROR_MESSAGE = "API Key 或接口鉴权无效，请检查网关密钥与 OPENAI_API_KEY 配置。"
TIMEOUT_ERROR_MESSAGE = "模型请求超时或网络异常，请稍后重试。"
GATEWAY_ERROR_MESSAGE = "模型网关暂不可用，请确认 Magpie 网关已启动并检查 MAGPIE_BASE_URL。"
GENERIC_ERROR_MESSAGE = "模型服务暂时不可用，请稍后重试。"


@dataclass
class ChatMessage:
    """异常兜底消息，字段与 openai 返回的 message 对齐，便于上层统一处理。"""

    content: str
    role: str = "assistant"
    tool_calls: list[Any] | None = None
    # P3-3：候选链全部失败时记录尝试过的模型与最后失败原因。``content``
    # 仍保持原有错误常量值（daemon 靠常量判 error_code），补充信息放在这里。
    attempted_models: list[str] = field(default_factory=list)
    error_detail: str = ""


# ---------------------------------------------------------------------------
# L2.4 流式回调契约（规格 3.6）
# ---------------------------------------------------------------------------
# 回调是“被调用方”：llm 只负责按约定调用，不持有任何 UI / 窗口 / 终端引用。
#
#   on_chunk(text)        收到一段增量文本（拼接后等于最终 message.content）
#   on_first_content(ts)  首个内容 / 首个 tool_call 到达的时刻（perf_counter 秒）
#   on_reasoning(text)    收到一段推理增量文本（thinking / reasoning），
#                         拼接后等于最终 message.reasoning_content
#   on_tool_state(name, state)
#                         工具状态变化；state 取值：
#                           "requested" —— 模型请求了该工具（llm 层发出）
#                           "start" / "ok" / "error" / "end" —— graph 层发出
#
# 任一回调抛异常都不得中断主流程：只记 WARNING。
# ---------------------------------------------------------------------------


@dataclass
class StreamCallbacks:
    """流式回调集合；四个回调都可为 None（表示不关心该事件）。

    ``on_reasoning`` 是 W2-B 新增的回调：只有模型返回推理内容时才会被调用，
    默认 None 表示不关心该事件，既有调用方零改动。
    """

    on_chunk: Callable[[str], None] | None = None
    on_first_content: Callable[[float], None] | None = None
    on_tool_state: Callable[[str, str], None] | None = None
    on_reasoning: Callable[[str], None] | None = None
    on_context: Callable[[dict[str, Any]], None] | None = None

    def fire_chunk(self, text: str) -> None:
        """广播一段增量文本；回调异常只记 WARNING。"""
        if self.on_chunk is None or not text:
            return
        try:
            self.on_chunk(text)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式文本回调异常：%s", exc)

    def fire_first_content(self, ts: float) -> None:
        """广播首个内容到达时刻；回调异常只记 WARNING。"""
        if self.on_first_content is None:
            return
        try:
            self.on_first_content(ts)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式首内容回调异常：%s", exc)

    def fire_tool_state(self, name: str, state: str) -> None:
        """广播工具状态；回调异常只记 WARNING。"""
        if self.on_tool_state is None:
            return
        try:
            self.on_tool_state(name, state)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式工具状态回调异常 name=%s state=%s：%s", name, state, exc)

    def fire_reasoning(self, text: str) -> None:
        """广播一段推理增量文本；回调异常只记 WARNING。"""
        if self.on_reasoning is None or not text:
            return
        try:
            self.on_reasoning(text)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("流式推理回调异常：%s", exc)

    def fire_context(self, snapshot: dict[str, Any]) -> None:
        """广播一次上下文分类快照；回调异常只记 WARNING。"""
        if self.on_context is None:
            return
        try:
            self.on_context(snapshot)
        except Exception as exc:  # noqa: BLE001 - 展示层异常不得中断模型流
            logger.warning("上下文回调异常：%s", exc)


def normalize_callbacks(source: Any) -> StreamCallbacks:
    """把各种形态的回调源规范化为 :class:`StreamCallbacks`。

    支持：``None``（空回调）、:class:`StreamCallbacks` 本身、字典
    ``{"on_chunk": ..., ...}``，以及带同名属性的任意对象。
    非法类型一律按空回调处理，不抛异常。
    """
    if source is None:
        return StreamCallbacks()
    if isinstance(source, StreamCallbacks):
        return source

    def _pick(name: str) -> Callable[..., Any] | None:
        if isinstance(source, dict):
            value = source.get(name)
        else:
            value = getattr(source, name, None)
        return value if callable(value) else None

    return StreamCallbacks(
        on_chunk=cast("Callable[[str], None] | None", _pick("on_chunk")),
        on_first_content=cast("Callable[[float], None] | None", _pick("on_first_content")),
        on_tool_state=cast("Callable[[str, str], None] | None", _pick("on_tool_state")),
        on_reasoning=cast("Callable[[str], None] | None", _pick("on_reasoning")),
        on_context=cast("Callable[[dict[str, Any]], None] | None", _pick("on_context")),
    )


@dataclass
class StreamFunctionCall:
    """流式组装出的工具调用（function 部分）。"""

    name: str = ""
    arguments: str = ""


@dataclass
class StreamToolCall:
    """流式组装出的工具调用，字段与 openai 的 tool_call 对齐。"""

    id: str = ""
    type: str = "function"
    function: StreamFunctionCall = field(default_factory=StreamFunctionCall)


@dataclass
class StreamMessage:
    """流式组装出的助手消息，字段与 openai 的 message 对齐。

    ``content`` 为所有 ``delta.content`` 拼接结果；``tool_calls`` 为合并后的
    工具调用列表（没有工具调用时为 ``None``）；``finish_reason`` 可能为 None
    （流式未给出时不做任何编造）。

    W2-B：``reasoning_content`` 为所有推理分片（``delta.reasoning_content``
    或 ``delta.reasoning``）的拼接结果，没有推理内容时是空串；
    ``usage`` 为本次响应的用量快照（含可选 ``reasoning_tokens``），没有时为 None。
    """

    content: str | None = None
    role: str = "assistant"
    tool_calls: list[StreamToolCall] | None = None
    finish_reason: str | None = None
    reasoning_content: str = ""
    usage: dict[str, int | None] | None = None

