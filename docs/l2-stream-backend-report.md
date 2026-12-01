# L2.4 流式后端 + 回调穿透 —— 后端交付报告（pi）

- 任务：UI L2 夜间任务 B（流式后端 + 回调穿透）
- 分支 / worktree：`tanghuo1/pi-l2core`（`C:/Users/aaa/orca/workspaces/私人agent/pi-l2core`）
- 基线：`9d766f1`
- 提交：**`f52e2ea`** `feat(agent): L2.4 流式后端 + 回调穿透 graph`（**未 push**）
- 改动文件：`agent/llm.py`、`agent/graph.py`、`agent/state.py`（新增通道）、`tests/test_l2_stream.py`（新增）
- 未碰：`cli/`、`tools/`、`tests/` 其他文件、`agent/memory/`、`agent/provider.py`、`scripts/`

---

## 1. 后端 API

### 1.1 `agent/llm.py`

```python
llm.chat(
    messages,
    model=None,
    tools=None,
    tool_choice=None,
    stream: bool = False,          # 新增，默认非流式
    callbacks: Any | None = None,  # 新增，默认无回调
) -> Any
```

- 旧调用方（`llm.chat(messages, model=..., tools=...)`）**零改动**、行为逐字不变；
  `stream` 不是默认，非流式路径一条没删。
- 新增公开类型：
  - `llm.StreamCallbacks`（`on_chunk` / `on_first_content` / `on_tool_state`，均可为 None）
  - `llm.StreamMessage`（流式组装出的 message-like：`content` / `role` / `tool_calls` / `finish_reason`）
  - `llm.StreamToolCall` / `llm.StreamFunctionCall`（字段与 openai `tool_call` 对齐）
  - `llm.normalize_callbacks(source)`：把 `None` / `StreamCallbacks` / 字典 / 带同名属性的对象统一成 `StreamCallbacks`。

### 1.2 `agent/graph.py`

```python
graph.run_agent(
    user_input,
    history=None,
    callbacks: Any | None = None,   # 新增：回调注册表，经 graph state 注入
    stream: bool | None = None,     # 新增：None = 有回调则流式，否则保持非流式
) -> str
```

- 回调注册表放在 **graph state**（`AgentState.callbacks` / `AgentState.stream` 两个新通道），
  `model_node` / `tool_node` 从 state 取；**llm 不持有 UI 引用，UI 不轮询 llm 内部变量**。
- 没有回调注册表时：`stream=False`、不额外传参，走原非流式路径（既有探针/脚本零影响）。

---

## 2. 给 UI 的接入契约（同事 A 直接用）

### 2.1 回调签名

| 回调 | 签名 | 触发时机 |
|---|---|---|
| `on_chunk` | `(text: str) -> None` | 每收到一段增量文本。**拼接后 == 最终 `message.content`**。 |
| `on_first_content` | `(ts: float) -> None` | 首个内容 / 首个 tool_call 到达时刻，`ts = time.perf_counter()`。**非流式与整段兜底不触发**（TTFT 留空）。 |
| `on_tool_state` | `(name: str, state: str) -> None` | 工具状态变化，`state ∈ {"requested","start","ok","error","end"}`。 |

`state` 语义与来源：

- `"requested"` —— **llm 层**：模型请求了该工具（流式里 tool_call 分片拼出名字时触发一次）。
- `"start"` —— **graph 层**：开始执行该工具。
- `"ok"` —— graph 层：工具执行成功。
- `"error"` —— graph 层：工具执行失败（未知工具 / 参数校验失败 / handler 异常 / 返回结构异常）。
- `"end"` —— graph 层：本次工具调用结束（成功失败都会来，UI 用它关掉 spinner）。

一次带工具的对话，事件顺序固定为：

```text
on_first_content → on_chunk(文本…) → on_tool_state(name,"requested")
                 → on_tool_state(name,"start") → on_tool_state(name,"ok"|"error")
                 → on_tool_state(name,"end")
                 → on_first_content → on_chunk(工具后的最终回复…)
```

### 2.2 UI 侧接法

