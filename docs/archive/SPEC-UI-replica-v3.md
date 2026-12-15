# SPEC-UI-replica-v3：Pi TUI 对齐合并规格

基线：仓库 HEAD `bd6f850`；合并来源：`SPEC-UI-replica-v2.md`（代码现状定位）+ `REVIEW-pi-TUI方案.md`（Pi-open-tui 方案评审与修正口径）。
日期：2026-12-01
目标：一份可直接交给开发 Agent 执行的 UI 规格；先完成 L1 行式渲染一致，再评估 L2 全屏 TUI，最后做 L3 细节移植。

## 1. 最终结论

### 1.1 根因判断
当前界面不像 Pi，首要原因不是配色，而是渲染模型和数据接线：

1. 当前 REPL 是 print/scrollback 行式输出；Pi 参考界面是固定顶栏、中部滚动对话区、固定 3 行 footer、固定底部输入框的 TUI。
2. Skills / Prompts / Extensions 分区数据源为空，空条目被渲染层整区隐藏。
3. Footer 在每轮循环重复打印；行式终端无法擦除历史中的旧 footer。
4. 输入框仍是裸提示符，没有 Pi 的圆角边框、提示符和缩进。
5. Welcome 卡片把命令描述也展示出来，密度和留白偏离 Pi。
6. 用户消息缺少专用底色；助手正文被整体加粗；工具摘要插在对话流中显得杂乱。
7. TTFT、TPS、上下文窗口上限尚未接入；性能条字段和 footer 进度条不完整。

### 1.2 采用的架构口径
- **L1**：不改全屏框架，在现有字符串渲染层修主题、Header、分区、消息、Editor 边框、指标和上下文上限；保留现有离线测试、dry-run、E2E、打包路径。
- **L2**：L1 截图通过且回归全绿后，再把 `_run_repl` 迁移到固定窗格 TUI；选型在 prompt_toolkit `Layout/Window/Buffer` 与 Textual 之间单独评审。
- **L3**：移植鼠标 Copy、工具折叠卡片、thinking 分级颜色、代码块 Copy、spinner 与滚动条细节。

### 1.3 与 v2 的关键修正
| 议题 | v2 旧口径 | v3 最终口径 |
| --- | --- | --- |
| 终端背景 | 铺 `#1F2025` 全屏底色 | **不刷全屏背景，跟随终端**；`bg` 仅作参考令牌，渲染层不得输出背景填充 |
| 用户消息底色 | surface 浅底面板 | `user_message_bg=#213b49` 整行底色 |
| 性能条 | 永久独立 | L1 保留独立性能条；L2 合并进 footer 后删除独立条 |
| Footer | 单行三列 + 下方环境行 | L1 去重并补字段；L2 目标常驻 3 行 |
| 框架 | Rich + prompt_toolkit，再评估 Textual | L1 继续 print 字符串；L2 统一 TUI 渲染栈，避免 Rich/全屏 PT 混用 |
| Logo | 放大紫色方块 | 7 行数组、12 列、4 行图形；品牌字形由用户确认 |
| 本机 Pi 源码路径 | 未列入 | 仅调研参考；仓库代码、测试、打包不得硬编码 `C:\Users\aaa\...` 或 `~/.pi/...` |

## 2. 现状代码定位（L1 修改前保持以代码为准）

### 2.1 模块清单
- `cli/app.py`：REPL 流程、状态汇总、Skills/Prompts/MCP 分区数据、footer 入参、工具 observer。
- `cli/render.py`：Header/Hero、资源分区、警告树、横幅、用户/助手消息、性能条、footer、宽度工具。
- `cli/theme.py`：主题令牌、ANSI 与 Rich 样式转换；不得在渲染函数写零散色值。
- `cli/commands.py`：命令注册表、命令帮助文本、斜杠命令补全数据来源。
- `agent/skills.py`：`scan_skills()`、`scan_prompts()`、`skill_command_entries()`、`prompt_command_entries()`。
- `agent/mcp_bridge.py`：`list_mcp_servers()`、`get_mcp_status()`，提供 Extensions 分区与 footer MCP 计数。

