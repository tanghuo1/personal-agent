# 研究与报告工作流（B09）

一轮内完成「搜索 → 抓取来源 → 写 Markdown 报告 → 读回核对」的最小流程。
模型必须引用真正抓取成功的来源 URL，并把「已验证事实」与「推断」分开。
相关回归：`cli/tests/test_b09_research_flow.py`、`cli/tests/test_prompt_quality.py`。

## 工具约定

| 步骤 | 工具 | 关键返回 |
| --- | --- | --- |
| 找候选来源 | `web_search` | `data.results[]` 的 `title` / `url` / `snippet` |
| 读正文 | `fetch_url` | `data.title` / `data.content` / `data.chars` / `data.truncated` |
| 写报告 | `write_file` | `data.path` / `data.bytes` / `data.created` |
| 读回核对 | `read_text_file` | `data.content` / `data.total_chars` |

默认单轮工具预算是 12（`TOOL_CALL_LIMIT`）。上面的示例用 5 次调用，
能正常结束为 `done`；只有模型在预算用尽后仍请求工具时，daemon 才把该轮
落为 `paused_budget`，不会自动重放。

## 报告模板

```markdown
# <主题>研究报告

## 已验证事实
- 事实一（来源：<实际抓取过的 URL>）
- 事实二（来源：<实际抓取过的 URL>）

## 推断
- 基于上述事实的判断或外推（明确标注为推断）

## 来源
- <实际抓取过的 URL>
- <实际抓取过的 URL>
```

写报告时只引用工具结果里出现过的链接；搜索命中但没抓取正文的链接不要写进
「来源」。抓取失败时直接说明未获取，不用摘要或印象补全。

## 离线回归夹具

`test_b09_research_flow.py` 不访问真实网络：

- `web_search`：在 `tools.registry.TOOL_REGISTRY` 内临时替换为固定结果，
  其中包含一个只命中、不抓取的 `example.invalid` URL，用来验证报告不引用它；
- `fetch_url`：抓取本机 `ThreadingHTTPServer` 的
  `/sources/alpha.html` 与 `/sources/beta.html`；
- 模型：按固定顺序返回 6 个假响应（5 次工具调用 + 最终回复）；
- 隔离：临时 `DATA_DIR`、临时工作区（patch `config.workspace_root`）、
  `PERMISSION_MODE=auto`、不配置任何 API Key。

运行：

```powershell
cd cli
..\.venv\Scripts\python.exe -m unittest tests.test_b09_research_flow -v
..\.venv\Scripts\python.exe -m unittest tests.test_prompt_quality -v
```
