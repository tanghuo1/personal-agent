// 事件归并状态机：把服务端帧折叠成会话视图。
// 去重键：(sessionId, seq)；重连时带 lastSeq 只补缺失事件。

import type {
  ApprovalPayload,
  EventMessage,
  ReceiptMessage,
  SessionInfo,
  SnapshotMessage,
  WelcomeMessage,
} from "./protocol";

// ---------------------------------------------------------------------------
// 类型
// ---------------------------------------------------------------------------

export type ConnState = "connecting" | "open" | "reconnecting" | "closed" | "error";

export type ToolStatus = "pending" | "running" | "success" | "error";

export interface ToolCard {
  /** 事件 seq 或工具 callId，作为稳定 key。 */
  key: string;
  /** 模型返回的 tool_call id；同名多调用时用它关联 start/end。 */
  callId?: string;
  name: string;
  status: ToolStatus;
  params: Record<string, unknown>;
  result?: string;
  error?: string;
}

export interface UsageInfo {
  inputTokens?: number;
  outputTokens?: number;
  totalTokens?: number;
  cost?: number;
  [key: string]: unknown;
}

export type Block =
  | { kind: "user"; text: string; turnId?: string }
  | {
      kind: "assistant";
      text: string;
      reasoning: string;
      streaming: boolean;
      tools: ToolCard[];
      usage?: UsageInfo;
      turnError?: string;
    };

export interface ApprovalItem extends ApprovalPayload {
  status: "pending" | "resolving" | "resolved";
  decision?: string;
}

export interface SessionState {
  info: SessionInfo;
  blocks: Block[];
  /** 已见最大 seq（用于重连续传）。 */
  lastSeq: number;
  isStreaming: boolean;
  pendingApprovals: ApprovalItem[];
  turnError?: string;
}

export interface AppState {
  conn: ConnState;
  connDetail?: string;
  runtimeId?: string;
  sessions: SessionState[];
  activeId: string | null;
  /** requestId → 是否已受理；用于回执展示与乐观更新。 */
  receipts: Record<string, "accepted" | "rejected">;
  /** 最近一条服务端 error（composer 上方短暂提示）。 */
  lastError?: string;
}