### 2.2 已确认的渲染现状
- 对话消息、分区、横幅、footer 均通过 `print(render_xxx())` 输出；render 函数返回字符串。
- prompt_toolkit 当前只负责 `PromptSession.prompt()`、补全菜单、历史记录和键绑定，不绘制全屏 Window。
- `render.py` 中旧 `Console` 只属于兼容旧 splash 的局部路径；L1 不扩大 Rich Console 使用范围。
- 现有 `render_perf_strip()`、`render_footer_bar()`、`render_sections()`、`render_warning_tree()` 已有基础实现，优先修接线和样式，不一次性删除旧函数。

## 3. 主题令牌（v3）

### 3.1 基础前景与状态色
| 令牌 | Hex | 用途 |
| --- | --- | --- |
| `accent` | `#a798d7` | Logo、边框、命令名、列表项、行内代码、编辑器提示符 |
| `border` | `#5fa8cc` | 普通边框，Pi 中使用较少 |
| `border_accent` | `#a08ed5` | 强调边框；Header/Editor 边框实际优先用 accent |
| `border_muted` | `#768186` | 次要分隔线 |
| `text` | `#dee0e1` | 主文字 |
| `muted` | `#9da5a9` | 次要文字、命令、说明 |
| `dim` | `#7e888e` | 路径、元信息、footer、Copy 默认色 |
| `success` | `#68b78d` | 工具成功、在线、diff 新增 |
| `warning` | `#cd9a22` | 警告、Markdown 标题、黄框、上下文高占用 |
| `error` | `#ea7f81` | 错误、diff 删除、上下文超限 |
| `link` | `#69add0` | Markdown 链接 |

### 3.2 消息与工具底色
| 令牌 | Hex | 用途 |
| --- | --- | --- |
| `user_message_bg` | `#213b49` | 用户消息整行底色；选中项同色 |
| `user_message_text` | `#dee0e1` | 用户消息文字 |
| `custom_message_bg` | `#3a3055` | 自定义系统消息底色 |
| `tool_pending_bg` | `#34383a` | 工具运行中底色 |
| `tool_success_bg` | `#254131` | 工具成功底色 |
| `tool_error_bg` | `#5b282a` | 工具失败底色 |

### 3.3 Markdown 色
| 令牌 | Hex |
| --- | --- |
| `md_heading` | `#cd9a22` |
| `md_link` | `#69add0` |
| `md_link_url` | `#9da5a9` |
| `md_code` | `#a798d7` |
| `md_code_block` | `#68b78d` |
| `md_code_block_border` | `#9da5a9` |
| `md_quote` / `md_hr` | `#9da5a9` |
| `md_list_bullet` | `#a798d7` |

### 3.4 背景规则（强制）
- **不输出全屏背景填充**；终端背景由用户终端主题决定。
- `bg` 令牌可保留为文档参考色，但 `Style` 不得提供全屏背景包装；渲染函数不得输出清屏背景块。
- 局部组件可使用专用底色令牌：用户消息、工具状态、自定义消息。
- 非 TTY、管道、`NO_COLOR` 模式不输出背景 ANSI。
- `surface` 只在确实需要局部面板底色时使用；不得用它铺满整个终端。

### 3.5 Thinking 分级色（L3 使用，L1 可先定义不启用）
`thinking_off #6c767b`、`thinking_minimal #68808d`、`thinking_low #5489a4`、`thinking_medium #6185cc`、`thinking_high #9776e5`、`thinking_xhigh #de54c1`、`thinking_max #fe5462`；bash 模式 `#5eb286`。

## 4. Header / Hero 规格

### 4.1 整体结构
```text
W = 终端宽度
innerWidth = W - 2
Header 总高 = 顶边框 1 + 内容 10 + 底边框 1 = 12 行
```
左右两列逐行拼接，列之间固定为 ` │ `（左右各 1 空格，合计 gap = 3 列）。

### 4.2 边框与标题行
- 边框字符：`╭ ╮ ╰ ╯ ─ │`，颜色走 accent。
- 顶边框标题位：`╭─── <品牌名> v<版本号> ─────`；版本号用 text，品牌名用 accent。
- 窄屏（`W < 8` 或标题为空）退化为 `╭` + `─ × (W-2)` + `╮`。
- 底边框：`╰` + `─ × innerWidth` + `╯`。

