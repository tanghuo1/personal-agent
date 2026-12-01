# 评审：`pi 界面复刻 · L2 全屏实施规格 v1.3`（对照仓库 HEAD `9d766f1`）

评审日期：2026-12-01
仓库：`https://github.com/tanghuo1/personal-agent`
本地路径：`review-agent/`
结论基线：上一轮 `REVIEW-pi复刻执行说明-v1.1.md` 提出的 P0 风险，本版逐条复核是否闭合。

## 一、总结论

**v1.3 已经把上一轮最关键的 P0 问题基本收住，可以作为 L2 实施清单继续使用；但还不能直接闭眼施工。**

已核实：
- HEAD 本地为 `9d766f1`；
- 386 项单测本地跑通：`Ran 386 tests ... OK`；
- `docs/acceptance-phaseIV-L1.md` 记录 L1 14/14 通过；
- Logo、BufferControl、上下文上限省略口径、非流式 TTFT 留空、Footer cost 省略等代码位置与说明一致。

剩余问题主要是 **L2 实现细节契约**：ANSI 字符串转 PT 片段、动态窗格高度、流式回调如何穿透 agent 状态机、消息模型字段、Editor 多行键位、cwd 数据源。这些不推翻 v1.3 方向，但需要在开工前补进规格。

## 二、上一轮 P0 复核结果

| 上一轮风险 | v1.3 处理 | 复核结论 |
| --- | --- | --- |
| 跳过 L1 直接上全屏 | 0.1 节明确 L1 已验收 14/14；本文件只做 L2；定位为 v3 规格补充 | **已闭合（代码证据见下）**；仍需保留真机截图作为 L1 视觉验收，见第四节 R1 |
| Editor 控件类型写错 | 3.3 骨架改用 `BufferControl(buffer=editor_buffer, ...)`；7.1 禁止 `FormattedTextControl` 做 Editor | **已闭合**；现有代码 `cli/completion.py:569` 也是 BufferControl |
| 流式后端改造未说明 | 3.6 单列前置任务：`stream=True`、delta.content、tool_calls 分片合并、usage、回调契约、非流式兜底 | **方向已闭合**；还需补回调穿透 `agent.graph`，见 R3 |
| 后台线程刷新不安全 | 3.5 规定工作线程只改线程安全状态对象，通过 `loop.call_soon_threadsafe(app.invalidate)` 刷新 | **已闭合**；实现时禁止工作线程直接改 PT Buffer |
| Chat 纯文本 Buffer 丢颜色/底色 | 3.4 新增 `Message` 模型；禁止 ANSI 串拼进 Buffer；Chat 从消息模型渲染 | **方向已闭合**；模型字段还需扩充，见 R4 |
| Footer effort / 上限 / cost 填假数据 | 5.3 明确上限 `None` 时只显示已用 token；cost `None` 省略；effort 省略；不照搬 LSP/RIK | **已闭合**；与现有 `cli/app.py:658–689`、`agent/config.py:get_context_window()` 口径一致 |

## 三、本地代码与验收证据核对

### 3.1 测试与文档

- 单测：仓库根执行 `python -m unittest discover -s tests -q` → `Ran 386 tests in 13.643s OK`。
- L1 验收文档：`docs/acceptance-phaseIV-L1.md`，14 条全部通过；其中第 4、6、7、9、10、11、12 条与 v1.3 引用的测试用例对应。
- v1.3 0.3 节指出 `SPEC-UI-replica-v3.md` 第 15 节 L1 清单仍未勾选：**这个建议成立**，开工前应回填勾选并链接验收文档，避免后续 Agent 重做 L1。

### 3.2 已核对的代码位置

| 说明断言 | 代码证据 | 状态 |
| --- | --- | --- |
| Logo 已是 7 行 × 12 列，第 3–6 行有效 | `cli/render.py:88–98` `HEADER_LOGO` | 一致 |
| Editor 现有控件是 BufferControl | `cli/completion.py:561–572` | 一致 |
| 当前 Application 仍非全屏 | `cli/completion.py:618–625` `full_screen=False`、`erase_when_done=False` | 一致；这正是 L2 要替换的行内控件模式 |
| LLM 当前非流式 | `agent/llm.py:330–354` 无 `stream=True`；`:365–368` `first_content_at=None` | 一致 |
| 上下文上限可返回 None | `cli/app.py:349–367` `_context_limit()`；`agent/config.py:420` `get_context_window()` | 一致 |
| Footer cost 当前固定 None | `cli/app.py:687–688` | 一致 |
| Footer 环境去重签名已存在 | `cli/app.py:725–747` `_footer_signature()` / `_footer_env_signature()` | 一致；L2 迁入固定 Footer 时不能丢 |
| 主题令牌数量 | `cli/theme.py:TOKEN_HEX` 36 键；`V3_TOKENS` 36；旧 `TOKENS` 10 别名 | 一致 |

