"""AgentState 类型定义（规格 2.2 数据流、3.1.5）。

只依赖标准库 ``TypedDict``，不引入 LangGraph，避免内核状态定义与框架绑死。
字段均为可选（``total=False``），节点返回局部更新即可。
"""

from __future__ import annotations

from typing import Any, TypedDict


class AgentState(TypedDict, total=False):
    """单次对话运行期间在 LangGraph 节点间流转的状态。"""

    messages: list[dict[str, Any]]
    """发给模型的完整消息列表（system / user / assistant）。"""

    preferences: dict[str, Any]
    """用户偏好：称呼、语气、额外说明。"""

    todos: list[dict[str, Any]]
    """待办条目列表（用于组装系统提示）。"""

    facts: list[dict[str, Any]]
    """事实记忆条目（``memory.json``，用于注入 ``[长期记忆]`` 段落）。

    LangGraph 只保留 ``AgentState`` 声明过的通道：未声明时 ``load_state``
    读到的 facts 会在进入 ``model_node`` 前被丢弃。
    """

    history: list[dict[str, Any]]
    """最近若干条对话历史（已按 HISTORY_LIMIT 截断）。"""

    user_input: str
    """本轮用户输入。"""

    pending_tool_calls: list[dict[str, Any]]
    """待执行的工具调用：[{"name": str, "params": dict}]。"""

    tool_results: list[dict[str, Any]]
    """工具执行结果：[{"tool": str, "params": dict, "result": dict}]。"""

    tainted: bool
    """本轮是否已读过外部不可信内容（邮件/网页/MCP 等，S3）。

    工具结果带 ``untrusted_content: True`` 时置 True；新一轮用户输入开始时
    重置为 False。为 True 时外发与写操作强制需要确认。
    """

    taint_sources: list[dict[str, str]]
    """C2：本轮已读外部内容的来源（``{"tool", "source"}``，最多 10 条）。

    只记录工具名与来源标识（如 ``mail:INBOX/uid=123``），不保存外部原文。
    """

    error: str | None
    """本轮可读错误信息；正常为 None。"""

    budget_exhausted: bool
    """本轮是否因 ``TOOL_CALL_LIMIT`` 丢弃了模型请求的工具调用（B06）。

    为 True 时模型仍有未执行的工具调用，但预算已用完：本轮不是正常完成，
    daemon 据此把轮次结束状态标成 ``paused_budget``，不自动重放。
    """

    pending_progress: dict[str, Any]
    """预算耗尽时的结构化进度（completed / blockedAt / resumable）。

    由 ``model_node`` 在丢弃后续工具调用时写入，``run_agent`` 透出给
    daemon，用于 ``turn.end.data.pending`` 与下一轮「继续」的断点续做。
    """

    reply: str
    """最终要展示给用户的回复文本。"""

    active_model: str
    """当前会话模型；空则由 ``provider.resolve_model()`` 回退默认模型。"""

    callbacks: Any
    """流式回调注册表（L2.4）：由 ``run_agent`` 注入，经 state 传到节点。

    形态可以是 :class:`agent.llm.StreamCallbacks`、字典
    ``{"on_chunk", "on_first_content", "on_tool_state"}`` 或带同名属性的对象。
    ``llm.chat`` 只调用回调，不持有 UI 引用；UI 不得轮询 llm 内部变量。
    """

    stream: bool
    """本轮是否走流式模型请求（默认 False，保持非流式兼容路径）。"""

    mode: str
    """会话模式（阶段 III P1 #11）：``normal`` 或 ``plan``。

    计划模式下系统提示追加规划约束、mutating 工具 schema 不下发且调用被拒。
    由 ``run_agent(mode=...)`` 注入，缺省按 ``normal`` 处理。
    """

    allowed_tools: list[str] | None
    """工具白名单（阶段 III P1 #13）：非 None 时只下发且只放行其中的工具。

    子代理的只读工具子集通过它传递；None 表示不限制（主会话）。
    """

    persist_history: bool
    """是否写持久化对话历史（默认 True）。

    子代理的独立对话为 False：不写 ``data/history.json``、不更新称呼偏好，
    且默认不读主会话历史。
    """

    context: Any
    """本轮显式上下文（:class:`agent.context.TurnContext`）。

    ``None`` 表示沿用进程级全局行为（CLI 路径）；daemon 每轮注入。
    """

    run_session_id: str
    """F13：本轮文件历史归属的会话 id（context 缺省时的兜底）。"""

    run_turn_id: str
    """F13：本轮文件历史归属的回合 id（CLI 无 context 时自动生成）。"""

    tool_observer: Any
    """本轮工具事件观察者（``observer(event, payload)``）。

    ``None`` 时回退到 :func:`agent.graph.set_tool_observer` 设置的全局观察者。
    """

    approval_handler: Any
    """本轮阻塞式审批回调（``handler(name, params, denial) -> decision``）。

    仅当权限闸门返回 ``needs_confirmation`` 时调用；``None`` 时保持旧行为
    （把拒绝结果交给模型，由模型自行征求意见）。daemon 在这里挂起等待 UI。
    """

    force_approval_tools: list[str]
    """F7：本轮必须重新审批的工具名（崩溃恢复续做时未返回的高危调用）。"""
