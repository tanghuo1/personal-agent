# M4 Review 修复报告

日期：2026-12-08
基线：`origin/main 1aebd300`，修复起点 `4011bf0`
状态：**6 项 Important 已修复；候选 0.1.8 已重建；未安装、未 push、未 tag、未 release。**

## 修复项

| Review 项 | 修复 | 回归 |
|---|---|---|
| 1. 补丁回滚失败仍称无副作用 | 补偿回滚失败时返回 `side_effect_state=unknown`、`retryable=false`、`partial_changes=true`、`rolled_back=false`、非零 `writes`、`residual_paths` 与逐条 `rollback_errors`；graph 保留 unknown，App 重试阻止 | `test_patch_tool` 20；B12 graph 用例；B00 App retry 10 |
| 2. PDF FlateDecode 无界解压 | 单流 2 MiB、总展开 8 MiB、最多 64 流、提取字符 20k；`decompressobj` 有界流式，超限 `pdf_too_large`，不再先解压全部 | 16 MiB bomb 测试峰值 <8 MiB；多流聚合与流数上限 |
| 3. 浏览器任意 loopback 端口 | 移除通配；必须由用户设置 `PERSONAL_AGENT_BROWSER_ORIGINS` 精确 `http://loopback:port`；初始 URL、每个 Fetch 请求、重定向、子资源和最终 URL 都校验精确 origin | 双端口测试：未授权端口命中 0；未配置明确失败 |
| 4. CDP 调试端点无认证 | 删除 `DevToolsActivePort`/HTTP/WebSocket 路径；Chrome 仅用 `--remote-debugging-pipe`，经 `cdp_pipe_proxy.mjs` 私有 fd3/fd4 管道；Node/helper 缺失返回 `browser_transport_unavailable`，无 TCP 回退；helper PID/ACL 校验 | 无 DevTools 端口文件；伪造端口不访问；27 B11 tests |
| 5. 附件检查/读取 TOCTOU | 只打开一次句柄；`lstat` + `O_NOFOLLOW` + `fstat` 身份/重解析/大小复核 + Windows `GetFinalPathNameByHandleW`/`/proc` 路径校验；64 KiB 分块、最多 `MAX_FILE_BYTES+1` | 替换路径/硬链接故障注入；增长文件读取总量精确 `MAX+1` |
| 6. apply_patch 审批不可审查 | 新增只读 `approval_preview`：文件路径、增删行、前后 SHA-256、8000 字符 bounded diff；CLI 终端显示；daemon approval event/request/snapshot 携带；desktop 渲染规范化审批卡，缺失才回退 raw params | CLI/daemon/App 预览测试；一次性审批语义不变 |

## 最终回归

| 检查 | 结果 | 日志 |
|---|---|---|
| CLI 全量 | **1322 OK，skipped=1**，173.530s | `review/b00/logs/m4-review-full-cli.log` |
| Web | **142 passed**，3.68s | `review/b00/logs/m4-review-full-web.log` |
| Electron | **38/38 passed** | `review/b00/logs/m4-review-app.log` |
| Web build | 成功 | `review/b00/logs/m4-review-web-build.log` |
| B00 retry | **10 passed** | `review/b00/logs/m4-review-fixes-b00.log` |
| 定向修复 | 84 OK，skipped=1 | `review/b00/logs/m4-review-fixes-targeted.log` |
| Structure | 2 OK | 最终复跑 |

PDF bomb red-check：关闭上限时同一 15KB 输入展开 16MB、峰值 47.8MB；有界实现峰值 4.51MB。TOCTOU red-check：关闭身份/最终路径检查会泄漏 `TOPSECRET`，修复后拒绝。

> **证据更正（2026-12-08，0.1.8 fresh review 后）：** 上表 `m4-review-fixes-targeted.log` 是修复前 stale run（90 tests、1 个 `websockets` 依赖失败），不再作为通过证据；当前有效定向日志为 `0.1.8-review-fixes-targeted-current.log`（80 OK，skipped=1）。旧 Electron 日志标题为 0.1.7；当前有效日志为 `0.1.9-app-current.log`（package 0.1.9，38/38）。CLI 当前复跑为 1339 tests OK（日志 `0.1.8-review-full-cli-current.log`）；fresh reviewer 观察到的 1297 executed 与 unittest 报告数并存，不混用旧 1322。Web 当前为 13 files / 142 tests。0.1.8 候选已被 0.1.9 修复候选取代，详见 `review/M4-0.1.8-REVIEW-FIXES.md`。

## 候选 provenance

- 源码提交：`04a19ed5edef401dccd74da4a432eecfb9c0f395`
- 版本：desktop **0.1.8** / CLI **0.1.5**
- 构建：`.venv\Scripts\python.exe scripts/build_desktop.py`
- 时间：2026-12-08T02:51Z → 02:54Z
- 产物：`dist/installer/PersonalAgent-Setup-0.1.8.exe`
- 大小：**112,940,741 bytes**
- SHA-256：`06ad3f487da536607648f45a5f8c2c1c77ec717896b59e690efd4a66b7dbb931`
- Authenticode：**NotSigned**
- CDP helper 已打包：`dist/personal-agent/_internal/tools/cdp_pipe_proxy.mjs`
- 日志：`review/b00/logs/m4-review-candidate-build.log`
- **未安装、未 push、未 tag、未 release。**

## 已知边界

- B11 需要本机 Chrome + Node；只支持显式授权的本地 fixture origin，不支持真实站点。
- CDP 管道已消除未认证 TCP/WebSocket；profile ACL/进程身份属于同用户威胁模型下的纵深防御，不是跨账户隔离。
- PDF 仅简单文本流；复杂/扫描 PDF 未支持；图片仍只读头信息。
- 附件最终路径检查在平台 API 不可用时回退到设备/文件索引 + fstat，仍为尽力而为。
- B12 回滚失败现已如实标 unknown，但多文件回滚仍非断电原子事务；审批预览只覆盖 `apply_patch`。
- 真实模型/搜索/MCP/安装包桌面 E2E 未执行。
- 候选未签名，SmartScreen 会提示。

## 结论

M4 review 的 6 项 Important 均有代码与失败回归覆盖；候选 0.1.8 来源、hash、签名与 helper 打包已记录。建议 fresh whole-branch review 后再讨论隔离安装；当前 **NO-GO 安装/发布**，等待用户明确授权。
