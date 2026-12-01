# v4 阶段 IV 验收说明（UI 第一批，实际结果）

> UI v3 的 L1 行式渲染验收另见 [阶段 IV-L1 验收](acceptance-phaseIV-L1.md)（已回填，14 条通过）；L2 全屏 TUI 见 [阶段 IV-L2 验收](acceptance-phaseIV-L2.md)；本文只记第一批的实测。

依据 `MASTER-PLAN-2026-12-01.md` 第 7 节（7.2 目标线框、7.3 元素对照、7.4 布局规则、7.5 配色令牌、7.8 降级规则、7.9 验收清单）。仓库没有 `SPEC-CLI-v4.md`，本阶段规格以该计划为准。

本文只覆盖**第一批**：标题行、Hero、分区、三列底部状态栏、性能条、主题令牌、三种宽度降级。实测来自集成分支 `3cb39ca`（`cli/theme.py` 116 行、`cli/render.py` 新增约 1000 行、`cli/app.py` 接线）；这些改动现已随主线 `main` 合入，下列内容是当时的实测记录。

**自动化覆盖**：本阶段的回归用例已经补齐——`tests/test_ui_v4.py`（22 项）覆盖 120/90/60 三档下标题行、Hero、三列状态栏的字段与顺序、窄屏裁字段（仅留品牌 / 纯文本 / 去掉进度块与费用）、`NO_COLOR=1` 零 ANSI（并有「开启颜色后确实有 ANSI」的反向断言）、非 TTY 不画边框、`Style` 全部经 `cli.theme` 令牌（每方法一个令牌映射）、`cli/render.py` 只有 `_ANSI_RE` 一处转义字面量、主题令牌表完整性。全量 `python -m unittest discover -s tests` 为 **338 项通过、0 失败 0 跳过**；下列实测表作为用例之外的渲染快照证据保留。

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

1. **边框输入框**：7.2 线框里的输入框（圆角边框 + 占位文案）未实现；当前用 prompt_toolkit 的 `prompt()` 直接读行，非 TTY 退回裸 `input()`（`PERSONAL_AGENT_INPUT=plain` 可强制）。（**已在 UI v3 L1 补齐**：TTY 下改为 prompt_toolkit 真实控件，圆角框里就是输入缓冲，补全菜单浮层贴在框下；本文保留第一批时的原始记录，逐条结果见 [阶段 IV-L1 验收](acceptance-phaseIV-L1.md) 第 9 条。）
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

## 四、回归用例与未覆盖项

`tests/test_ui_v4.py`（22 项，随主线合入）分成四组：

1. `TitleRowTests`：120/90 列字段顺序（品牌 → 版本 → `● online` → 模式）、60 列只留品牌、离线/未知状态、非 TTY 无线框。
2. `HeroTests`：`>=100` 双列（Logo 行与右侧卡片拐角同现）、`70–99` 上下堆叠与命令单行、`<70` 纯文本无线框、非 TTY 无线框、提示行可读。
3. `FooterBarTests`：120 列三列顺序与四行结构、90 列保留进度块、`<70` 退化（无进度块/百分比、砍费用、隐藏模型行与环境行）、无用量不显示 token 列、待办为 0 不显示。
4. `NoColorAndThemeTests`：`NO_COLOR=1` 三处渲染均无 ANSI（反向着色断言）、`Style` 每个语义方法映射到 `cli.theme` 对应令牌、`cli/render.py` 仅 `_ANSI_RE` 一处转义字面量、令牌表完整（未知令牌 `KeyError`、`token_table()` 覆盖全部令牌）。

仍留手工验证（用例不覆盖）：字符级整行快照与真实截图、真 TTY 下的交互行为（用例只 patch `_is_tty`）、`render_perf_strip` 的字段省略规则（只在 REPL 手工核对）、以及 `_meta_sections()` / `_skill_warnings()` 接真实技能/MCP 数据后的分区与警告树展示（数据源未接，属下一批）。