### 4.3 列宽算法（固定数值，不自行调整）
```python
MIN_LEFT_WIDTH = 28
MIN_TIPS_WIDTH = 16
MAX_TIPS_WIDTH = 28
COLUMN_GAP = 3

if innerWidth <= 0:
    left, right, use_tips = 0, 0, False
elif innerWidth < MIN_LEFT_WIDTH + COLUMN_GAP + MIN_TIPS_WIDTH:
    left, right, use_tips = innerWidth, 0, False
else:
    right = min(MAX_TIPS_WIDTH, max(MIN_TIPS_WIDTH, round(innerWidth * 0.28)))
    left = innerWidth - COLUMN_GAP - right
    if left < MIN_LEFT_WIDTH:
        left = MIN_LEFT_WIDTH
        right = innerWidth - COLUMN_GAP - left
    if left <= right:
        left = ceil((innerWidth - COLUMN_GAP) * 0.65)
        right = innerWidth - COLUMN_GAP - left
    if right < MIN_TIPS_WIDTH or left < MIN_LEFT_WIDTH:
        left, right, use_tips = innerWidth, 0, False
    else:
        use_tips = True
```
参考值：`W=100 → inner=98 → right=27, left=68`。

### 4.4 左列 10 行
| 行 | 内容 | 样式 |
| --- | --- | --- |
| 1–7 | Logo 7 行，每行 center 到 leftWidth | accent |
| 8 | 标语（默认 `Let's build something great`；私人助理文案待确认） | bold text |
| 9 | `<provider>/<model> · effort 或权限状态` | muted |
| 10 | 当前工作目录；home 替换为 `~` | dim |

左列文字整块居中，不左对齐。待办数、轮次、会话状态不放 Hero，移入 footer。

### 4.5 右列 10 行
| 行 | 内容 | 样式 |
| --- | --- | --- |
| 1 | 空 | — |
| 2 | `Welcome` | accent + bold |
| 3 | `Ask <品牌名> anything` | muted |
| 4 | `─ × max(8, min(rightWidth, 22))` | accent |
| 5 | `Commands` | accent + bold |
| 6–9 | 最多 4 条斜杠命令，只显示命令名 | muted |
| 10 | 空 | — |

命令描述只出现在 `/help` 和补全详情列，不进入 Header 卡片。

### 4.6 Logo 口径
- 实现数组固定 **7 行、12 列**；有效图形 4 行（第 3–6 行），前 2 行和末 1 行留白。
- 每行补齐到 12 列；渲染时 center 到 leftWidth，再 padRight。
- 笔画按 3 列色块对齐；颜色只走 accent 令牌。
- 方案中的 `Ti` 字形仅为候选；当前仓库品牌“私人助理”，最终 Logo 字形、品牌名和标语需用户确认后固化常量。

候选点阵（7 行 × 12 列，图形行第 3–6 行）：
```text
"            ",
"            ",
"█████████   ",
"   ███   ███",
"   ███   ███",
"   ███   ███",
"            ",
```

## 5. 资源分区：Skills / Prompts / Extensions

### 5.1 渲染规则
- 标签：`[Skills]`、`[Prompts]`、`[Extensions]`；标签颜色 L1 先取 dim，真机核对后可切 muted。
- 资源名逗号分隔，一行排布，超宽自动换行；名称颜色 accent。
- 分区之间空 1 行；标签与内容之间一个空格。
- 文件路径、`(shaped)`、`(skipped)` 用 dim；说明括号用 dim。
- 只有对应注册表为空时整区隐藏；禁止输出空标题占位行。

### 5.2 数据接线
| 分区 | 数据源 | 展示字段 |
| --- | --- | --- |
| Skills | `agent.skills.scan_skills()` | 技能 name；项目目录优先，用户目录兜底 |
| Prompts | `agent.skills.scan_prompts()` | 模板名，映射为 `/<template-name>`；内置命令优先，同名模板不覆盖内置命令 |
| Extensions | `agent.mcp_bridge.list_mcp_servers()` | server name + online/offline 状态；无启用 server 时隐藏 |

