# v4 阶段 IV-L1 验收说明（UI v3 行式渲染，初稿）

依据 `SPEC-UI-replica-v3.md` 第 15 节「L1 验收」清单（14 条），条款展开见该规格第 3–10 节；分层口径见第 1.2 节。第一批（标题行 + Hero + 三列状态栏 + 性能条骨架 + 主题令牌层）的实测记录见 [阶段 IV 验收](acceptance-phaseIV.md)，本文只覆盖 v3 L1。

文档状态：初稿（2026-12-01），L1 实现由并行分支提供，本文先固定验收清单口径与每条预期的证据位置；结果列当前全部是「待补（未实测）」，**不代表已通过**。实现合并后按真实渲染输出与本机回归结果回填，再据此判定每条通过与否。

结果列取值：`待补（未实测）` / `通过` / `部分` / `不通过`。凡标注「预期」的位置都是合入前约定，实际文件名与用例名以合并后的代码为准，回填时一并校正。

## 一、L1 验收清单

| # | 验收项（v3 第 15 节 L1） | v3 依据 | 预期证据位置（合入后按实际填写） | 结果 |
| --- | --- | --- | --- | --- |
| 1 | Header 总高 12 行；标题位为品牌名 + 版本号；列宽满足第 4.3 节算法 | 4.1–4.4、4.3 | 用例断言 `render_header()` 输出 12 行、第 1 行含 `<品牌名> v<版本号>`、`W=100 → inner 98 / left 68 / right 27`，并覆盖 `innerWidth <= 0`、`< 28+3+16`、左右列相等三条分支；宽屏截图 | 待补（未实测） |
| 2 | Logo 为 7 行、12 列、4 行图形，颜色只走 `accent` 令牌 | 4.6、第 3 节 | 用例断言点阵数组 7 行、每行显示宽 12、非空行是第 3–6 行；着色时该区域 ANSI 的 24 位色等于 `theme.hex_of("accent")`，`NO_COLOR=1` 时零 ANSI | 待补（未实测） |
| 3 | Welcome 卡片命令只显示名称；描述不出现在卡片列 | 4.5、4.4 | 用例断言右列命令行只含 `/命令名`，且不含 `COMMAND_HELP` 里的描述文本；反向断言 `/help` 与补全详情仍带描述 | 待补（未实测） |
| 4 | Skills / Prompts / Extensions 有真实数据时显示；空注册表才隐藏 | 5.1、5.2 | 用例 patch `scan_skills()` / `scan_prompts()` / `list_mcp_servers()` 返回非空，断言三个分区标签与条目出现（Prompts 映射为 `/<模板名>`）；再 patch 空列表，断言整区消失且无空标题占位行 | 待补（未实测） |
| 5 | Skill warnings 汇总行与明细行颜色、缩进符合第 5.3 节 | 5.3 | 用例构造同名冲突 warnings，断言汇总行形如 `⚠ N skill warning:` 且走 `warning` 令牌、明细行缩进 2 空格且 `×` 开头、路径与 `(skipped)` 走 `dim`；空 warnings 断言整区隐藏 | 待补（未实测） |
| 6 | 用户消息 `#213b49` 底色、padding、右下 `[Copy]` | 6.1、6.4、3.2 | 用例断言用户块每行以 24 位底色 `48;2;33;59;73` 起头、左右各 1 空格、最后一行下方 `[Copy]` 右对齐；`NO_COLOR=1` 时无底色但 `[Copy]` 仍在 | 待补（未实测） |
| 7 | 助手消息无标题头、常规字重；Markdown 颜色来自令牌 | 6.2、3.3 | 用例断言助手块不含「品牌 + 分支 + 待办」这类头部文本、正文行不含整段 bold 的 `\x1b[1m`；Markdown 标题 / 行内代码 / 代码块 / 列表符号 / 链接的色值逐一等于第 3.3 节令牌 | 待补（未实测） |
| 8 | 工具摘要为次要色单行，不插成对话气泡 | 6.3 | 用例断言工具调用与结果各为单行、颜色属于 `muted` / `dim` 或工具状态底色，且不含气泡边框字符；`PERSONAL_AGENT_DEBUG=1` 时才出现原始 JSON | 待补（未实测） |
| 9 | Editor 静态圆角边框、提示符、左缩进、placeholder；非 TTY 裸输入 | 8.1 | 用例断言 `render_editor()` 输出含 `╭ ╮ ╰ ╯`、`> ` 提示符、`EDITOR_FRAME_LEFT_INSET = 2`、空输入 placeholder；`_is_tty` 为假时返回空串并走 `input()` | 待补（未实测） |
| 10 | TTFT / TPS 有数据时显示；缺字段省略；上下文上限未知时不显示假百分比 | 9.1–9.3 | 用例三组输入：齐全（显示 TPS / TTFT）、缺 `ttft_ms` 或 `tps`（省略对应段）、上限未知（只显示已用 token，无 `%` 与 `/limit`）；另断言耗时 ≤ 0 与输出 token 缺失时省略 TPS | 待补（未实测） |
| 11 | Footer L1 不重复堆叠历史整块；字段使用本仓库真实数据 | 7.1、7.2 | 用例连续两轮渲染，断言环境行（运行模式 / 权限 / 源码）只在状态变化时再出现、cwd 与模型行同规则；字段来源 patch 到 `read_version()`、上下文进度、token、MCP 状态等真实函数 | 待补（未实测） |
| 12 | 不输出全屏背景填充；所有颜色来自主题令牌 | 3.4、3.1–3.3 | 用例扫描全部渲染输出：无背景色 `\x1b[48;`、无清屏 `\x1b[2J`；`cli/render.py` 无裸转义字面量（沿用第一批的 `_ANSI_RE` 单点规则），未知令牌 `KeyError` | 待补（未实测） |
| 13 | 宽屏双列、中屏堆叠、窄屏纯文本；`NO_COLOR` / 管道模式可读 | 10.2、10.3 | 用例 `width=100 / 85 / 60` 三档断言结构差异（双列 → 堆叠 → 纯文本无边框），加 `NO_COLOR=1` 与「管道跑 `main.py`」两组降级断言 | 待补（未实测） |
| 14 | 离线回归全绿：`compileall`、`unittest discover`、node 插件自检、dry-run、离线 E2E、故障注入、provider 自测、打包 dry-run | 第 15 节 L1、11 L1 | 见下节复现命令的逐条输出与计数：全部 0 失败、`node --test` 3 项 pass、各脚本打印成功标记；全量用例总数以合并后实际计数为准 | 待补（未实测） |

