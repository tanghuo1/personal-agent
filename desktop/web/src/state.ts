// 事件归并状态机：把服务端帧折叠成会话视图。
// 去重键：(sessionId, seq)；重连时带 lastSeq 只补缺失事件。
// 实现按职责拆到 stateTypes / stateHelpers / stateReducer，此处保留原公开导出。

export * from "./stateTypes";
export * from "./stateHelpers";
export { reducer } from "./stateReducer";