## 四、仍需补充的问题

### R1（P1）L1 自动化验收 ≠ 真机视觉验收

v1.3 依据单测和验收文档判定 L1 完成，这在代码契约层面成立；但现有离线用例无法验证真实终端里的边框宽度、颜色、滚动、光标、字体和 Windows conhost 表现。

**开工 L2 前保留一道门**：宽屏真机截图与 Pi 并排，核对 Header 12 行、用户消息蓝底、Editor 一份、Footer 层级；截图通过后再进 L2.1。

### R2（P1）ANSI 字符串转 PT 片段的契约没有定义

v1.3 第 2 节写“复用 `render_header()` 等返回字符串，转成 PT 片段”，3.3 骨架写 `to_fragments(render_header(...))`。

问题：现有 `render_*` 返回带 ANSI 的字符串；PT `FormattedTextControl` 需要 `(style_name, text)` 片段列表。直接解析 ANSI 容易丢色、漏复位或把背景色带错位。

建议二选一：
1. **短期兼容**：明确写一个 ANSI → PT fragment 转换器，覆盖前景、背景、bold、复位；补单元测试逐行检查 Header/Footer/消息片段；
2. **更稳的方向**：新增 `render_*_segments(width, state)` 直接输出 PT 片段；旧字符串渲染器只保留给 `--once`、管道、测试快照。

不要让 L2 布局依赖一个未定义行为的“字符串转片段”函数。

### R3（P1）流式回调必须穿透 agent 状态机，不只改 `llm.py`

v1.3 3.6 列了 LLM 层 delta 合并；但当前项目还有 `agent.graph` 工具调用循环。UI 需要在以下阶段收到状态：
- 文本 chunk 到达；
- 工具开始 / 结束 / 成功 / 失败；
- 首块时间记录；
- 工具回调后的下一轮模型回复。

建议在规格里补一条：回调对象通过 graph state 或显式 callback registry 注入，`llm.chat()` 只负责调用回调；不能让 UI 直接轮询 LLM 内部变量。

### R4（P1）Message 模型字段偏少

v1.3 的 `Message`：

```python
role, text, state, tool_name, ts, usage
```

建议补充可选字段：
- `id`：消息唯一标识，用于追加、滚动、去重；
- `tool_calls`：工具名、参数、状态、耗时；
- `model` / `provider`：Footer 或消息元信息；
- `copy_text`：复制纯文本，避免复制 Markdown 标记；
- `finish_reason` / `error`：错误展示与降级；
- `streaming`：是否仍在追加。

Chat 渲染只依赖模型，不直接持有 PT Buffer 文本。

### R5（P1）Editor 多行与提交键位需要明确实现路径

当前 Buffer 是 `multiline=False`（`cli/completion.py:565`）。v1.3 5.4 要求多行自动增高、Shift+Enter 换行、Enter 提交。

实现口径应写成：
- Buffer 切到 `multiline=True` 后，自定义 Enter 键提交；
- Shift+Enter（Windows 兼容 Alt+Enter）插入换行；
- 补全菜单打开时 Enter/Tab 先选中候选；
- ↑↓ 历史与菜单移动不冲突；
- L2.1 静态阶段可先保持单行，多行增高放到 Editor 专门步骤。

### R6（P1）cwd 仍然使用进程 `Path.cwd()`，建议 L2 一并修正

现有位置：
- `cli/app.py:427`、`:456` Header cwd；
- `cli/app.py:662` Footer cwd；
- `cli/app.py:746` 去重签名 cwd。

如果从 `.venv\Scripts` 启动，`Path.cwd()` 会显示 Scripts 目录，而不是项目/工作区根。L2 应统一取 `config.workspace_root()`；打包态再按 `AGENT_WORKSPACE`、安装目录兜底。这个问题 v1.3 的 Footer 示例没有提到，建议补进 5.3 或 Editor/Header 迁移项。

