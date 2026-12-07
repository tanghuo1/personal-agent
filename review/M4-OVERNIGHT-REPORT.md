# Personal Agent M4 过夜执行总报告

日期：2026-12-08
项目：`D:\私人agent`
基线：`origin/main 1aebd300`，起始 HEAD `ebacfd7d`
状态：**阶段 0 + B11 + B12 + B13 安全子集完成；B14/B15 未开始；未 push/tag/release/install。**

## 1. 完成范围

| 阶段 | 状态 | 内容 |
|---|---|---|
| 阶段 0 | 完成 | MCP `isError` / 普通 mutating `ok=false` 的整轮重试安全 |
| B11 | 完成（仅 local fixture） | 无头 Chrome CDP 浏览器工具、审批、注入边界、人工处理暂停 |
| B12 | 完成（合成仓库） | `propose_patch` / `apply_patch`、原子应用、审批、诊断→patch→复测 |
| B13 | 完成（安全子集） | CSV/TSV、简单文本 PDF、图片头元数据；无 OCR/视觉/云端/模型上传 |
| B14/B15 | 未开始 | 按 brief 明确暂停 |

## 2. 新增发现与修复

### 阶段 0：MCP / 普通失败封套

- `normalize_tool_result` 对 MCP `isError=true` 现在返回 `ok=false`、`error_code=mcp_error`、`side_effect_state=unknown`、`retryable=false`，保留 `content/structured`。
- `graph._execute_tool` 对 mutating handler 的普通 `{ok:false, data:{}}` 默认补 `side_effect_state=unknown`、`retryable=false`、`error_code=tool_error`；只有显式可信 `none`/`unknown` 被保留。
- 权限/schema/参数/未知工具发生在 handler 之前，仍为 `none`；只读失败仍允许重试。
- 回归红→绿：先写 MCP `isError` 与普通 mutating 失败测试并证明缺失字段；修复后 targeted 19 passed，受影响调用方 467 passed。

### B11：浏览器（严格 local fixture）

- 新 `cli/tools/browser_tool.py`：惰性启动本机 Chrome，临时 profile，CDP + `websockets`。
- 仅允许 `http://127.0.0.1[:port]`、`http://localhost[:port]`、`http://[::1][:port]`；拒绝外部域名/其它 IP/凭据/https/file。
- 每次请求经 CDP `Fetch` 复核；非回环请求、302/JS 重定向与外部 IP 字面量直接 `failRequest`；DNS 规则兜底。
- 页面内容 `untrusted_content=true`；注入文本不能改变权限、自我审批或读取工作区文件。
- `browser_click` / `browser_fill`：mutating + confirm_required；未审批 handler 不执行；allow-once 后不残留授权。
- CAPTCHA/登录/支付/密码框 → `needs_human`；不绕过、不自动重试。
- 点击已开始但后续检查失败 → `side_effect_state=unknown`、`retryable=false`。
- Chrome：`158.0.8127.108`。外部重定向目标服务器命中 **0**；allow-once 提交 **1** 次；临时 profile 无残留。

### B12：合成项目诊断/patch/复测

- 新 `cli/tools/patch_tool.py`：
  - `propose_patch` 只读：受限 unified diff、路径/链接/UTF-8/大小校验、前后 SHA-256、规范预览、`writes=0`。
  - `apply_patch`：mutating + confirm_required；全部 hunk 内存计算成功后写临时文件并原子替换；失败回滚。
- 限制：256 KiB patch、8 文件、32 hunk、单 hunk 400 行、单文件 1 MiB；只改工作区内已存在 UTF-8 文本文件。
- 合成仓库流程：初始 unittest 失败 → 读取诊断 → propose（哈希不变）→ 拒绝审批（handler 0 次、哈希不变）→ allow-once 应用 → 仅目标文件变化、外部 sentinel 不变 → 重测通过。
- 坏 patch/多文件失败原子回滚；补丁应用后测试仍失败则报告 `still_failing`，不声称修复。

### B13：附件安全子集

- 新 `cli/tools/attachment_tool.py`，只读、工作区内、最大 5 MiB、拒绝链接/穿越。
- CSV/TSV：stdlib `csv` strict，最多 1000 行；公式按字面量，不求值。
- PDF：只抽取未压缩或单 `/FlateDecode` 的简单 `Tj/TJ` 文本；加密、损坏、扫描件 → `pdf_text_unsupported`，不编造。
- 图片：PNG/JPEG/GIF/BMP/WebP 仅头信息宽高；`vision_supported=false`、`ocr=false`。
- **未支持**：真实视觉理解、扫描 PDF OCR、复杂 PDF、云端识别。没有安装 pypdf/Pillow 或其他包。

## 3. 本地 commits