```python
from agent import llm, graph

callbacks = llm.StreamCallbacks(
    on_chunk=handle_chunk,          # 追加到消息模型（不要直接动 PT Buffer）
    on_first_content=handle_first,  # 记 TTFT 时间点
    on_tool_state=handle_tool,      # 更新工具行状态
)

reply = graph.run_agent(user_text, callbacks=callbacks)   # 有回调 -> 自动流式
```

或直接调 llm：`llm.chat(messages, stream=True, callbacks=callbacks)`。

### 2.3 UI 必须知道的 5 条

1. **不要把 chunk 和最终回复重复渲染**。`"".join(chunks) == message.content`，
   二选一：要么只用 chunk 增量追加（最后不再追加整段），要么最后用 `message.content` **覆盖**。
2. **整段兜底时也会给一次 `on_chunk`**（网关不支持流式 / 参数被拒时），内容就是整段；
   此时**不触发** `on_first_content`，TTFT 留空 —— UI 要能显示“未知 TTFT”而不是 0。
3. **usage 可能缺失**：流式网关不给 usage 时 `llm.get_last_usage()` 返回 `None`，
   `get_last_metrics()["output_tokens"]` 也是 `None`（**不补 0**）。UI 缺字段留白。
4. **回调抛异常不会中断主流程**（llm 侧只记 WARNING）。UI 侧仍应自己兜底。
5. **工具行要有超时兜底**：`on_tool_state` 的 `"end"` 一定到；若 UI 先收到 `"requested"`
   而没等到 `"start"`（模型请求了但被上限截断），记得自己收敛那一行。

---

## 3. 流式证据

### 3.1 mock chunk 序列（离线，`tests/test_l2_stream.py`）

```
#0: content='我先'      tool_calls=None  finish_reason=None  usage=None
#1: content=None       tool_calls=[{index:0, id:'call_1', type:'function',
#                                        function:{name:'bash', arguments:'{"cmd":'}}]
#2: content=None       tool_calls=[{index:0, id:None,  type:'function',
#                                        function:{name:None, arguments:'"ls"}'}}]
#3: content='好的，'    tool_calls=None  finish_reason=None  usage=None
#4: content='执行完了'  tool_calls=None  finish_reason=None  usage=None
#5: content=None       tool_calls=None  finish_reason='tool_calls' usage=None
```

实际输出：

```
回调顺序:
   ('on_first_content', 136976.607)
   ('on_chunk', '我先')
   ('on_tool_state', 'bash', 'requested')
   ('on_chunk', '好的，')
   ('on_chunk', '执行完了')
返回 message-like:
  type      : StreamMessage
  content   : '我先好的，执行完了'
  tool_calls: [('call_1', 'bash', '{"cmd":"ls"}')]
  finish    : tool_calls
  usage     : None （缺失即 None，不补 0）
```

要点：`on_first_content` 只触发一次且在第一个 chunk 之前；
`arguments` 跨分片累加成 `{"cmd":"ls"}`；`id` 取非空分片；`usage` 缺失即 None。

### 3.2 新增用例（21 条，`tests/test_l2_stream.py`）

- 文本拼接 / 首内容顺序 / 工具分片合并 / 多工具 index 顺序
- usage 缺失→None（不补 0）/ usage 存在→写快照 / 流式 TTFT 有值
- 非流式：返回原始 message 对象、请求体**不含** `stream`、TTFT 留空、旧位置参数 API 仍可用、graph 仍能解析非流式 tool_calls
- 回调异常：`on_chunk` / `on_tool_state` 抛异常时主流程不断（`assertLogs` 验证 WARNING）
- 兜底：网关 400 拒流式 → 3 次调用后整段返回、TTFT 留空；网关忽略 `stream` 直接给整段 → 整段兜底；
  网关只认 `stream` 不认 `stream_options` → 自动降级重试成功；流式中途异常 → 可读兜底消息
- graph 穿透：工具 `requested→start→ok→end` 顺序、失败时 `error`、两次模型请求都是 `stream=True`、
  没有回调时 `stream=False` 且不传 callbacks

### 3.3 真实网关冒烟（Magpie，`http://127.0.0.1:3425/v1`，`opencode-zen/deepseek-v4.1-flash-free`）

**网关支持流式**，不是兜底：