export function initialState(): AppState {
  return { conn: "connecting", sessions: [], activeId: null, receipts: {} };
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

export type Action =
  | { type: "conn"; state: ConnState; detail?: string }
  | { type: "welcome"; msg: WelcomeMessage }
  | { type: "snapshot"; msg: SnapshotMessage }
  | { type: "receipt"; msg: ReceiptMessage }
  | { type: "event"; sessionId: string; msg: EventMessage }
  | { type: "approval"; sessionId: string; payload: ApprovalPayload }
  | { type: "approval-decided"; sessionId: string; id: string; decision: string }
  | { type: "local-user"; sessionId: string; text: string }
  | { type: "new-session"; sessionId: string }
  | { type: "switch"; sessionId: string }
  | { type: "error"; message: string; code?: string };

// ---------------------------------------------------------------------------
// 工具函数（纯函数，便于测试）
// ---------------------------------------------------------------------------

const TOOL_NAME: Record<string, string> = {
  run_shell: "执行命令",
  web_search: "联网搜索",
  read_file: "读取文件",
  write_file: "写入文件",
};

export function toolLabel(name: string): string {
  return TOOL_NAME[name] ?? name;
}

function emptyAssistant(): Extract<Block, { kind: "assistant" }> {
  return { kind: "assistant", text: "", reasoning: "", streaming: true, tools: [] };
}

function cloneSession(s: SessionState): SessionState {
  return {
    ...s,
    info: { ...s.info },
    blocks: s.blocks.map((b) =>
      b.kind === "assistant" ? { ...b, tools: b.tools.map((t) => ({ ...t })) } : { ...b },
    ),
    pendingApprovals: s.pendingApprovals.map((a) => ({ ...a })),
  };
}

function findSession(state: AppState, id: string): SessionState | undefined {
  return state.sessions.find((s) => s.info.id === id);
}

function upsertSession(state: AppState, id: string): SessionState {
  const existing = findSession(state, id);
  if (existing) return existing;
  const fresh: SessionState = {
    info: { id },
    blocks: [],
    lastSeq: 0,
    isStreaming: false,
    pendingApprovals: [],
  };
  state.sessions.push(fresh);
  return fresh;
}

function currentAssistant(s: SessionState): Extract<Block, { kind: "assistant" }> {
  const last = s.blocks[s.blocks.length - 1];
  if (last && last.kind === "assistant") return last;
  const fresh = emptyAssistant();
  s.blocks.push(fresh);
  return fresh;
}

function lastTool(s: SessionState): ToolCard | undefined {
  const a = currentAssistant(s);
  return a.tools[a.tools.length - 1];
}

function resultToString(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

// ---------------------------------------------------------------------------
// Reducer
// ---------------------------------------------------------------------------

export function reducer(state: AppState, action: Action): AppState {
  switch (action.type) {
    case "conn":
      return { ...state, conn: action.state, connDetail: action.detail };

    case "welcome":
      return { ...state, runtimeId: action.msg.runtimeId };

    case "receipt": {
      const receipts = { ...state.receipts, [action.msg.requestId]: action.msg.status };
      if (action.msg.status === "rejected") {
        const next = {
          ...state,
          sessions: state.sessions.map(cloneSession),
          receipts,
          lastError: action.msg.message ?? state.lastError,
        };
        const s = next.sessions.find((x) => x.info.id === next.activeId);
        if (s) {
          s.isStreaming = false;
          const last = s.blocks[s.blocks.length - 1];
          if (last?.kind === "assistant") last.streaming = false;
        }
        return next;
      }
      return { ...state, receipts };
    }

    case "local-user": {
      const next = { ...state };
      const s = upsertSession(next, action.sessionId);
      s.blocks.push({ kind: "user", text: action.text });
      s.isStreaming = true;
      next.activeId = s.info.id;
      return next;
    }

    case "switch": {
      if (!findSession(state, action.sessionId)) return state;
      return { ...state, activeId: action.sessionId, lastError: undefined };
    }

    case "error":
      return { ...state, lastError: action.message, conn: state.conn === "error" ? "error" : state.conn };

    case "approval":
      return applyApproval(state, action.sessionId, action.payload);

    case "approval-decided": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const target = s.pendingApprovals.find((p) => p.id === action.id);
      if (!target) return state;
      target.status = "resolving";
      target.decision = action.decision;
      return next;
    }

    case "new-session": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      upsertSession(next, action.sessionId);
      next.activeId = action.sessionId;
      return next;
    }

    case "snapshot":
      return applySnapshot(state, action.msg);

    case "event":
      return applyEvent(state, action.sessionId, action.msg);
  }
}

function applySnapshot(state: AppState, msg: SnapshotMessage): AppState {
  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, msg.sessionId);
  // lastSeq 是“已应用事件”的水位，不是服务器最新 seq；快照不能推进它，
  // 否则随后补发的 backlog（seq ≤ snapshot.lastSeq）会被全部去重丢弃。
  s.isStreaming = msg.isStreaming;
  s.pendingApprovals = msg.pendingApprovals.map((a) => ({ ...a, status: "pending" as const }));
  if (!next.activeId) next.activeId = s.info.id;
  return next;
}

function applyApproval(state: AppState, sessionId: string, payload: ApprovalPayload): AppState {
  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, sessionId);
  if (s.pendingApprovals.some((a) => a.id === payload.id)) return state; // 幂等。
  s.pendingApprovals.push({ ...payload, status: "pending" });
  s.isStreaming = true;
  if (!next.activeId) next.activeId = s.info.id;
  return next;
}