### 5.3 Skill warnings
- 标签 `[Skill warnings]`，muted/dim。
- 汇总行 `⚠ N skill warning:` 用 warning 色。
- 明细行缩进 2 空格，`×` 开头；路径 dim；`(skipped)` 用 dim。
- 冲突数据来自 Skills 扫描 warnings；无冲突时隐藏。

### 5.4 横幅
复用 Package Updates 样式：warning 色边框、warning + bold 标题、正文 text/muted。用途：版本更新、网关离线、配置缺失、待确认权限提示。链接走 link 令牌。

## 6. 对话区规格

### 6.1 用户消息
- 整行底色 `user_message_bg=#213b49`；左右各 1 空格 padding。
- 文字 `user_message_text=#dee0e1`。
- 与上一块之间空 1 行；长文本折行，显示宽度按中文 2 列计算。
- `[Copy]` 在消息块最后一行下方右对齐；默认 dim，终端不做 hover 高亮。
- L3 再评估 Markdown 组件是否只铺内容宽度 + padding；L1 先按整行底色实现。

### 6.2 助手消息
- 无底色、无头像、无标题头；不输出“私人助理 main 待办 N”这类头部。
- 正文常规字重；不得整体 bold。加粗只留给品牌、标签、选中态和成功标记。
- Markdown 按第 3.3 节令牌上色：标题 warning、行内代码 accent、代码块绿 + muted 边框、列表符号 accent、链接 link。
- 与下一块之间空 1 行。

### 6.3 工具调用与结果
- L1：工具调用名和结果摘要渲染为次要色单行，背景可按 pending/success/error 使用对应工具底色。
- 工具行不得插入成醒目对话气泡；不得打断用户/助手消息层级。
- 调试 JSON 仅 debug 开关开启时显示。
- L3：再做折叠工具卡片、预览面板、代码块标题栏内嵌 Copy。

### 6.4 `[Copy]`
- 标签固定 `[Copy]`（含方括号）。
- 用户消息：最后一行下方右对齐。
- 代码块：L3 可改为代码框右上角围栏行 `╭─ ts ───── [Copy] ╮`。
- 鼠标点击复制属 L3；L1 先提供静态标签。

## 7. Footer 规格

### 7.1 L1 行式阶段目标
L1 不追求历史中只保留一条 footer；目标是：
- 不在历史消息中堆叠多余整块 footer；
- footer 字段归位：面包屑/当前技能或扩展、分支、状态耗时、待办次要字段、上下文进度、token、费用、模型/供应商、环境状态；
- cwd、模型行、环境行只在状态变化时重复；
- 输入框位于最新 footer 下方。

### 7.2 L2 常驻 3 行结构
```text
● runtime · working 1s        ██████ 45.8% · 4.4k/9.6k  ● ⬆4.4k ⬇110  ● $0.00
● provider · model · effort                               ● todo 1 · skills 3
● permission ask · source · MCP 2 online · gateway online
```
字段映射必须使用本仓库真实数据，不照搬 Pi 的 LSP/RIK：

| Pi 位置 | 本仓库映射 |
| --- | --- |
| runtime/版本号 | 程序版本 `read_version()` |
| timer/`working 1s` | 本轮耗时；idle 时隐藏 |
| contextBar/context | 上下文占用百分比、`used/limit` |
| tokens | 累计输入/输出 token |
| cost | 网关返回费用；无费用省略 `$`，不补 0 |
| 扩展模型段 | provider/model、effort 或权限状态 |
| 扩展计数段 | 待办数、Skills/Prompts 数量 |
| LSP/RIK 状态行 | 权限模式、打包态、MCP online/error 数、网关在线状态 |

### 7.3 Footer 规则
- 字体 dim；分隔符 `●` / `|`。
- 左右对齐：左侧文本 + 至少 2 空格填充 + 右侧文本。
- 上下文占用 >70% 用 warning；>90% 用 error。
- 超宽先截断右侧，末尾 `...`。
- L2 整块不换行，固定 3 行；无扩展字段时可只剩 1 行。

## 8. Editor / 输入框规格