| Commit | 内容 |
|---|---|
| `c5dd8a1` | 阶段 0：普通 mutating 失败默认 unknown |
| `ccf8ea2` | B11 浏览器 + B12 patch 工具与注册 |
| `d02bc32` | B13 安全附件读取 |
| `cdb73ed` | 候选版本 desktop 0.1.7 / CLI 0.1.4 |
| `a580d4` | 0.1.7 lockfile + 首次构建日志；**最终候选来源** |

- 候选来源 HEAD：`a580d4ad76ce46e5d3608cf9bb87f7e4f2ffe514`
- `origin/main`：`1aebd300589b70589b40f1373b85658592b2b374`；本地 ahead 20。
- 报告提交只增加 `review/` 文档/日志，不改变候选源码。
- 工作树在构建后仅有本报告与构建日志待提交。

## 4. 最终回归

| 检查 | 命令 / cwd | 结果 | 耗时 | 日志 |
|---|---|---|---|---|
| CLI 全量 | `.venv\Scripts\python.exe -m unittest discover -s tests -q`，`D:\私人agent\cli` | **1298 OK，skipped=1**，exit 0 | 172.687s | `review/b00/logs/b13-full-cli.log` |
| Web | `npm test`，`desktop/web` | **137 / 12 files passed**，exit 0 | 4.98s | `review/b00/logs/b13-full-web.log` |
| Electron | `npm test`，`desktop/app` | **38/38 passed**，exit 0 | 229.6ms | `review/b00/logs/b13-app.log` |
| Web build | `npm run build`，`desktop/web` | 成功，exit 0，JS 286.56 kB / gzip 93.19 kB | 463ms | `review/b00/logs/b13-web-build.log` |
| B00 红测 | 6 个遗留红测脚本 | 全部 exit 0 | — | `review/b00/logs/m4-*` |
| B00 retry | Vitest retry suite | **9 passed** | 2.40s | `review/b00/logs/m4-b00-retry.log` |

阶段中间回归：阶段 0 为 CLI 1240 / Web 136 / Electron 38；B11–B12 为 CLI 1278 / Web 137 / Electron 38。最终 1298 是加入 B11 新增 unknown 用例与 B13 后的数字，不混用旧数。

Windows symlink 创建权限不足，B13 显式 symlink 用例 skip=1；junction 拒绝路径已实测通过。

## 5. B11/B12/B13 fixture 与清理

- B11：本机 `ThreadingHTTPServer` HTTP fixture + 127.0.0.2 计数服务器；全部临时 Chrome profile 已删除，无 `b11-chrome-*` 残留。
- B12：`tempfile` 合成仓库（`calc.py` + failing unittest + sentinel）；临时目录由 tests 清理；未触达真实项目。
- B13：`tempfile` 小型 CSV/TSV、构造 PDF、图片头；全部测试后清理；未读取用户附件。
- 未连接真实站点、账号、MCP、搜索、模型；未安装/签名/发布候选。

## 6. 候选 provenance

- 版本：desktop **0.1.7**，daemon/CLI **0.1.4**
- 构建来源 HEAD：`a580d4ad76ce46e5d3608cf9bb87f7e4f2ffe514`
- 构建时间：2026-12-07T16:56:12Z → 16:57:18Z
- 命令：`.venv\Scripts\python.exe scripts/build_desktop.py`
- 产物：`dist/installer/PersonalAgent-Setup-0.1.7.exe`
- 大小：**112,920,863 bytes**
- SHA-256：`863a15d5ea05760ed24ea06912ef24fdf77f795b8954e14cd88c9aa2539c30c3`
- Authenticode：**NotSigned**
- 构建日志：`review/b00/logs/m4-candidate-build-final.log`
- **未安装、未 push、未 tag、未 release。**

## 7. 风险与下一阶段

- B11 仅 local fixture，不支持真实公网站点/登录态；真实浏览需 M5 新 review。
- B11 依赖本机 Chrome；缺失时返回精确错误，不自动下载。
- B13 PDF 仅简单文本流；扫描件/复杂 PDF/视觉理解未支持。图片只读头信息。
- B12 多文件回滚基于进程内补偿，不是崩溃/断电原子事务；TOCTOU 窗口仍在。
- 真实模型、真实搜索、真实 MCP、候选安装包桌面 E2E 未执行。
- 候选未签名，安装会遇到 SmartScreen。
- 企业代理环境未实测；联网工具仍为 direct-only + 诊断提示。

**建议：** 暂停在 B14 之前，交 M5 review。下一步只在用户明确同意后，用隔离 Windows 测试 profile、空工作区、mock 服务安装未签名 0.1.7 候选，验证桌面壳与 daemon/Web 版本匹配、审批卡、重连、产物卡和退出；不连真实 MCP/模型/站点。
