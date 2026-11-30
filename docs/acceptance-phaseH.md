# CLI v3 阶段 H 验收说明（Windows exe 打包，实际结果）

依据 `SPEC-CLI-v3.md` 第 6.1–6.4 节核对 PyInstaller 打包产物，按 6.3 的六条回归清单逐条实测。打包脚本 `scripts/build_exe.py` 与主仓合并提交 `f51f543` 一起进入 main。

产物**不提交**：`build/`、`dist/` 已写在 `.gitignore` 里，需要时按下面命令重现。

```powershell
python scripts/build_exe.py                # onedir 构建，读取 pyproject.toml 的版本与依赖
python scripts/build_exe.py --dry-run      # 只打印 PyInstaller 参数，不构建
.\dist\personal-agent\personal-agent.exe --version
```

## 产物与首启（实测，Windows，2026-11-30）

| 项目 | 实测值 |
| --- | --- |
| exe | `dist\personal-agent\personal-agent.exe` = **13.4 MB**（14,091,969 字节） |
| 分发目录 | `dist\personal-agent\` = **41.1 MB**（43,089,237 字节，116 个文件，含 `_internal\`） |
| 构建耗时 | 约 **2.5 分钟** |
| 构建产物入库 | 否（`build/`、`dist/` 在 `.gitignore` 中） |
| 首启数据目录 | `%APPDATA%\personal-agent\` 生成 `.env`（466 字节）、`agent.log`、`history.json`；用过工具后追加 `todos.json`、`preferences.json` |

## 6.3 回归清单

| # | 验收项 | 结果 | 证据（2026-11-30 实测） |
| --- | --- | --- | --- |
| 1 | `--help` / `--version` | 通过 | `personal-agent.exe --version` → `personal-agent 0.1.0`；`--help` → 用法块（交互/一次性/`/help`/退出方式），退出码 0。 |
| 2 | 一次性模式完成请求并退出 | 通过 | `personal-agent.exe "用一句话说明你能做什么"` → 网关真实回复“助理：帮你干活、记事、收尾：…”，退出码 0；不打印启动页与状态栏。 |
| 3 | `/models` 与 `/model` | 通过 | `/models` → `可用模型（430 个）`；`/model` → `当前模型：group/never-stuck（来源：默认配置）`；`/model dsh/deepseek-v4.1-flash` → `已切换当前会话模型为：dsh/deepseek-v4.1-flash`，状态栏模型随即变化，`/model` 改显示“来源：会话切换”。 |
| 4 | `/usage` 可用、网关离线可读 | 通过 | 在线：`/usage` 输出「用量汇总（period=30d · agent=personal-agent）」含请求次数、输入/输出/缓存 token、费用、统计起点；`/usage requests 2` 输出两行记录（时间 / 模型 / 状态 / 输入输出 / 耗时）。离线（`MAGPIE_BASE_URL=http://127.0.0.1:3426/v1`）：`/usage 失败：用量网关暂不可用，无法连接 …：由于目标计算机积极拒绝，无法连接。` —— 单行提示、REPL 继续、无堆栈。 |
| 5 | 记忆读写与待办增删 | 通过 | `personal-agent.exe "帮我加一条待办：买牛奶"` → `✓ 工具 add_todo：todo_001 买牛奶 pending`，`/todos` 显示 `todo_001  [pending]  买牛奶`，状态栏 `待办: 1`；`/memory` 显示偏好 6 项与记忆条目计数；数据目录内生成 `todos.json`、`history.json`、`agent.log`。 |
| 6 | 颜色关闭、日志只落文件、错误可读 | 通过 | `NO_COLOR=1` 下所有输出无 ANSI 转义（ESC 字符计数 0）；INFO 只写 `agent.log`（一次回归会话累计 82 行 INFO），控制台只有启动页/面板/状态栏/工具摘要/回复；网关不可达时控制台 1 行 WARNING + 回复“模型网关暂不可用，请确认 Magpie 网关已启动并检查 MAGPIE_BASE_URL。”，一次性模式退出码 1，无堆栈。 |

## 备注

- 第 3–6 项在产物上回归时把 `DATA_DIR` 指向临时目录做隔离，因此不会写入 `%APPDATA%`；上面的首启行为（生成 `.env`/`agent.log`/`history.json`）是在默认数据目录下观测到的真实结果。
- 配置读取顺序在打包态不变：`.env` 取自 `%APPDATA%\personal-agent\.env`（开发态才是仓库根目录），可用同名环境变量覆盖，便于回归时把网关指到 3426 制造故障。
- 体积与耗时来自单次本机构建，换 Python 小版本或依赖版本会有浮动；换机器复现请以 `scripts/build_exe.py` 为准，不要手工改 `pyproject.toml` 之外的版本号。
- 杀软误报与跨平台限制见 README「Windows exe 打包」一节。