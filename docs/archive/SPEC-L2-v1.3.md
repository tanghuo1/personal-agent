# pi 界面复刻 · L2 全屏实施规格 v1.3

- 版本：v1.3（2026-12-01 22:3x，仓库复核版）
- 基线：`tanghuo1/personal-agent` HEAD `9d766f1`（本地与远程一致，工作区干净）
- **取代 v1.1 / v1.2**。前两版把"修 L1"当成待办，实际 **L1 已验收完成**，见下文。
- 定位：`SPEC-UI-replica-v3.md` 的 **L2 实施补充**，不覆盖 v3 的 L1/L2/L3 口径。

---

## 0. 现状快照（这是本版和前两版最大的区别）

### 0.1 L1 已完成

`docs/acceptance-phaseIV-L1.md`：**14 条全通过（通过 14 / 部分 0 / 不通过 0）**，386 项离线回归 `Ran 386 tests ... OK`。

已落地、**不要再改**的东西：

| 项 | 证据 |
|---|---|
| Header 12 行 + 列宽算法 | `test_ui_v3_l1.HeaderTests.test_header_is_twelve_lines_at_120`、`test_column_widths_at_100`（left 68 / right 27） |
| Logo 7×12、第 3–6 行有效 | `HEADER_LOGO`（`cli/render.py:90`）**已经是 12×4 定稿**，不要动 |
| 命令只显示名称 | `test_welcome_card_lists_command_names_only` |
| 分区接真实扫描 | `_meta_sections()` → `scan_skills()` / `scan_prompts()` / `list_mcp_servers()` |
| 用户消息整行 `#213B49` + `[Copy]` | `test_user_message_full_width_background_with_padding` |
| 助手消息无标题头 | `test_assistant_message_has_no_bold_or_header` |
| Editor 真实控件 | `build_prompt_application`（`cli/completion.py:540–628`）：`Frame` + `BufferControl` + 补全浮层 |
| Footer 去重 | `_footer_env_signature`（`cli/app.py:743`），相同状态整块只打印一次 |
| 不刷全屏背景 | `test_no_fullscreen_background_in_surfaces` |

**结论：现在该做的是 L2，不是回头修 L1。**

### 0.2 L2 未做（本文件的范围）

`docs/acceptance-phaseIV-L1.md` 第四节明确：Header / Footer 仍是字符串渲染层（`print` + scrollback），Editor 是 prompt_toolkit **行内**控件（`full_screen=False`），不接管全屏布局，没有固定窗格、滚动区、鼠标区域。

### 0.3 一个文档不一致（建议顺手修）

`SPEC-UI-replica-v3.md` 第 15 节 L1 清单仍是 `- [ ]` 全未勾选，但 acceptance 文档写"已回填、14/14 通过"。建议把 SPEC 的 L1 清单勾上并注明验收文件，避免后续 agent 重复做 L1。

---

## 1. L2 目标（对应 v3 第 15 节 L2 六条）

- [ ] Header 固定、对话区可滚动、Footer 固定 3 行、Editor 固定底部
- [ ] 流式回复自动追加并滚到底；working spinner 随开始/结束更新
- [ ] 性能字段进入 Footer；独立性能条在确认稳定后移除
- [ ] 补全、历史、Ctrl+C / Ctrl+D 在全屏模式保留
- [ ] 非 TTY / 一次性模式仍走纯文本降级
- [ ] Windows 打包后尺寸、光标、颜色、滚动回归

**边界**：L2 不做鼠标 `[Copy]`、工具折叠卡、thinking 分级色（属 L3）。

---

## 2. 可复用资产（L2 不是重写）

| 资产 | 位置 | L2 怎么用 |
|---|---|---|
| 输入控件 | `cli/completion.py:540–628` `build_prompt_application()` | **扩它的 Layout**，不是新建 Application |
| 行内渲染 | `cli/render.py`：`render_header:925` / `render_footer_bar:1456` / `render_editor:1852` | 直接复用其返回的字符串，转成 PT 片段 |
| Footer 去重 | `cli/app.py:743 _footer_env_signature` | 迁进 L2 的 footer 状态机，别丢 |
| 非 TTY 降级 | `cli/app.py:130 _interactive_input_enabled()` | L2 分支必须保留这条前置判断 |
| 指标 | `agent/llm.py._record_metrics/_record_usage` | 供 Footer 取数 |
| 上下文上限 | `agent/config.py:420 get_context_window()` | 可返回 None，Footer 按 None 处理 |

---

## 3. 架构改造

### 3.1 现状

`cli/app.py:976 _run_repl`：print 首屏 → 循环 print footer（带去重）→ `_LineReader.read()` 起一个 `full_screen=False` 的独立 Application 收一行 → 再 print 回复。