### 8.1 静态边框（L1）
```text
╭─ ⠋ working ──────────────────────────────────────╮
│ > 输入的文本                                      │
╰──────────────────────────────────────────────────╯
```
- 圆角框 `╭ ╮ ╰ ╯ ─`；边框 accent；工作态可临时切 thinking 色。
- 左缩进 2 列（`EDITOR_FRAME_LEFT_INSET = 2`）。
- 提示符 `>` + 1 空格，accent；中文前缀 `你：` 可作为可配置备选，L1 不强制。
- 空输入显示 placeholder；块状光标。
- 多行输入时框高随行数增加；上下边框可预留 `↑ n more` / `↓ n more` 位置（L2 完整实现）。
- 非 TTY、管道、一次性模式退回裸 `input()`，不画框。

### 8.2 L2 交互要求
- Editor 固定在 footer 下方；提交后先回显用户消息（带底色），再追加流式助手回复。
- 流式期间上边框显示 working spinner；结束后清除。
- 现有斜杠补全、历史记录、Ctrl+C/Ctrl+D 行为必须保留；全屏框架选型后单独适配。

## 9. 指标与上下文上限

### 9.1 TTFT
- 记录模型请求发出时刻；
- 收到首个流式文本块或首个非工具结果内容时记录首 token 时刻；
- `TTFT = 首 token 时刻 - 请求发出时刻`；
- 非流式无首块事件时省略 TTFT，不伪造。

### 9.2 TPS
- `TPS = 输出 token 数 / 生成耗时`；
- 生成耗时为回复完整返回后的本轮耗时；
- 输出 token 缺失或耗时 ≤ 0 时省略 TPS。

### 9.3 上下文上限
- 优先模型元数据；其次 settings 显式配置；再次可配置默认上下文窗口。
- 上限未知时只显示已用 token，不显示百分比和 `/limit`。
- 不得用历史条数或已用 token 反推假上限。

### 9.4 性能条迁移
- L1：保留 `render_perf_strip()`，补齐 TPS/TTFT；缺字段省略，不显示 0。
- L2：性能字段合并进 footer 第 1 行；确认 footer 显示稳定后再删除独立性能条和旧兼容函数。

## 10. 宽度、降级与终端兼容

### 10.1 显示宽度
- 所有 pad、center、truncate、wrap 使用显示宽度；中文/全角符号计 2 列，emoji 按终端宽度规则处理。
- 现有 `_text_width`、`_pad`、`_truncate`、`_wrap_text` 需要补中文、emoji、全角标点测试。

### 10.2 宽度分级
- ≥100 列：Header 双列；命令名横向排列；进度条完整宽度。
- 70–99 列：Header 堆叠；命令换行；路径缩写末两级。
- <70 列：纯文本行序列；边框、进度块、费用按优先级裁剪。

### 10.3 降级模式
- 非 TTY、管道、日志重定向、`PERSONAL_AGENT_INPUT` 一次性模式：纯文本 print，不进入全屏布局，不画进度条和 Editor 边框。
- `NO_COLOR`：无 ANSI 颜色，但布局文本可读。
- Windows 老 conhost truecolor 可能降色；需在 Windows Terminal / ConPTY 真机回归。

## 11. 分阶段任务清单

### L1：行式渲染修正（不动 `_run_repl` 全屏结构）
1. **主题层**：按第 3 节替换/新增令牌；移除全屏背景输出；新增用户消息、工具状态、Markdown 背景/前景包装；补 ANSI 与 Rich 双路径。
2. **Header**：实现列宽算法；12 行结构；Logo 7 行数组预留；标语/模型/目录居中；命令卡片只列名称。
3. **资源分区**：接 Skills、Prompts、MCP Extensions；接入 Skill warnings 数据；空注册表隐藏。
4. **消息样式**：用户消息 `#213b49` 底色 + Copy 右下；助手去 bold、去标题头；工具摘要弱化单行。
5. **Editor 静态框**：新增 `render_editor()`；边框、提示符、左缩进、placeholder；非 TTY 降级。
6. **指标与上下文**：TTFT/TPS 采集；上下文上限来源接入；缺字段省略。
7. **Footer L1 去重**：字段归位；待办降级次要；重复环境行只在状态变化时刷新。

