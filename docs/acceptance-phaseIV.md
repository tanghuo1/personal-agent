# v4 阶段 IV 验收说明（UI 第一批，实际结果）

依据 `MASTER-PLAN-2026-12-01.md` 第 7 节（7.2 目标线框、7.3 元素对照、7.4 布局规则、7.5 配色令牌、7.8 降级规则、7.9 验收清单）。仓库没有 `SPEC-CLI-v4.md`，本阶段规格以该计划为准。

本文只覆盖**第一批**：标题行、Hero、分区、三列底部状态栏、性能条、主题令牌、三种宽度降级。实测来自集成分支 `3cb39ca`（`cli/theme.py` 116 行、`cli/render.py` 新增约 1000 行、`cli/app.py` 接线），工作区 main 线尚未包含这些改动。

**关于测试名的说明**：本阶段**没有新增自动化用例**（全部 `tanghuo1/*` 分支的 `tests/` 里都没有引用 `render_footer_bar` / `render_title_row` / `cli/theme.py`）。下面每条给可直接复现的渲染命令与实测输出。建议补的用例见文末。

## 一、元素与实测输出

| 验收项 | 结果 | 实测证据 |
| --- | --- | --- |
| 标题行（7.2 顶部） | 通过 | `render_title_row("0.1.0", True, "确认", width=160)` → `私人助理 v0.1.0 ───────… ● online │ 确认`（左品牌、中分隔线、右在线状态 + 权限模式）；`width=60` 时只输出 `私人助理`。 |
| Hero 面板（7.4 / 7.7） | 通过 | `render_hero(model_line="⌁ maas/deepseek-v4.1-flash-1017", cwd=…, welcome_commands=…, session_line=…, width=100)` → 一个 Rich 边框盒：左侧方块 Logo、标语、模型行、目录行、会话状态；右侧 `Welcome` / `Ask 私人助理 anything …` / `Commands` 卡片。命令来自 `COMMAND_HELP`，与 `/help`、补全同源。 |
| 三种宽度降级（7.8） | 通过 | `>=100`（`WIDE_WIDTH`）双列 + 命令两列；`70–99`（`STACK_WIDTH`）上下堆叠 + 命令单列；`<70` 纯文本行序列（无边框）。实测 `width=160`/`100` 出双列盒，`width=60` 依次为 `私人助理` / 方块 Logo / 标语 / `⌁ 模型` / `目录` / `会话状态` / `Welcome` / `Ask …` / `Commands` / 命令列表。 |
| 分区（Skills / Prompts / Extensions） | 渲染层通过，数据源未接 | `render_sections([("Skills", ["example — 示例技能"]), ("Prompts", ["/writing — 改写"]), ("Extensions", ["（无）"])])` → 每区 `[Skills]` 黄色标签 + 灰色摘要行。真实 REPL 里 `_meta_sections()` 目前返回三个空列表，**整区隐藏**，所以截图看不到分区。 |
| 警告树 | 渲染层通过，数据源未接 | `render_warning_tree()` 消费 `{"name", "entries": [{"path", "selected", "note"}]}`；`_skill_warnings()` 目前返回空列表，整区隐藏（技能同名冲突只在 `/skills` 与日志里提示）。 |
| 三列底部状态栏（7.4） | 通过 | `render_footer_bar("m/x", cwd, 2, breadcrumb="私人助理", branch="main", state="待命", used_tokens=1186, limit_tokens=200000, input_tokens=900, output_tokens=286, cost_usd=0.0012, width=160)` → `🤖 私人助理  main  待办 2  待命  ≡ █░░░░░░░░░ 0.6% · 1.2k/200k   ⬆900  ⬇286  $0.001`，下一行 cwd，再下一行 `⌁ 模型`，最底环境行；左/中/右三列分别贴左、居中、贴右。 |
| 状态栏窄屏收缩 | 通过 | `width=60` → `🤖 私人助理  main  待办 2  待命  ≡ 1.2k/200k  ⬆900  ⬇286` + cwd 行：模型行与环境行隐藏，费用省略（宽度不足），进度块退化为 `已用/上限`。 |
| 性能条（7.3 #16） | 通过 | `render_perf_strip({"tps": 41.2, "ttft_ms": 823, "duration_s": 3.4, "input": 1186, "output": 268})` → `(↻ TPS 41.2 tok/s \| ⚡ TTFT 0.8s \| ✓ 3.4s \| ⬆ 1.2k \| ⬇ 268)`；字段缺失即省略，全空返回空串（整行不打印）。 |
| 主题令牌（7.5） | 通过 | `cli/theme.py` 定义 10 个令牌 `bg`/`surface`/`border`/`text`/`muted`/`accent`/`success`/`warning`/`error`/`link`（深色基准，如 `accent=#A78BFA`、`error=#E5646E`）；实测渲染输出里的 ANSI 是 24 位色 `\x1b[38;2;167;139;250m`（即 accent），渲染函数不再自带硬编码色值。 |
| `PERSONAL_AGENT_UI` | 通过 | `=rich` 在非 TTY 下也画边框/着色（用于截图与文本粘贴自检）；`=plain` 强制纯文本；未设置时按 `isatty()` 自动判断。 |
| `NO_COLOR` | 通过 | `NO_COLOR=1` 下标题行 + Hero 输出的 ESC 字符计数为 **0**，布局与字符内容不变。 |
| 非 TTY 降级 | 通过 | 管道运行 `main.py` 时自动走纯文本：`🤖 私人助理` / `目录` / `⌁ 模型` / `运行模式 交互 · 权限 确认 · 源码` 四行，无边框、无 ANSI。 |
| 对话区 | 通过 | 用户行靠右、助手回复独立成段、工具摘要一行（`✓ 工具 add_todo：todo_001 …`），回复下输出性能条。 |
| 一次性模式 | 通过 | 不打印标题行/Hero/状态栏，只输出回复与性能条（与 `personal-agent "…"` 的既有契约一致）。 |