症状（仍然存在）：输入框每轮销毁重建、Footer 会滚走、消息与输入框交错、间距不稳。

### 3.2 目标：把"每轮一个 Application"改成"一个 Application 管四段"

```
Header   固定 12 行（用 render_header 的字符串）
Chat     剩余高度，可滚动
Footer   固定 3 行（行 1 状态 / 行 2 模型 / 行 3 扩展，可空）
Editor   固定底部（复用 Frame + BufferControl）
```

### 3.3 骨架（修正 Editor 控件类型）

```python
# ✅ Editor：可编辑 Buffer（扩 build_prompt_application 的 Layout）
editor_window = Window(
    BufferControl(buffer=editor_buffer,
                  input_processors=[_placeholder_processor(editor_buffer, placeholder)]),
    height=D(min=2),
    get_line_prefix=lambda ln, wc: [("class:editor.prompt", "> ")],
)
frame = _rounded_frame(editor_window)

# ✅ Chat：只读，从消息模型渲染（不要用 Buffer 塞文本）
chat_window = Window(
    FormattedTextControl(lambda: render_chat(messages, width)),
    wrap_lines=True,
)

# ✅ Header / Footer：复用现有字符串渲染器，转 PT 片段
app = Application(
    layout=Layout(HSplit([
        Window(FormattedTextControl(lambda: to_fragments(render_header(...))), height=D.exact(12)),
        chat_window,
        Window(FormattedTextControl(lambda: render_footer(state, width)), height=D.exact(3)),
        frame,
    ]), focused_element=editor_window),
    full_screen=True,
    mouse_support=True,
)
```

❌ 禁止 `Window(FormattedTextControl(lambda: editor_text()))` 当输入框——不可编辑、无光标、无历史、无补全。

### 3.4 消息模型（新增）

```python
@dataclass
class Message:
    role: str              # user | assistant | tool | system
    text: str
    state: str = "done"    # pending | done | error
    tool_name: str = ""
    ts: float = 0.0
    usage: dict | None = None
```

- Chat 从 `list[Message]` 渲染，**禁止把 ANSI 串拼进 Buffer**。
- 需要"选中复制纯文本"时用只读 `BufferControl` + 自定义 processor，数据源仍是同一模型。

### 3.5 线程安全（硬要求）

```
Agent 工作线程 ──▶ 线程安全状态对象（messages / footer 快照）
                     └─ loop.call_soon_threadsafe(app.invalidate)
主线程 ──▶ 读状态 → 渲染 → 绘制
```

- 工作线程**不得**直接改 PT 控件内部 Buffer，也不得直接调 `app.invalidate()`。
- 补一条单测：后台线程跑完一轮，主线程能观察到状态、无异常。

### 3.6 流式（前置任务，不是 UI 活）

`agent/llm.py:354` 当前 `client.chat.completions.create(**kwargs)`，**非流式**；`:368` 固定 `first_content_at=None`，注释按 v3 9.1 不伪造 TTFT。

L2 的"流式追加"必须先做后端：

1. `stream=True` + `delta.content` 拼接；
2. `delta.tool_calls` 分片合并（index / id / function.arguments 累加）；
3. finish_reason、usage（流式可能缺，缺则省略，不补 0）；
4. 回调契约：`on_chunk(text)` / `on_tool_state(name, state)` / `on_first_content(ts)`；
5. 非流式兜底：网关不支持时整段返回，TTFT 留空。

**后端没这层，UI 只能整段出现，不要假装流式。**

---

## 4. 尺寸常量（已复核，与 L1 实现一致）

```
W = 终端宽
inner = W - 2
right = clamp(round(inner * 0.28), 16, 28)
left  = inner - 3 - right
MIN_LEFT_WIDTH 28 / MIN_TIPS_WIDTH 16 / MAX_TIPS_WIDTH 28 / COLUMN_GAP 3
Header 12 行 = 1 + 10 + 1
Logo 7 行 × 12 列（第 3–6 行有效）
Footer 2~3 行，左右最小间距 2
Editor 左内边距 2
```

| W | inner | left | right |
|---|---|---|---|
| 80 | 78 | 53 | 22 |
| 100 | 98 | 68 | 27 |
| 120 | 118 | 87 | 28 |
| 140 | 138 | 107 | 28 |
| 200 | 198 | 167 | 28 |

### 4.1 短终端降级（新增，L2 必须定义）