### R7（P2）固定高度与短终端降级需要写成条件分支

3.3 骨架：Header `D.exact(12)`、Footer `D.exact(3)`；4.1 又规定高度不足时隐藏 Header、Footer 压到 1 行、Editor 单行。

需明确：
- 正常高度：Header 12、Footer 3、Editor min 2；
- 降级高度：Header 可隐藏或退单行，Footer 动态 1 行，Editor 1 行；
- Chat Window 高度不得为负；最小剩余高度不足时优先保 Chat 可读。

### R8（P2）开工前确认远程仓库与本地 HEAD 一致

v1.3 基线写“本地与远程一致”。本地已确认 HEAD `9d766f1`；施工前再执行一次 `git ls-remote origin` 或 `git fetch && git status`，避免基于旧提交改代码。

### R9（P2）不要遗漏现有安全遗留项

`REVIEW-v12.md` P2-1：`tools/file_tools.py:143` `write_file`、`:206` `edit_file` 尚未接 readonly/ask/auto 权限闸门。这与 UI 独立，优先级不低于 Footer 细节；L2 UI 施工期间不要顺手跳过。

## 五、建议保留的施工顺序

v1.3 的 L2.1 → L2.6 顺序基本合理，补充前置检查：

1. **L1 截图门**：真机宽屏截图对照 Pi；SPEC 勾选回填。
2. **L2.1 静态四段 Layout**：Header / Chat / Footer / Editor 先接静态状态；确认只有一个 Editor、缩放不断裂。
3. **L2.2 消息模型 + Chat 渲染**：先整段回显，不做流式；验证蓝底、Markdown、空行、滚到底。
4. **L2.3 后台线程 + 状态对象 + 线程安全刷新**：并发多轮无竞态；补 headless 测试。
5. **L2.4 流式后端 + UI 追加**：LLM delta 合并、graph 回调穿透、首块 TTFT、非流式兜底。
6. **L2.5 Footer 真实数据迁移**：版本、模型、进程内 tokens、上下文上限、权限/MCP/网关；缺失字段留白；迁移 `_footer_env_signature` 去重。
7. **L2.6 删除独立性能条与旧兼容路径**：单独 commit，便于 revert；删除前确认 Footer 字段在真机稳定显示。

## 六、最终判断

**v1.3 可以继续作为 L2 实施规格；上一轮 P0 已基本闭合。**

还需要补进文档的最小集合：
1. ANSI → PT 片段转换器契约，或直接改输出 segments；
2. 流式 callback 穿透 `agent.graph`；
3. Message 模型扩充字段；
4. Editor 多行 Buffer 与 Enter/Shift+Enter 键位；
5. cwd 改 `workspace_root()`；
6. 固定窗格高度的降级条件；
7. 开工前核对远程 HEAD 与真机 L1 截图。

其余架构判断、四段布局、线程安全边界、真实数据省略口径、L2/L3 边界划分，v1.3 写得正确，可直接交给开发 Agent 执行。

## 七、给执行 Agent 的强制施工纪律（硬性要求，不得擅自更改）

### 7.1 执行原则

1. **严格按本评审第五节施工顺序推进，不允许跳步、合并步骤或调换顺序。** L1 截图门没过，不得进入 L2.1；静态 Layout 未验收，不得接流式；Footer 真实数据未在真机稳定显示，不得删除旧性能条。
2. **规格里写死的口径不得擅自改。** 背景跟随终端、不刷全屏背景；缺字段留白，不填假数据、不照搬 Pi 的 LSP/RIK 状态；Footer 迁移必须保留 `_footer_env_signature` 去重；Editor 全程只能存在一份。
3. **遇到问题先解决问题，不允许绕过规格自行另起方案。** 某条要求代码上跑不通时，先回到本评审和 v1.3 规格核对目标行为，最小范围修改实现；需要偏离规格（比如换控件类型、改键位、改数据源）必须先回报，由老大确认后再动，不得在提交里偷偷改。
4. **不删除旧兼容路径，直到对应步骤验收通过。** 旧渲染函数、旧 Footer、旧性能条在 L2.6 之前一律保留；L2.6 删除独立性能条与旧路径必须单独 commit，保证可以一键 revert。
5. **每一步交付必须附自测证据。** 单测命令、node 自检、dry-run、离线 E2E、故障注入结果原样贴出；真机截图附在 UI 相关步骤后面。测试不绿不许进下一步。