## 二、第一批未做项

1. **边框输入框**：7.2 线框里的输入框（圆角边框 + 占位文案）未实现；当前用 prompt_toolkit 的 `prompt()` 直接读行，非 TTY 退回裸 `input()`（`PERSONAL_AGENT_INPUT=plain` 可强制）。
2. **Skills / Prompts / Extensions 分区接真实注册表**：`_meta_sections()` 仍是三个空列表；渲染层接口已就绪（`Section(summary, items)`），等接 `agent/skills.py` 的 `scan_skills()` / `scan_prompts()` 与 MCP 的 `get_mcp_status()`。
3. **警告树接真实冲突数据**：`_skill_warnings()` 返回空列表；同名技能的冲突目前只在 `/skills` 与 WARNING 日志里可见。
4. **成本与 TPS/TTFT 数据源**：性能条只收到 `duration_s`、`input`、`output`（`cli/app.py` 实测），因此真实运行只显示 `✓ 耗时`、`⬆ 输入`、`⬇ 输出`；`tps` / `ttft_ms` 需要 `agent/llm.py` 提供首 token 时间与解码速率，`cost_usd` 需要按网关价格换算，均未接线（footer 右侧费用同理，靠外部传入）。
5. **浅色/高对比主题**：`cli/theme.py` 目前只有 7.5 的深色基准一套令牌。

## 三、复现命令

```powershell
# 三种宽度 + 强制富文本（非 TTY 也能看线框）
$env:PERSONAL_AGENT_UI="rich"; $env:COLUMNS="160"
python -c "from pathlib import Path; from cli import render; print(render.render_title_row('0.1.0', True, '确认', width=160)); print(render.render_hero(model_line='⌁ m/x', cwd=Path('D:/p'), welcome_commands=[('help','帮助')], session_line='轮次 0', width=160))"

# 纯文本 + 无色（ESC 计数应为 0）
$env:NO_COLOR="1"; $env:PERSONAL_AGENT_UI="plain"
python -c "from cli import render; s=render.render_title_row('0.1.0', True, '确认', width=100); print(s.count(chr(27)))"

# 三列状态栏与性能条
python -c "from pathlib import Path; from cli import render; print(render.render_footer_bar('m/x', Path('D:/p'), 2, branch='main', state='待命', used_tokens=1186, limit_tokens=200000, input_tokens=900, output_tokens=286, cost_usd=0.0012, width=100)); print(render.render_perf_strip({'tps': 41.2, 'ttft_ms': 823, 'duration_s': 3.4, 'input': 1186, 'output': 268}))"
```

## 四、建议补的回归用例（未做）

1. `test_iv_ui.py`：三种宽度（160/100/60）下标题行、Hero、footer 的字符快照；`<70` 时模型行/环境行必须缺席。
2. 颜色与降级：`NO_COLOR=1` 与 `PERSONAL_AGENT_UI=plain` 下输出不含 ESC；`render_perf_strip({})` 返回空串。
3. 主题约束：断言 `cli/render.py` 内不出现 `\x1b[` 字面量与十六进制色值（强制走 `cli/theme.py`）。