| 条件 | 降级 |
|---|---|
| W < 60 | 隐藏右栏（`use_tips=False`） |
| W < 30 | Header 退化为单行纯文本 |
| 高度 < 20 | Footer 压到 1 行，Editor 单行 |
| 高度 < 14 | 隐藏 Header，只留 Chat + Editor |
| Chat 高度 < 3 | 优先保 Chat，Footer 1 行、Editor 1 行 |

### 4.2 缩放

`on_resize` 重算宽度并 `invalidate()`；宽度**只在顶层算一次**，四段共享。禁止各渲染函数内部再调 `terminal_width()`。

---

## 5. 组件规格（L2 增量）

### 5.1 Header

复用 `render_header()` 的字符串，**不改内容**。L2 只改承载方式（`print` → `Window(height=12)`）。

### 5.2 Chat

- 用户消息：整行 `#213B49` 底 + 左右 1 空格；下方右对齐 `[Copy]`（muted）
- 助手消息：Markdown 按 `md_*` 令牌
- 工具：单行摘要（`✓ bash · ls -la · 0.4s`），L3 才做折叠卡
- 消息间 1 空行；追加后滚到底

### 5.3 Footer（缺数据就留白，禁止填假数）

```
● v0.1.0 ● working 1s            ██████ 42.0% ● 9.2k/1.0m
opencode-zen · deepseek-v4.1-flash-free
● 权限 确认 | MCP 3/3 | 网关在线
```

| 字段 | 数据源 | 缺失处理 |
|---|---|---|
| runtime | `read_version()` | 恒有 |
| timer | 本轮耗时 | idle 省略 |
| context bar/pct | `_context_limit()` + usage | **上限 None → 只显示已用 token，不显示 `%` 和 `/limit`**（L1 已这样做，别退回去） |
| tokens | `_usage_snapshot()` 进程内累计 | 无则省略（**不要与 Magpie `/usage` 周期汇总混用**） |
| cost | `_footer_kwargs()` 现固定 `None` | `None` 时省略，**不写 `$0.00`** |
| effort | `Settings` 无此字段 | 省略；要显示先加配置 |
| 行 3 | 权限模式 / MCP / 网关 | **不照搬 LSP / RIK 文案** |

> L1 的 `_footer_env_signature` 去重逻辑要一起迁：环境不变只刷状态行。

### 5.4 Editor

- 复用 `_rounded_frame` + `BufferControl`
- 提示符 `> `、左缩进 2、圆角 `╭╮╰╯`
- working 时上边框嵌 spinner
- 键位：`Enter` 提交 / `Shift+Enter` 换行 / 菜单开时 `Enter`·`Tab` 选中 / `Esc` 关菜单 / `↑↓` 历史 / `Ctrl+D` 空输入退出 / `Ctrl+C` 中断
- 多行与 `↑ n more` 边框属 L2 新增（L1 是 `multiline=False`）

---

## 6. 施工顺序（L2.1 → L2.6）

| 步 | 内容 | Done |
|---|---|---|
| **L2.1** | 把 `build_prompt_application` 扩成四段 Layout（Header/Chat/Footer/Editor 先接静态数据） | 启动后顶栏钉住、输入框只有一份、缩放不断裂 |
| **L2.2** | Chat 消息模型 + `FormattedTextControl` 渲染（先整段回显，不流式） | 发消息 → 蓝底 → 回复出现 → 内容超长上滚，顶栏不动 |
| **L2.3** | 后台线程 + 状态对象 + `call_soon_threadsafe` | 并发跑 3 轮无异常，有单测 |
| **L2.4** | 流式后端（`stream=True` + delta 合并 + 回调）+ UI 追加 | 逐块显示；不支持时整段 + TTFT 空 |
| **L2.5** | Footer 接真实数据 + `_footer_env_signature` 迁移 | 版本/模型/tokens/context 正确；缺字段留白 |
| **L2.6** | 删独立性能条 + 旧兼容路径（**单独 commit**） | v3 第 15 节 L2 六条全过 |

回滚策略：L2.6 的删除单独一个 commit，出问题 revert 即可恢复 L1 行为。

---

## 7. 禁止事项（14 条）

1. 禁止用 `FormattedTextControl` 做 Editor
2. 禁止 `buffer.text += chunk` 承载带色消息
3. 禁止工作线程直接改控件或直接 `invalidate()`
4. 禁止在 Footer 填假数据（effort / cost / 上限）
5. 禁止照搬 Pi 的 LSP / RIK 文案
6. 禁止在 print 流里画输入框
7. 禁止每轮重复打印 cwd / 模型 / 状态（L1 已修，别退回去）
8. 禁止放大 logo 或改 12×4 定稿
9. 禁止多个函数各自调 `terminal_width()`
10. 禁止用 `len()` 算中文宽度
11. 禁止混用 rich Console 与 PT 实时输出
12. 禁止破坏非 TTY / `--once` / 管道 / `NO_COLOR` 降级
13. 禁止把本机 pi 路径写进仓库代码 / 测试 / README
14. 禁止在 L2 阶段做 L3 的事（鼠标 Copy / 折叠卡 / thinking 色）