### L2：全屏 TUI 架构
前置：L1 宽屏截图通过；`compileall`、`unittest discover`、node 自检、dry-run、离线 E2E、故障注入、provider 自测、打包 dry-run 全绿。

1. 选型评审：prompt_toolkit `Layout + HSplit + Window + Buffer` vs Textual；复用现有补全/历史/键绑定为优先项。
2. 固定结构：Header 固定 → 对话区滚动 → Footer 3 行固定 → Editor 固定底部。
3. 流式回复追加缓冲并自动滚到底；工具状态更新 footer/Editor 边框。
4. 性能字段合并进 footer；移除独立性能条。
5. 保留非 TTY/一次性模式纯文本降级；回归 Windows 打包、光标位置、颜色和尺寸变化。

### L3：细节移植
- 鼠标区域复制 `[Copy]`；
- 工具调用折叠卡片与预览面板；
- thinking 分级颜色；
- Markdown 代码块标题栏内嵌 Copy；
- spinner 字符组、刷新频率、滚动条、窄屏截断细节。

## 12. 函数映射（开发执行用）

| 元素 | 现有函数 | L1 修改 | L2 后续 |
| --- | --- | --- | --- |
| Header 标题/品牌 | `render_title_row()` / `render_hero()` | 版本号并入 Header 标题位；保留旧函数兼容期 | 迁移为 `render_header()` 全屏固定 Window |
| 左列 Logo/文本 | `_hero_left_lines()` | 7 行 Logo；整块居中；移除 session_line | 接入 Header Window 固定高度 |
| 右列命令卡片 | `_card_rows()` | `detailed=False`；描述只进 `/help` 与补全 | 同 Header Window |
| 资源分区 | `render_sections()` | 规则不变；app 传入真实 Skills/Prompts/MCP | 滚动对话区首屏块 |
| 警告树 | `render_warning_tree()` | 接入扫描 warnings；warning 汇总行样式 | 滚动对话区块 |
| 横幅 | `render_banner()` | warning 边框/标题；版本更新与网关离线复用 | 滚动对话区块 |
| 用户消息 | `render_user_message()` | `user_message_bg` 底色；padding；Copy 右下 | 追加到对话 Buffer |
| 助手消息 | `render_assistant_message()` | 去整体 bold；去标题头；Markdown 令牌上色 | 流式追加 Buffer |
| 工具摘要 | `tool_call_line()` / `tool_result_line()` | 次要色单行；工具状态底色；不做气泡 | 折叠卡片（L3） |
| 性能条 | `render_perf_strip()` | 补齐 TTFT/TPS；缺字段省略 | 合并进 footer 后移除 |
| Footer | `render_footer_bar()` | 字段归位、上下文上限、L1 去重 | 固定 3 行 Window |
| Editor | 新增 `render_editor()` | 静态圆角边框、提示符、缩进、placeholder | 固定底部输入 Window |
| 宽度工具 | `_text_width/_pad/_truncate/_wrap_text` | 补中文/emoji/全角宽度测试 | 随 TUI 布局复用 |

## 13. 风险与工作量

| 事项 | 工作量/风险 | 说明 |
| --- | --- | --- |
| `theme.py` | 0.5 天，低风险 | 令牌替换、新增背景包装、双路径样式；不涉及交互流程 |
| `render.py` L1 | 约 1 天，中低风险 | 现有函数和测试较多；保留旧兼容函数，不一次性重写 |
| `app.py` L1 接线 | 约 0.5–1 天，中风险 | Skills/Prompts/MCP 数据、指标计时、footer 状态汇总 |
| L2 全屏框架 | 乐观 2–3 天；含测试与打包回归预留 4–6 天 | 流式回复、工具 observer、斜杠命令、降级路径、Windows 终端和 E2E 都需适配 |
| Logo | 10 分钟 | 点阵数组与居中；品牌字形确认除外 |
| 中文宽度 | 中风险 | 需补测试覆盖中文、emoji、全角标点，避免边框错位 |
| Windows truecolor | 中风险 | 老 conhost 降色；需 Windows Terminal/ConPTY 真机回归 |
| 渲染栈混用 | L1 低；L2 中 | L1 不扩大 Rich Console；L2 统一一套 TUI 渲染栈 |