## 二、复现命令

```powershell
# 离线回归（8 项，与第 15 节 L1 最后一条一一对应）
python -m compileall -q agent tools cli scripts tests main.py
python -m unittest discover -s tests -v
node --test magpie-plugin/personal-agent.test.mjs
python scripts/dry_run.py
python scripts/e2e_offline.py
python scripts/fault_injection.py
python scripts/selfcheck_provider.py
python scripts/build_exe.py --dry-run

# 渲染快照（非 TTY 下用 PERSONAL_AGENT_UI + COLUMNS 模拟宽屏/窄屏；路径用仓库内相对路径）
$env:PERSONAL_AGENT_UI="rich"; $env:COLUMNS="120"
python -c "from cli import render; print(render.render_header(version='0.1.0', model_line='provider/model', cwd='.', width=120))"

# 无色核对（ESC 计数应为 0；背景色断言应无命中）
$env:NO_COLOR="1"; $env:PERSONAL_AGENT_UI="plain"
python -c "from cli import render; s=render.render_user_message('测试', width=80); print(s.count(chr(27)))"
```

> 函数名（`render_header` 等）是 v3 第 12 节映射表里的目标名，实际以合并后的 `cli/render.py` 为准；回填时同步修正本节命令。

## 三、本批明确不验收（不在 L1 范围）

以下内容不在 L1 清单内，本文件不为其出结论：

### L2 全屏 TUI（未做）

- Header 固定、对话区可滚动、Footer 固定 3 行、Editor 固定底部；
- 流式回复自动追加并滚到底、working spinner 随开始 / 结束更新；
- 性能字段进入 Footer 并删除独立性能条；
- 补全、历史记录、Ctrl+C / Ctrl+D 在全屏模式保留；
- 非 TTY / 一次性模式仍走纯文本降级；
- Windows 打包后尺寸、光标、颜色、滚动回归。

### L3 细节（未做）

- `[Copy]` 鼠标区域可点击或等效复制入口；
- 工具调用折叠卡片与预览面板；
- thinking 分级颜色按状态切换；
- 代码块标题栏内嵌 Copy、spinner / 滚动条 / 窄屏截断细节。

### L1 内尚未接线、需单独确认的项

1. 费用 `cost_usd`：需按网关返回费用换算，L1 只保留「有则显示、无则省略」的规则与字段位，数据源是否本批接通待确认。
2. 浅色 / 高对比主题：仍只有深色基准一套令牌包。
3. `↑ n more` / `↓ n more` 边框预留位：L1 只留位置，滚动内容属 L2。
4. Windows 老 conhost 的 truecolor 降色：需 Windows Terminal / ConPTY 真机回归，离线用例覆盖不到。

## 四、合并后回填清单

1. 第 1–14 条的结果列与实测证据（用例名 / 截图 / 命令输出摘要），逐条判定通过、部分或不通过。
2. 校正「预期证据位置」里的函数名与测试文件名，使其与合并后的 `cli/render.py`、`cli/theme.py`、`tests/` 一致；本文第二节命令同步更新。
3. 全量回归的实际计数（`unittest discover` 总数、`node --test` 项数）与日期、Python / Windows 版本。
4. 宽屏、中屏（70–99）、窄屏（<70）、`NO_COLOR` 四种状态下的首屏与一轮对话快照。
5. TTFT / TPS 的真实取值样例，以及上下文上限未知时的显示样例（不带假百分比）。
6. 未通过项与修复记录；若某项在合入版本里未做，改写为「未实现」并同步 README 的《界面布局（UI v3 L1）》落地状态表。
7. 确认全仓库（含本文、README、`docs/`）没有本机绝对路径与本机 Pi 安装目录（v3 第 1.3 节硬约束）。