```
== 直连网关 stream=True ==
type        : StreamMessage
content     : 我是 DeepSeek，一个由深度求索公司打造的 AI 助手，很乐意帮你解答问题、处理任务。
finish      : stop
chunk 数    : 9
首块顺序    : first_content -> chunk
metrics     : {'request_started_at': 136799.371, 'first_content_at': 136802.576,
               'duration_s': 3.365, 'output_tokens': 27, 'ttft_s': 3.205, 'tps': 8.023}
usage       : {'input': 1255, 'output': 27, 'total': 1282}
```

端到端（`graph.run_agent(..., callbacks=...)` 走真实网关，模型真的调了 `add_todo`）：

```
== graph.run_agent + 回调注册表 ==
reply   : 已经记下了：明天下午三点开会（todo_001，待办状态）。…
  event : ('first_content', 136818.926)
  event : ('tool_state', 'add_todo', 'requested')
  event : ('tool_state', 'add_todo', 'start')
  event : ('tool_state', 'add_todo', 'ok')
  event : ('tool_state', 'add_todo', 'end')
  event : ('first_content', 136821.163)
  event : ('chunk', '已经记下了：')
  event : ('chunk', '明天下午三点开会（')
  event : ('chunk', 'todo_001，')
  event : ('chunk', '待办状态')
  event : ('chunk', '）。\n\n需要的话')
  event : ('chunk', '，我可以再')
  event : ('chunk', '帮你加一个提前')
  event : ('chunk', '提醒，')
  event : ('chunk', '比如明天')
  event : ('chunk', '下午两点半')
  event : ('chunk', '。')
```

> 冒烟产生的 `data/`（todos/history）已删除，工作区干净；冒烟全程只读仓库代码。

---

## 4. 非流式兼容证据

- `llm.chat()` 不传 `stream` 时：请求体里**没有** `stream` 字段，返回的是接口**原始 message 对象**（`assertIs`），
  `on_chunk` / `on_first_content` 一次都不触发，TTFT 仍为 `None`（不伪造）。
- `graph.run_agent()` 不传 `callbacks` 时：`llm.chat(..., stream=False, callbacks=None)`，
  工具调用形态与旧版完全一致（`_execute_tool(name, params)` 不额外传参，`scripts/e2e_offline.py` 的 `spy_execute` 探针不受影响）。
- 既有 386 项测试全部原样通过，未改任何既有用例。

---

## 5. 测试证据

```
$ python -m unittest discover -s tests -q
Ran 407 tests in 28.619s
OK                       # 基线 386 + 新增 21

$ node --test magpie-plugin/personal-agent.test.mjs
tests 5 / pass 5 / fail 0

$ python scripts/e2e_offline.py      → E2E_OFFLINE_OK
$ python scripts/fault_injection.py  → FAULT_INJECTION_OK
```

---

## 6. 已知问题 / 风险

1. **LSP 报的 `agent/graph.py:23 Import "langgraph.graph" could not be resolved` 是基线既有问题**，
   与本次改动无关：已用 `git stash` 回到基线复验，基线同样报这一条（编辑器的解释器没装 langgraph，
   项目 venv 里是有的，测试能正常 import）。
2. `usage` 在流式下依赖网关支持 `stream_options={"include_usage": True}`；
   网关若拒绝该参数会自动降级重试（不带 `stream_options`），此时 usage 可能缺失（按契约留 `None`）。
3. `on_tool_state` 的 `"requested"` 由 llm 层发、`start/ok/error/end` 由 graph 层发；
   UI 若只想显示工具行，可只认 graph 的四个状态。
4. 流式下 `finish_reason` 可能为 `None`（网关没给），UI 不要假设一定有值。

---

## 7. 一句话

> 后端已就绪：`llm.chat(..., stream=True, callbacks=...)` 提供 chunk / 首内容 / 工具状态三类回调，
> `graph.run_agent(..., callbacks=...)` 把回调注册表穿透到工具循环，工具后的下一轮回复同样流式；
> 网关不支持时整段兜底、TTFT 留空、usage 不补 0；UI 按第 2 节契约接即可，**不要轮询 llm 内部变量**。
