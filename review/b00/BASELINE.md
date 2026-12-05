# B00 基线报告

日期：2026-12-05
状态：**B00 完成，等待 review；未修改产品行为、未提交、未推送、未发布 tag。**

## 1. 仓库与安装版

| 项 | 值 |
|---|---|
| 工作目录 | `D:/私人agent` |
| HEAD | `1aebd300589b70589b40f1373b85658592b2b374` |
| origin/main | `1aebd300589b70589b40f1373b85658592b2b374` |
| 工作区 | 仅 `review/` 未跟踪；无产品文件改动 |
| 安装版 | desktop `0.1.5`（`%LOCALAPPDATA%\\Programs\\PersonalAgent`） |
| 安装日志 | `%APPDATA%\\personal-agent\\shell.log`：`自动更新已启用：version=0.1.5` |
| CLI 版本 | `cli/pyproject.toml` `0.1.2` |

## 2. 工具版本

| 工具 | 版本 / 路径 |
|---|---|
| Python | `3.12.10`，`D:/私人agent/.venv/Scripts/python.exe` |
| Node | `v26.13.0`（本机；CI 为 Node 22，需注意差异） |
| npm | `11.20.0` |
| Git | `2.54.0.windows.1` |
| OS | Windows 10.0.22631 x64 |

## 3. 专用测试 profile

- 临时数据目录：`%TEMP%\pa-b00\python-data`
- 临时工作区：`%TEMP%\pa-b00\workspace`
- 日志目录：`review/b00/logs/`
- 环境变量：
  - `MAGPIE_BASE_URL=http://127.0.0.1:1/v1`（隔离、不可达）
  - `MAGPIE_API_KEY` / `OPENAI_API_KEY` 为测试占位符
  - `SEARCH_API_KEY` / `TAVILY_API_KEY` / `BRAVE_API_KEY` 为空
  - 未使用真实 MCP、真实搜索 Key、真实用户会话
- 说明：隔离网关不可达会让部分测试产生重试/告警，导致 Python 全量测试从常规约 150s 拉长到约 362s；测试仍全绿，属于环境隔离成本，不是产品失败。

## 4. 测试与构建结果

| 检查 | cwd | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|---|
| Python 全量 | `D:/私人agent/cli` | `.venv/Scripts/python.exe -m unittest discover -s tests -q` | 0 | **1122 tests OK**，362.5s | `review/b00/logs/python-tests.log` |
| Web 测试 | `D:/私人agent/desktop/web` | `npm test` | 0 | **113 tests / 12 files passed** | `review/b00/logs/web-tests.log` |
| Web 构建 | `D:/私人agent/desktop/web` | `npm run build`（tsc + vite） | 0 | 构建成功 | `review/b00/logs/web-build.log` |
| Electron app 测试 | `D:/私人agent/desktop/app` | `npm test` | 0 | **28 tests passed** | `review/b00/logs/electron-tests.log` |
| Electron 语法 | `D:/私人agent` | `node --check desktop/app/main.mjs` | 0 | 通过 | `review/b00/logs/electron-syntax.log` |
| 桌面构建 | `D:/私人agent` | `.venv/Scripts/python.exe scripts/build_desktop.py` | 0 | `dist/installer/PersonalAgent-Setup-0.1.5.exe` 产出 | `review/b00/logs/desktop-build.log` |

注：构建只生成产物，未上传、未替换安装版、未发布 tag。

## 5. 环境阻塞 / 未覆盖

1. **没有真实模型/真实网关验收。** B00 用 mock/隔离 URL 跑单元测试；未做真实任务的成功率统计。
2. **没有真实搜索 Key。** 诊断已验证当前搜索为 `warn: 未配置搜索 API Key`；真实搜索成功/失败分类未验收。
3. **没有真实 MCP。** 所有 MCP 风险均为 mock/静态复现，未连接业务系统或真实账号。
4. **没有真实桌面 UI E2E。** 未通过候选安装包执行发 prompt、审批、文件卡、重启恢复的交互验收；本机只确认安装版版本。
5. **Node 版本差异。** 本机 Node 26，CI Node 22；Web 测试与构建在本机通过，仍需 CI/Node 22 结果作为独立证据。
6. **Python 测试网络告警。** 隔离网关不可达导致 provider 元数据拉取告警及长耗时；不是产品行为缺陷。

## 6. 红测运行记录

所有红测位于 `review/b00/`，**不属于产品默认测试套件**，只用于 B00 复现；运行后均为退出码 1（预期失败）。

| 红测 | 命令 | 结果 |
|---|---|---|
| MCP 权限 | `.venv/Scripts/python.exe review/b00/test_mcp_permission_red.py` | `Ran 3 tests, failures=2` |
| CLI 确认来源 | `.venv/Scripts/python.exe review/b00/test_cli_confirm_red.py` | `Ran 2 tests, failures=2` |
| shell 超时 | `.venv/Scripts/python.exe review/b00/test_shell_timeout_red.py` | `Ran 2 tests, failures=1` |
| 检查点/消息一致性 | `.venv/Scripts/python.exe review/b00/test_recovery_consistency_red.py` | `Ran 2 tests, failures=1` |
| 重启额度 | `node --test review/b00/test_restart_budget_red.mjs` | 24 次重启全部允许（期望 ≤3），exit 1 |
| 整轮重试副作用 | `desktop/web/node_modules/.bin/vitest run --config review/b00/vitest.b00.config.ts` | 1 failed / 1 passed，exit 1 |

详细证据与根因见 `review/b00/DEFECTS.md`。

## 7. 结论

- B00 基线可复跑；现有产品测试全绿，构建成功。
- 发现 6 个可稳定复现的优先缺陷，另有 3 个静态风险/能力缺口。
- 本轮没有修改产品行为、没有读取或提交真实密钥、没有使用真实 MCP/用户数据、没有发布 tag。
- 等待 review 后再进入 B01。