## 14. 待真机核对项

1. `[Skills]` / `[Prompts]` 标签最终色：muted 还是 dim。
2. Editor 提示符：`>` 还是保留中文 `你：`；可配置默认值。
3. Working spinner 字符组、刷新频率与边框嵌入位置。
4. 用户消息底色铺满整行，还是只铺内容宽度 + padding。
5. `[Copy]` 激活色；终端无 hover 时使用 dim。
6. 上下文上限模型元数据字段名、settings 兜底、未知时显示口径。
7. 全屏模式下斜杠补全菜单、历史记录、Ctrl+C/Ctrl+D、鼠标焦点行为。
8. PyInstaller onedir 打包后 TUI 尺寸变化、光标位置、颜色和滚动回归。
9. 非 TTY、日志重定向、一次性模式不得误触发全屏布局。
10. Pi 本机 `node_modules` 与 `~/.pi` 路径只用于源码调研；不得写入仓库代码、测试断言或打包配置。

## 15. 验收清单

### L1 验收（2026-12-01 完成，见 `docs/acceptance-phaseIV-L1.md`：14/14 通过，386 项回归）
- [x] Header 总高 12 行；标题位为品牌名 + 版本号；列宽满足第 4.3 节算法。
- [x] Logo 为 7 行、12 列、4 行图形，颜色只走 accent 令牌。
- [x] Welcome 卡片命令只显示名称；描述不出现在卡片列。
- [x] Skills/Prompts/Extensions 有真实数据时显示；空注册表才隐藏。
- [x] Skill warnings 汇总行与明细行颜色、缩进符合第 5.3 节。
- [x] 用户消息 `#213b49` 底色、padding、右下 `[Copy]`。
- [x] 助手消息无标题头、常规字重；Markdown 颜色来自令牌。
- [x] 工具摘要为次要色单行，不插成对话气泡。
- [x] Editor 静态圆角边框、提示符、左缩进、placeholder；非 TTY 裸输入。
- [x] TTFT/TPS 在有数据时显示；缺字段省略；上下文上限未知时不显示假百分比。
- [x] Footer L1 不重复堆叠历史整块；字段使用本仓库真实数据。
- [x] 不输出全屏背景填充；所有颜色来自主题令牌。
- [x] 宽屏双列、中屏堆叠、窄屏纯文本；NO_COLOR/管道模式可读。
- [x] 离线回归全绿：`compileall`、`unittest discover`、node 插件自检、dry-run、离线 E2E、故障注入、provider 自测、打包 dry-run。

### L2 验收
- [ ] Header 固定、对话区可滚动、Footer 固定 3 行、Editor 固定底部。
- [ ] 流式回复自动追加并滚到底；working spinner 随开始/结束更新。
- [ ] 性能字段进入 footer；独立性能条在确认稳定后移除。
- [ ] 补全、历史记录、Ctrl+C/Ctrl+D 在全屏模式保留。
- [ ] 非 TTY/一次性模式仍走纯文本降级。
- [ ] Windows 打包后尺寸、光标、颜色、滚动回归通过。

### L3 验收
- [ ] Copy 标签鼠标区域可点击或具备等效复制入口。
- [ ] 工具调用折叠卡片与预览面板可用。
- [ ] thinking 分级颜色按状态切换。
- [ ] 代码块标题栏内嵌 Copy；spinner、滚动条、窄屏截断细节与 Pi 对齐。

## 16. 执行顺序建议

1. 先落地第 11 节 L1 第 1–3 项：主题、Header、资源分区接线。
2. 再做 L1 第 4–5 项：消息样式、静态 Editor。
3. 补齐指标、上下文上限和 Footer L1 去重。
4. 跑全部离线回归，出宽屏截图，按第 15 节 L1 清单与 Pi 并排核对。
5. L1 通过后再评审 L2 TUI 选型；不要在 L1 未稳定前迁移全屏布局。

> （注：部分内容由豆包 AI 生成）