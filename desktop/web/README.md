# 桌面端（Vite + React + TS）

三栏桌面 UI：会话侧栏 / 转录区 / 编辑器。纯 CSS，色值取自 `../cli/cli/theme.py` 的 v3 令牌。

## 安装与命令

```bash
cd desktop/web
npm install
npm run dev     # 开发服务器 http://localhost:5173（默认连 mock：ws://127.0.0.1:8765/ws）
npm run mock    # 本地 mock：同一端口提供 WS /ws 与 HTTP /api/sessions
npm run build   # tsc --noEmit + vite build（产物在 desktop/web/dist，daemon 会自动挂载）
npm run preview # 预览 dist（生产产物不读 localStorage，需注入 window.__PA_CONNECTION__）
npm test        # vitest：markdown 净化、事件归并、模型目录回退、会话设置、连接解析与未配置态
```

先 `npm run mock`，再开一个终端 `npm run dev`；在页面里发一条消息即可看到流式文本、
工具卡片与审批条（点「允许一次」后回合收尾，审批历史保留在转录下方的折叠区）。
mock 同时提供 `GET /api/models`、`GET /api/sessions?includeArchived=1`、
`PATCH /api/sessions/{id}`（模型/权限/计划模式/标题/归档）与 `DELETE /api/sessions/{id}`
（有回合在跑时返回 409）；改设置会立即落库并广播 `session.updated`。

侧栏支持搜索、按更新时间倒序、内联重命名、归档/取消归档、二次确认删除；
归档会话默认隐藏，点「显示归档」后以 `includeArchived=1` 重新拉取。

环境变量（可选）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `MOCK_PORT` | `8765` | mock 监听端口 |
| `MOCK_TOKEN` | `dev-token` | mock 的鉴权令牌 |
| `VITE_WS_URL` | `ws://127.0.0.1:8765/ws` | 前端连接的 WS 地址；HTTP 源由它推导（同端口 `/api/sessions`） |
| `VITE_PA_TOKEN` | `dev-token` | 前端随 hello 与 `X-PA-Token` 发送的令牌 |

## 令牌与端口如何注入

优先级（`src/protocol.ts:resolveConnection`）：

1. `window.__PA_CONNECTION__ = {port, token}` — 页面级 shell 注入；
2. `window.personalAgent.getConnection()` — Electron preload（`../app/preload.cjs`）；
3. `VITE_WS_URL` + `VITE_PA_TOKEN` — 开发，`vite.config.ts` 已默认指向 mock；
4. `localStorage` 的 `pa_conn` — **仅开发构建**（`import.meta.env.DEV`），
   或页面显式设置 `window.__PA_ALLOW_STORAGE__ = true` 时；
5. 都没有 → `configured: false`：显示「未配置连接」面板，不建连、不重连，也不猜 8765 端口。

daemon 绑定随机端口后把真实值写进 `<data_dir>\daemon\port` / `token`，壳读到后注入，
因此线上路径永远是第 1/2 条，前端从不自己猜端口。

生产构建（`import.meta.env.PROD`）里 `import.meta.env.DEV` 被静态替换为 `false`，
`localStorage("pa_conn")` 分支会被摇掉，令牌只来自壳注入或 preload。打包后的 E2E
可在页面脚本执行前注入 `window.__PA_CONNECTION__`，无需改构建产物。

## 协议

- 首帧 `{"type":"hello","protocol":1,"token":…,"client":"web"}`；已知活动会话时
  额外带 `sessionId` + `lastSeq` 续传，本地草稿（未发过消息）不带。
- 只接纳自己请求过的会话帧：未带 `sessionId` 时 daemon 默认订阅的 `"default"`
  快照不会变成活动会话。订阅每会话最多一帧（`subscribedRef` 去重）。
- `turn.end` / `session.updated` 后 400ms 防抖刷新 `/api/sessions`，侧栏据此更新
  `updatedAt` 与排序。快照里 `lastSeq` 回退时清空该会话转录并按新游标重建。
- `{"type":"subscribe","sessionId":…,"lastSeq":…}` → 服务端先回 `snapshot`，再补发 `seq > lastSeq` 的 `event`。
- `GET /api/sessions`（头 `X-PA-Token`）→ `{sessions:[{id,title,archived,model,permissionMode,mode,stateVersion,createdAt,updatedAt}]}`。
  归档会话默认隐藏，`?includeArchived=1` 才返回。
- `GET /api/models`（头 `X-PA-Token`）→ `{models:[{id,displayName,contextWindow,maxOutputTokens,reasoning,toolCall}],source}`。
  失败（401/502/网络错误）时下拉回退到内置列表并显示小字警告；未连接或加载中时下拉禁用；
  welcome/重连后自动刷新，也可点下拉旁的 `↻` 手动刷新。
- `PATCH /api/sessions/{id}`（头 `X-PA-Token`，体 `{model?,permissionMode?,mode?,title?,archived?}`）→
  `{session: summary}`。`title` ≤80 字符，`archived` 为布尔；改动仍广播 `session.updated`。
  切换已落库会话时，模型/权限/计划模式控件用摘要初始化；
  改动即时 PATCH。本地新建草稿在首次 prompt 落库前跳过 PATCH。
- `DELETE /api/sessions/{id}`（头 `X-PA-Token`）→ `{deleted: id}`；未知会话 404，
  有活跃回合 409；删除会连带清掉该会话的回合、事件、审批与历史文件。
- 事件按 `(sessionId, seq)` 去重；重连后用 hello 的 `sessionId`+`lastSeq` 续传，
  其余会话在列表刷新后逐个补订阅。
- 已解决的审批从 `approval.request` + `approval.resolved` 事件重建为审批历史
  （转录下方的折叠区）；未解决项仍显示为可操作的审批条，水位倒退时历史随转录清空重建。
- 工具事件按 `data.callId` 关联 start/end；同名多次调用会生成多张卡片，状态互不串台。
- 模型/工具输出经 `marked` → DOMPurify（`src/markdown.ts`）净化后才进入
  `dangerouslySetInnerHTML`；daemon 令牌会被替换为 `***`。

## 运维面板

顶栏「运维」打开右侧抽屉，关闭即卸载并停止轮询：

- **任务**：`GET /api/tasks`（头 `X-PA-Token`）→ `{tasks:[{id,command,status,startedAt,endedAt,durationS,exitCode,error,output}],active}`；
  页签打开时每 2 秒轮询，展示命令、状态、耗时、退出码、错误与输出尾部。
- **MCP**：`GET /api/mcp` → `{enabled,servers:[{name,status,error,tools,prompts,promptCount}],toolCount,promptCount,errors}`；
  「重新加载」调用 `POST /api/mcp/reload` 并刷新同一份状态。
- **日志**：`GET /api/logs?name=agent|shell&lines=200` → `{name,path,lines}`；等宽字体展示，
  可切换类型并手动刷新；404（文件不存在）与 400（类型非法）以非阻塞横幅提示。

`npm run mock` 是唯一的前端联调后端，形状与 `daemon/protocol.py` 及
`tests/fixtures/desktop/*.json` 一致；它保留会话内存状态以支持 `/api/sessions`
（含 `includeArchived`）、`/api/models`、`PATCH`/`DELETE /api/sessions/{id}`、
`/api/tasks`、`/api/mcp`、`POST /api/mcp/reload`、`/api/logs` 与事件重放
（启动时预置一条已解决审批和一条归档会话）。