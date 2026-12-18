// 事件归并状态机：类型定义与初始状态（从 state.ts 拆出）。

import type {
  ApprovalPayload,
  EventMessage,
  PermissionMode,
  ReceiptMessage,
  SessionInfo,
  SessionMode,
  SessionSummary,
  SnapshotMessage,
  TaintSource,
  WelcomeMessage,
} from "./protocol";

export type ConnState = "connecting" | "open" | "reconnecting" | "closed" | "error" | "unconfigured";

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
  /** 工具失败时的结构化证据（exit_code / timed_out / error_code / retryable / cwd 等）。 */
  errorData?: Record<string, unknown>;
}

export interface UsageInfo {
  inputTokens?: number;
  outputTokens?: number;
  totalTokens?: number;
  cost?: number;
  /** 模型请求次数；daemon 未下发时保持 undefined。 */
  requests?: number;
  /** 命中缓存的输入 token（兼容 cache_read / cacheRead）。 */
  cacheRead?: number;
  /** 写入缓存的 token（兼容 cache_write / cacheWrite）。 */
  cacheWrite?: number;
  /** 本轮错误计数；缺失表示没有该字段。 */
  errors?: number;
  [key: string]: unknown;
}

export type Block =
  | {
      kind: "user";
      text: string;
      turnId?: string;
      /** 本地乐观消息对应的 requestId；daemon 拒绝后用于精确标记。 */
      requestId?: string;
      /** 已被服务端拒绝，模型从未看到这条消息。 */
      rejected?: boolean;
      /** 发送这一条时的设置；重试失败轮时尽量沿用，缺省用当前控件。 */
      mode?: SessionMode;
      permission?: PermissionMode | null;
      model?: string;
    }
  | {
      kind: "assistant";
      text: string;
      reasoning: string;
      streaming: boolean;
      tools: ToolCard[];
      usage?: UsageInfo;
      turnError?: string;
    }
  | {
      kind: "command";
      id: string;
      /** 原始斜杠命令文本，例如 ``/briefing``。 */
      command: string;
      /** 命令输出；执行中为空串。 */
      text: string;
      pending: boolean;
      /** 命令执行失败（网络/鉴权/后端错误）。 */
      error?: boolean;
    };

/** 最近一次失败的回合；用于把「重试」精确绑定到这一轮。 */
export interface FailedTurn {
  /** daemon 的回合 id（event.turnId），也是找到原始用户块的键。 */
  turnId: string;
  /** 该轮原始用户输入（重试时原样重发）。 */
  text: string;
  /** turn.end 的 error_code；旧 daemon 没有时用 turn_error。 */
  code: string;
  /** 可读失败原因。 */
  message: string;
  /** 该轮原始 requestId（可能缺失）。 */
  requestId?: string;
  /** 该轮发送时的设置；缺失时重试沿用当前控件。 */
  mode?: SessionMode;
  permission?: PermissionMode | null;
  model?: string;
}

export interface ApprovalItem extends ApprovalPayload {
  status: "pending" | "resolving" | "resolved";
  decision?: string;
}

/** 已解决的审批（从 approval.resolved 事件重建，用于审批历史）。 */
export interface ApprovalHistoryItem {
  id: string;
  tool: string;
  params: Record<string, unknown>;
  risk?: string;
  /** 可复核工具的规范化预览；缺失时回退到 params。 */
  preview?: ApprovalPayload["preview"];
  capabilities?: string[];
  taintSources?: TaintSource[];
  reason?: string;
  decision: string;
  at?: number;
}

export interface SessionState {
  info: SessionInfo;
  blocks: Block[];
  /** 已见最大 seq（用于重连续传）。 */
  lastSeq: number;
  isStreaming: boolean;
  /** 当前回合的 requestId（来自 turn.start），停止按钮据此发 abort。 */
  activeRequestId?: string;
  /** 已发出 abort 的 requestId；与 activeRequestId 区分「正在停止」和「无回合」。 */
  abortSentFor?: string;
  pendingApprovals: ApprovalItem[];
  /** 已解决的审批；随事件重放重建，按 id 去重。 */
  approvalHistory: ApprovalHistoryItem[];
  turnError?: string;
  /** 最近一次失败的回合；只保留最新一次，切换会话时随会话状态走。 */
  failedTurn?: FailedTurn;
  /**
   * 补发窗口被截断：seq 小于此值的旧事件本次没有下发（服务端仍保留）。
   * UI 只据此提示「历史有缺口」；不参与去重/续传。
   */
  historyTruncatedBefore?: number;
  /** 本地新建、daemon 尚未落库（首次 prompt 或快照之后清除）。 */
  local?: boolean;
  /** 本地草稿上的标题，等会话落库后再 PATCH 持久化。 */
  pendingTitle?: string;
  /** C2：会话当前是否读过外部内容（session.tainted 事件）。 */
  tainted?: boolean;
  /** C2：外部内容来源列表（只含工具名与来源标识，不含原文）。 */
  taintSources?: TaintSource[];
}

/** 是否有可停止的活跃回合：streaming 且已绑定 requestId 且未 abort。 */
export function hasLiveTurn(
  session: Pick<SessionState, "isStreaming" | "activeRequestId" | "abortSentFor"> | null | undefined,
): boolean {
  return Boolean(
    session?.isStreaming &&
      session.activeRequestId &&
      session.abortSentFor !== session.activeRequestId,
  );
}

export interface ContextSnapshot {
  estimated: boolean;
  totalEstimated: number;
  contextWindow: number | null;
  categories: {
    system: number;
    messages: number;
    tools: number;
    skills: number;
    free: number | null;
  };
  messageCount: number;
  toolCount: number;
}

export interface AppState {
  conn: ConnState;
  connDetail?: string;
  runtimeId?: string;
  sessions: SessionState[];
  activeId: string | null;
  /** requestId → 是否已受理；用于回执展示与乐观更新。 */
  receipts: Record<string, "accepted" | "rejected">;
  /** 最近一次上下文分类估算（daemon context 事件）。 */
  context?: ContextSnapshot;
  /** 最近一条服务端 error（composer 上方短暂提示）。 */
  lastError?: string;
  /** GET /api/sessions 失败时的降级提示（侧栏底部小字）。 */
  sessionsError?: string;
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
  | { type: "local-user"; sessionId: string; text: string; requestId?: string; mode?: SessionMode; permission?: PermissionMode | null; model?: string }
  | { type: "local-command"; sessionId: string; id: string; command: string }
  | { type: "command-result"; sessionId: string; id: string; text: string; error?: boolean }
  | { type: "abort-intent"; sessionId: string }
  | { type: "new-session"; sessionId: string }
  | { type: "open-session"; sessionId: string }
  | { type: "switch"; sessionId: string }
  | { type: "reset-cursor"; sessionId: string }
  | {
      type: "prepend-events";
      sessionId: string;
      events: EventMessage[];
      /** 载入后新的缺口起点；undefined 表示历史已完整。 */
      nextTruncatedBefore: number | undefined;
    }
  | { type: "dismiss-error" }
  | { type: "sessions"; sessions: SessionSummary[]; error?: string }
  | { type: "session-summary"; sessionId: string; summary: SessionSummary }
  | { type: "delete-session"; sessionId: string }
  | { type: "title-local"; sessionId: string; title: string }
  | { type: "title-sync-start"; sessionId: string }
  | { type: "error"; message: string; code?: string };