function applyEvent(state: AppState, sessionId: string, msg: EventMessage): AppState {
  const existing = findSession(state, sessionId);
  if (existing && msg.seq <= existing.lastSeq) {
    return state; // (sessionId, seq) 去重：重放事件直接丢弃。
  }

  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, sessionId);
  s.lastSeq = Math.max(s.lastSeq, msg.seq);
  const data = msg.data;

  switch (msg.name) {
    case "turn.start": {
      s.isStreaming = true;
      s.turnError = undefined;
      const text = typeof data.text === "string" ? data.text : "";
      const turnId = msg.turnId;
      const lastUser = [...s.blocks].reverse().find((b) => b.kind === "user");
      if (lastUser && lastUser.kind === "user") {
        if (lastUser.turnId === turnId) break; // 重放去重。
        if (lastUser.text === text && !lastUser.turnId) {
          lastUser.turnId = turnId; // 认领乐观插入的用户消息。
          break;
        }
      }
      if (text) s.blocks.push({ kind: "user", text, turnId });
      break;
    }

    case "assistant.delta":
      currentAssistant(s).text += typeof data.text === "string" ? data.text : "";
      break;

    case "assistant.done": {
      const a = currentAssistant(s);
      const finalText = typeof data.text === "string" ? data.text : "";
      if (!a.text.trim() && finalText) a.text = finalText;
      a.streaming = false;
      break;
    }

    case "reasoning.delta":
      currentAssistant(s).reasoning += typeof data.text === "string" ? data.text : "";
      break;

    case "tool.requested":
    case "tool.start": {
      const a = currentAssistant(s);
      const name = String(data.name ?? "工具");
      const callId = typeof data.callId === "string" ? data.callId : undefined;
      let card = callId ? a.tools.find((t) => t.callId === callId) : undefined;
      if (!card) {
        const last = lastTool(s);
        if (last && last.status === "pending" && last.name === name) card = last;
      }
      if (card) {
        card.status = msg.name === "tool.start" ? "running" : card.status;
        if (callId) card.callId = callId;
        card.params = (data.params as Record<string, unknown>) ?? card.params;
      } else {
        a.tools.push({
          key: callId ?? `${msg.turnId}:${msg.seq}`,
          callId,
          name,
          status: msg.name === "tool.start" ? "running" : "pending",
          params: (data.params as Record<string, unknown>) ?? {},
        });
      }
      break;
    }

    case "tool.end": {
      const a = currentAssistant(s);
      const name = String(data.name ?? "工具");
      const callId = typeof data.callId === "string" ? data.callId : undefined;
      const ok = data.error == null && data.ok !== false;
      let target = callId ? a.tools.find((t) => t.callId === callId) : undefined;
      if (!target) target = lastTool(s);
      if (target) {
        target.status = ok ? "success" : "error";
        if (callId) target.callId = callId;
        if (!ok) target.error = resultToString(data.error ?? data.result);
        else target.result = resultToString(data.result);
      } else {
        a.tools.push({
          key: callId ?? `${msg.turnId}:${msg.seq}`,
          callId,
          name,
          status: ok ? "success" : "error",
          params: {},
          result: ok ? resultToString(data.result) : undefined,
          error: ok ? undefined : resultToString(data.error ?? data.result),
        });
      }
      break;
    }

    case "approval.request":
      if (
        typeof data.id === "string" &&
        !s.pendingApprovals.some((p) => p.id === data.id)
      ) {
        s.pendingApprovals.push({
          id: data.id,
          tool: String(data.tool ?? ""),
          params: (data.params as Record<string, unknown>) ?? {},
          risk: typeof data.risk === "string" ? data.risk : undefined,
          status: "pending",
        });
      }
      s.isStreaming = true;
      break;

    case "approval.resolved": {
      const id = String(data.id ?? "");
      s.pendingApprovals = s.pendingApprovals.filter((p) => p.id !== id);
      break;
    }

    case "usage": {
      const a = currentAssistant(s);
      a.usage = {
        inputTokens: typeof data.inputTokens === "number" ? data.inputTokens : undefined,
        outputTokens: typeof data.outputTokens === "number" ? data.outputTokens : undefined,
        totalTokens: typeof data.totalTokens === "number" ? data.totalTokens : undefined,
        cost: typeof data.cost === "number" ? data.cost : undefined,
      };
      break;
    }

    case "error": {
      const a = currentAssistant(s);
      const message = typeof data.message === "string" ? data.message : "出现未知错误";
      a.turnError = message;
      a.streaming = false;
      s.isStreaming = false;
      next.lastError = message;
      break;
    }

    case "turn.end": {
      const a = currentAssistant(s);
      s.isStreaming = false;
      a.streaming = false;
      break;
    }

    case "session.updated": {
      // data 形状宽松：尽量吸收 id/title/model/updatedAt。
      const info = s.info;
      if (typeof data.title === "string") info.title = data.title;
      if (typeof data.model === "string") info.model = data.model;
      if (typeof data.updatedAt === "number") info.updatedAt = data.updatedAt;
      if (typeof data.id === "string" && data.id !== info.id) {
        // 会话改名：迁移 activeId。
        info.id = data.id;
        if (next.activeId === sessionId) next.activeId = data.id;
      }
      break;
    }
  }

  if (!next.activeId) next.activeId = s.info.id;
  return next;
}
