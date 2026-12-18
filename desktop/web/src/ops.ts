// 运维面板 API：GET /api/tasks、GET /api/runs、/api/mcp、POST /api/mcp/reload、GET /api/logs。
// 全部带 X-PA-Token；失败只回中文说明（不抛），面板据此做非阻塞提示。
// 形状以 P3-3 契约为准（camelCase）；同时容忍 snake_case，便于旧 daemon 联调。
// 实现按职责拆到 opsShared / opsNormalize / opsFetch / opsPanels / opsActions，此处保留原公开导出。

export * from "./opsShared";
export * from "./opsNormalize";
export * from "./opsFetch";
export * from "./opsPanels";
export * from "./opsActions";