### 7.2 开工前必须完成的前置检查（对应 R1、R8）

- 执行 `git fetch origin && git status` 和 `git ls-remote origin`，确认基线 HEAD 为 `9d766f1`；本地与远程不一致先说明，不基于旧提交改代码。
- 跑通 `python -m unittest discover -s tests -q`，确认 386 项全绿；再跑 `node --test magpie-plugin/personal-agent.test.mjs`。
- 留存一张宽屏真机 L1 截图，与 Pi 参考并排核对：Header 12 行、用户消息蓝底、Editor 一份、Footer 层级；同时回填 `SPEC-UI-replica-v3.md` 第 15 节 L1 勾选并链接 `docs/acceptance-phaseIV-L1.md`。
- 以上任意一项不满足，停下回报，不得进入 L2.1。

### 7.3 必须落实的实现契约（对应 R2–R7，逐条验收）

**R2 片段输出契约**
- 二选一落地，不许留未定义的 `to_fragments` 占位函数：要么写完整 ANSI → PT fragment 转换器（覆盖前景、背景、bold、复位），并补逐行片段单元测试；要么新增 `render_*_segments(width, state)` 直接输出 PT 片段，旧字符串渲染器只留给 `--once`、管道、测试快照。
- Chat Buffer 禁止拼 ANSI 字符串；颜色、底色一律走 PT 片段/style。

**R3 流式回调穿透状态机**
- 回调对象通过 graph state 或显式 callback registry 注入；`llm.chat()` 只负责调用回调，不持有 UI 引用。
- UI 必须能收到：文本 chunk、工具开始/结束/成功/失败、首块 TTFT 时间点、工具回调后的下一轮模型回复；禁止 UI 直接轮询 LLM 内部变量。

**R4 Message 模型字段**
- 在 `role, text, state, tool_name, ts, usage` 基础上补齐：`id`、`tool_calls`（工具名、参数、状态、耗时）、`model`、`provider`、`copy_text`、`finish_reason`、`error`、`streaming`。
- Chat 渲染只依赖消息模型，不直接持有 PT Buffer 文本。

**R5 Editor 多行与键位**
- Buffer 切 `multiline=True` 后，自定义 Enter 提交；Shift+Enter（Windows 兼容 Alt+Enter）插入换行；补全菜单打开时 Enter/Tab 先选候选；↑↓ 历史与菜单移动不得冲突。
- L2.1 静态阶段可先单行，多行增高放到 Editor 专门步骤，不得在 Layout 步骤提前耦合。

**R6 cwd 数据源**
- `cli/app.py:427`、`:456`、`:662`、`:746` 四处 cwd 统一改取 `config.workspace_root()`；打包态按 `AGENT_WORKSPACE`、安装目录兜底。禁止再用 `Path.cwd()` 作为显示目录。

**R7 窗格高度降级**
- 正常高度：Header 12 行、Footer 3 行、Editor min 2 行；降级高度：Header 可隐藏或退单行，Footer 动态 1 行，Editor 1 行；Chat 窗口高度不得为负，剩余高度不足时优先保 Chat 可读。条件分支必须写成代码判断，不能只写在文档描述里。

### 7.4 独立遗留项不得遗漏（对应 R9）

- `tools/file_tools.py:143` `write_file`、`:206` `edit_file` 尚未接 readonly/ask/auto 权限闸门（对照 `tools/shell_tool.py:176–193`）。这与 UI 改造独立，L2 施工期间不得顺手跳过；本次任务范围是否包含此项，开工前由老大明确，包含则同批验收。

### 7.5 禁止事项清单

- 禁止把 `FormattedTextControl` 当可编辑 Editor；
- 禁止工作线程直接操作 PT Buffer，刷新只能走 `loop.call_soon_threadsafe(app.invalidate)`；
- 禁止为了让 Footer 好看伪造 effort、上下文上限、cost 等不存在的数据；
- 禁止在 L2.6 之前删除旧渲染、旧 Footer、旧性能条；
- 禁止跳过单测/离线脚本直接提交 UI 改动；
- 禁止把 Pi 的 LSP、RIK、鼠标 Copy、工具折叠卡片、thinking 分级色、滚动条细节等 L3 内容提前塞进 L2。