---

## 8. 验收

### 8.1 L2 六条（v3 第 15 节）

见第 1 节，逐条打勾。

### 8.2 补充验收

- 窗口 60→200 列连续缩放，四段边框始终 = W
- 终端高度 12 行时：Header 隐藏、Footer 1 行、Chat 仍可读
- 后台线程并发 3 轮，无竞态、无光标错乱
- 非 TTY：`echo "你好" | python main.py` 输出纯文本，无 ANSI、无全屏
- `NO_COLOR=1`：零 ANSI 转义
- 386 项测试全绿（L2 改动不能弄红 L1 用例）

### 8.3 视觉

与 pi 并排截图：顶栏 12 行钉住、输入框一份、Footer 3 行、消息蓝底。

---

## 9. 已知限制（沿用 acceptance 文档，L2 仍受约束）

1. 费用无数据源：`_footer_kwargs()` 固定 `None`，Footer 不显示费用
2. 上下文上限只有 `CONTEXT_WINDOW` 一档，模型元数据未接
3. TTFT 只对流式有意义，非流式恒空
4. `↑ n more` 边框只有静态渲染有，多行编辑属 L2
5. `render_editor()` 静态函数保留给非 TTY 快照与测试，TTY 走真实控件（两套要分别维护）
6. `↑↓` 历史/补全在自动化里只能用 VT100 管道验证
7. 只有深色主题一套令牌
8. Windows 老 conhost truecolor 降色未真机回归
9. 分区超宽最终形态是"换行续排 + `+N` 省略"，不是无限换行

---

## 10. 本次复核记录（对 v1.2 的修正）

| v1.2 的断言 | 复核结果 |
|---|---|
| theme.py「78 个令牌」 | ❌ 实为 `TOKEN_HEX` **36 个键**（`V3_TOKENS` 36 + `TOKENS` 10 别名，别名是子集） |
| 「需要新增 user_message_bg / tool_*_bg / md_*」 | ❌ **全部已存在**（`cli/theme.py:96–140`） |
| 「L1 未验收，不得进 L2」 | ❌ **L1 已验收 14/14**（`docs/acceptance-phaseIV-L1.md`），可以进 L2 |
| 「logo 是 18×5 放大版，要换回 12×4」 | ❌ `HEADER_LOGO`（`render.py:90`）**已经是 12×4** |
| 「必须修的 13 处」 | ❌ 大部分已在 L1 修完（Header/分区/消息/Footer 去重/不刷背景） |
| 「每轮重复打印 cwd/模型」 | ⚠️ 已有 `_footer_env_signature` 去重，不再每轮重复 |
| 「输入框宽度 740/725/1000」 | ⚠️ 那是旧截图；现在是 PT Frame 控件，宽度自适应 |
| Editor 用 `BufferControl` | ✅ 成立（`completion.py:569`） |
| 流式是后端改造 | ✅ 成立（`llm.py:354` 无 `stream`） |
| 线程安全用 `call_soon_threadsafe` | ✅ 成立 |
| Chat 用消息模型，不塞 ANSI 进 Buffer | ✅ 成立 |
| Footer 缺数据就省略 | ✅ 成立（且 L1 已按此实现） |
| Pi 版本是 1.7.0（评审说 1.6.1） | ✅ 本机 `package.json` = 1.7.0；截图顶框也是 v1.7.0 |

### 复核用到的命令

```bash
cd D:/私人agent
git log --oneline -5                    # 9d766f1
git ls-remote origin                    # 与本地一致
wc -l cli/app.py cli/completion.py cli/render.py cli/theme.py
grep -n "BufferControl(" cli/completion.py      # 569
grep -n "full_screen=" cli/completion.py        # 624
grep -n "client.chat.completions.create" agent/llm.py   # 354
grep -n "first_content_at=None" agent/llm.py    # 368
grep -n "def get_context_window" agent/config.py # 420
grep -rh "def test_" tests/*.py | wc -l         # 386
sed -n '96,140p' cli/theme.py | grep -c '":'     # 36
grep -n "LOGO" -A 10 cli/render.py               # 已是 12×4
```

---

## 11. 一句话

> **L1 已经做完了，别再回头修；L2 只做四件事：四段布局、消息模型、线程安全、流式后端。Footer 缺数据就留白，控件只吃状态不跨线程。**
