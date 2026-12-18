// 事件归并状态机：把服务端帧折叠成会话视图。
// 去重键：(sessionId, seq)；重连时带 lastSeq 只补缺失事件。

import {
  parseApprovalPreview,
  type ApprovalPayload,
  type EventMessage,
  type PermissionMode,
  type ReceiptMessage,
  type SessionInfo,
  type SessionMode,
  type SessionSummary,
  type SnapshotMessage,
  type WelcomeMessage,
} from "./protocol";

// ---------------------------------------------------------------------------
// 类型
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// 工具函数（纯函数，便于测试）
// ---------------------------------------------------------------------------

const TOOL_NAME: Record<string, string> = {
  run_shell: "执行命令",
  web_search: "联网搜索",
  read_file: "读取文件",
  write_file: "写入文件",
  write_office_document: "生成文档",
  download_url: "下载文件",
};

export function toolLabel(name: string): string {
  return TOOL_NAME[name] ?? name;
}

/** 会改变系统状态的工具：重试前必须确认它们没有执行过，或结果可判定。 */
const SIDE_EFFECT_TOOL_NAMES: Record<string, true> = {
  run_shell: true,
  write_file: true,
  edit_file: true,
  run_in_background: true,
  download_url: true,
  add_todo: true,
  complete_todo: true,
  browser_open: true,
  browser_click: true,
  browser_fill: true,
  apply_patch: true,
  write_office_document: true,
};

/** MCP 工具名统一带 ``mcp__`` 前缀；它们可能写外部系统，按副作用处理。 */
export function isSideEffectingTool(name: string): boolean {
  return SIDE_EFFECT_TOOL_NAMES[name] === true || name.startsWith("mcp__");
}

/** 重试时副作用的风险等级：已成功会重复执行，未知（超时/中断）可能已执行。 */
export type SideEffectRisk = "success" | "unknown";

/** 单张工具卡片的副作用风险；只读工具或明确无副作用时返回 undefined。 */
export function sideEffectRisk(tool: ToolCard): SideEffectRisk | undefined {
  if (!isSideEffectingTool(tool.name)) return undefined;
  if (tool.status === "success") return "success";
  return tool.errorData?.side_effect_state === "unknown" ? "unknown" : undefined;
}

/** 该助手块里最高的副作用风险；没有副作用调用或结果明确时为 undefined。 */
export function retrySideEffectRisk(block: Block): SideEffectRisk | undefined {
  if (block.kind !== "assistant") return undefined;
  let unknown = false;
  for (const tool of block.tools) {
    const risk = sideEffectRisk(tool);
    if (risk === "success") return "success";
    if (risk === "unknown") unknown = true;
  }
  return unknown ? "unknown" : undefined;
}

/** 该助手块里是否有已成功或结果未知的副作用调用（重试会重放/无法判定）。 */
export function hasSuccessfulSideEffect(block: Block): boolean {
  return retrySideEffectRisk(block) !== undefined;
}

/** 侧栏标题：daemon/本地标题 → 首条用户消息摘要 → 会话 id。 */
export function sessionTitle(session: SessionState): string {
  if (session.info.title && session.info.title.trim()) return session.info.title.trim();
  const firstUser = session.blocks.find((b) => b.kind === "user" && b.text.trim().length > 0);
  if (firstUser && firstUser.kind === "user") {
    const text = firstUser.text.replace(/\s+/g, " ").trim();
    return text.length > 24 ? `${text.slice(0, 24)}…` : text;
  }
  return `会话 ${session.info.id.length > 10 ? session.info.id.slice(0, 8) : session.info.id}`;
}

/** archived 在 SQLite 里是 INTEGER，在线协议里可能是 bool / 0 / 1。 */
export function isArchived(session: SessionState): boolean {
  const value = session.info.archived;
  return value === true || value === 1;
}

function emptyAssistant(): Extract<Block, { kind: "assistant" }> {
  return { kind: "assistant", text: "", reasoning: "", streaming: true, tools: [] };
}

function clonePreview(preview?: ApprovalPayload["preview"]): ApprovalPayload["preview"] | undefined {
  if (!preview) return undefined;
  return { ...preview, files: preview.files.map((file) => ({ ...file })) };
}

const MAX_RECEIPTS = 100;

/** 回执只用于确认当前/最近请求；保留最近 N 条，避免长会话无限增长。 */
function trimReceipts(
  receipts: Record<string, "accepted" | "rejected">,
): Record<string, "accepted" | "rejected"> {
  const keys = Object.keys(receipts);
  if (keys.length <= MAX_RECEIPTS) return receipts;
  const kept: Record<string, "accepted" | "rejected"> = {};
  for (const key of keys.slice(-MAX_RECEIPTS)) kept[key] = receipts[key];
  return kept;
}

function cloneSession(s: SessionState): SessionState {
  return {
    ...s,
    info: { ...s.info },
    blocks: s.blocks.map((b) =>
      b.kind === "assistant" ? { ...b, tools: b.tools.map((t) => ({ ...t })) } : { ...b },
    ),
    pendingApprovals: s.pendingApprovals.map((a) => ({ ...a, preview: clonePreview(a.preview) })),
    approvalHistory: s.approvalHistory.map((a) => ({
      ...a,
      params: { ...a.params },
      preview: clonePreview(a.preview),
    })),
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
    approvalHistory: [],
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

/** 失败轮对应的用户块：优先按 turnId 精确匹配，旧数据退到最后一条非空用户消息。 */
function turnUserBlock(s: SessionState, turnId: string): Extract<Block, { kind: "user" }> | undefined {
  const users: Extract<Block, { kind: "user" }>[] = [];
  for (const block of s.blocks) {
    if (block.kind === "user" && block.text.trim().length > 0) users.push(block);
  }
  return [...users].reverse().find((block) => block.turnId === turnId) ?? users[users.length - 1];
}

function resultToString(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 从工具失败信封（{ok:false,data,message}）里取出结构化证据。 */
function structuredErrorData(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  const data = record.data;
  if (data && typeof data === "object" && !Array.isArray(data)) {
    const entries = Object.entries(data as Record<string, unknown>);
    if (entries.length > 0) return data as Record<string, unknown>;
  }
  // 兼容直接带证据字段的失败对象（没有外层 data 信封）。
  const evidenceKeys = [
    "exit_code",
    "timed_out",
    "error_code",
    "retryable",
    "cwd",
    "side_effect_state",
  ];
  if (evidenceKeys.some((key) => record[key] !== undefined)) return record;
  return undefined;
}

/** 失败原因优先用可读 message，避免把整个信封当字符串塞进错误卡片。 */
function errorMessage(value: unknown): string {
  if (typeof value === "string") return value;
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const message = (value as Record<string, unknown>).message;
    if (typeof message === "string" && message) return message;
  }
  return resultToString(value);
}

/** usage 字段兼容 camelCase / snake_case；只接受有限数字，其余留 undefined。 */
function usageNumber(data: Record<string, unknown>, ...keys: string[]): number | undefined {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === "number" && Number.isFinite(value)) return value;
  }
  return undefined;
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
      const receipts = trimReceipts({
        ...state.receipts,
        [action.msg.requestId]: action.msg.status,
      });
      if (action.msg.status === "rejected") {
        const next = {
          ...state,
          sessions: state.sessions.map(cloneSession),
          receipts,
          lastError: action.msg.message ?? state.lastError,
        };
        // 回执只作用于它所属的会话；旧 daemon 没有 sessionId 时回退 activeId。
        const targetId = action.msg.sessionId ?? next.activeId;
        const s = targetId ? next.sessions.find((x) => x.info.id === targetId) : undefined;
        if (s) {
          // 精确标记尚未被 turn.start 认领的乐观消息；abort 回执不会误标
          // 已经真正开始的 R1（它的 user block 已有 turnId）。
          for (let index = s.blocks.length - 1; index >= 0; index -= 1) {
            const block = s.blocks[index];
            if (
              block.kind === "user" &&
              block.requestId === action.msg.requestId &&
              !block.turnId
            ) {
              block.rejected = true;
              break;
            }
          }
          // 从未开始：有对应乐观消息、没有 activeRequestId、也没有 abort 记录。
          // 已 abort：activeRequestId 保留且 abortSentFor 记录在案，不能当成无主。
          const neverStarted = Boolean(
            s.blocks.some(
              (block) =>
                block.kind === "user" &&
                block.requestId === action.msg.requestId &&
                !block.turnId,
            ) && !s.activeRequestId && !s.abortSentFor,
          );
          const matchesLiveTurn =
            s.activeRequestId === action.msg.requestId &&
            s.abortSentFor !== action.msg.requestId;
          if (neverStarted || matchesLiveTurn) {
            s.isStreaming = false;
            s.activeRequestId = undefined;
            s.abortSentFor = undefined;
            const last = s.blocks[s.blocks.length - 1];
            if (last?.kind === "assistant") last.streaming = false;
          }
        }
        return next;
      }
      return { ...state, receipts };
    }

    case "local-user": {
      // 必须克隆：StrictMode 会双调用 reducer，就地 push 会重复插入。
      const next = { ...state, sessions: state.sessions.map(cloneSession), lastError: undefined };
      const s = upsertSession(next, action.sessionId);
      s.blocks.push({
        kind: "user",
        text: action.text,
        requestId: action.requestId,
        rejected: false,
        mode: action.mode,
        permission: action.permission,
        model: action.model,
      });
      s.isStreaming = true;
      // 用户主动发了新消息：旧的失败轮不再可重试，横幅随之消失。
      s.failedTurn = undefined;
      s.info.updatedAt = Date.now() / 1000;
      next.activeId = s.info.id;
      return next;
    }

    case "local-command": {
      const next = { ...state, sessions: state.sessions.map(cloneSession), lastError: undefined };
      const s = upsertSession(next, action.sessionId);
      s.blocks.push({
        kind: "command",
        id: action.id,
        command: action.command,
        text: "",
        pending: true,
      });
      s.failedTurn = undefined;
      next.activeId = s.info.id;
      return next;
    }

    case "command-result": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      const block = s?.blocks.find(
        (b) => b.kind === "command" && b.id === action.id,
      );
      if (block && block.kind === "command") {
        block.text = action.text;
        block.pending = false;
        block.error = action.error;
      }
      return next;
    }

    case "abort-intent": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s || !s.activeRequestId) return state;
      // 保留 activeRequestId：回合仍在跑，只是已请求取消。abortSentFor
      // 让停止按钮去重，也让后续 Busy rejected 能识别「已 abort」状态。
      s.abortSentFor = s.activeRequestId;
      return next;
    }

    case "switch": {
      if (!findSession(state, action.sessionId)) return state;
      return { ...state, activeId: action.sessionId, lastError: undefined };
    }

    case "reset-cursor": {
      // 服务端事件日志回退（恢复检查点/数据回滚）：本地转录与游标都不可信，
      // 清零后由 ws 侧重新 subscribe(0) 的 backlog 从头重建。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.lastSeq = 0;
      s.blocks = [];
      s.turnError = undefined;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      s.pendingApprovals = [];
      s.approvalHistory = [];
      s.historyTruncatedBefore = undefined;
      s.failedTurn = undefined;
      return next;
    }

    case "prepend-events": {
      // F8：滚动到顶懒加载的更早事件。只重建更早的块并前置，不推进
      // lastSeq（当前窗口水位）也不影响实时事件去重。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const cutoff = s.historyTruncatedBefore;
      const incoming = action.events
        .filter(
          (ev) =>
            Number.isFinite(ev.seq) &&
            ev.seq > 0 &&
            (cutoff === undefined || ev.seq < cutoff),
        )
        .sort((a, b) => a.seq - b.seq);
      if (incoming.length > 0) {
        // 在老事件流上重放 reducer，得到与前缀一致的用户/助手/工具块。
        let temp: AppState = {
          conn: state.conn,
          sessions: [],
          activeId: null,
          receipts: {},
        };
        for (const ev of incoming) temp = applyEvent(temp, action.sessionId, ev);
        const older = temp.sessions.find((x) => x.info.id === action.sessionId);
        if (older) {
          if (older.blocks.length > 0) s.blocks = [...older.blocks, ...s.blocks];
          const known = new Set(s.approvalHistory.map((a) => a.id));
          const extra = older.approvalHistory.filter((a) => !known.has(a.id));
          if (extra.length > 0) {
            s.approvalHistory = [...extra, ...s.approvalHistory];
          }
        }
      }
      s.historyTruncatedBefore = action.nextTruncatedBefore;
      return next;
    }

    case "dismiss-error":
      return { ...state, lastError: undefined };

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
      const fresh = upsertSession(next, action.sessionId);
      fresh.local = true;
      fresh.info.updatedAt = Date.now() / 1000;
      next.activeId = action.sessionId;
      return next;
    }

    case "sessions": {
      // 只合并元数据，不覆盖已有的转录/游标/流式状态。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      next.sessionsError = action.error;
      const byId = new Map(next.sessions.map((s) => [s.info.id, s]));
      const ordered: SessionState[] = [];
      for (const summary of action.sessions) {
        const existing = byId.get(summary.id);
        if (existing) {
          existing.info = { ...existing.info, ...summary };
          // 本地草稿标题还没 PATCH 成功：列表刷新暂时保留它。
          if (existing.pendingTitle) existing.info.title = existing.pendingTitle;
          existing.local = false;
          byId.delete(summary.id);
          ordered.push(existing);
        } else {
          ordered.push({
            info: { ...summary },
            blocks: [],
            lastSeq: 0,
            isStreaming: false,
            pendingApprovals: [],
            approvalHistory: [],
          });
        }
      }
      // daemon 已删除/未返回的本地会话（新建尚未发消息）保留在末尾。
      for (const leftover of byId.values()) ordered.push(leftover);
      next.sessions = ordered;
      if (!next.activeId && ordered.length > 0) next.activeId = ordered[0].info.id;
      return next;
    }

    case "session-summary": {
      // PATCH /api/sessions/{id} 的响应：只更新元数据，不动转录。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.info = { ...s.info, ...action.summary };
      s.local = false;
      s.pendingTitle = undefined;
      return next;
    }

    case "delete-session": {
      const index = state.sessions.findIndex((s) => s.info.id === action.sessionId);
      if (index < 0) return state;
      const sessions = state.sessions.filter((s) => s.info.id !== action.sessionId);
      let activeId = state.activeId;
      if (activeId === action.sessionId) {
        // 与 daemon 列表顺序一致：优先下一条，删的是末尾则回到上一条。
        activeId = sessions[Math.min(index, sessions.length - 1)]?.info.id ?? null;
      }
      return { ...state, sessions, activeId };
    }

    case "title-local": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const title = action.title.trim();
      s.info.title = title || null;
      if (s.local) s.pendingTitle = title || undefined;
      return next;
    }

    case "title-sync-start": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.pendingTitle = undefined;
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
  // 但服务端水位倒退说明事件被重置/丢失：回退游标并清空转录，让 backlog 重建。
  if (msg.lastSeq < s.lastSeq) {
    s.lastSeq = msg.lastSeq;
    s.blocks = [];
    s.turnError = undefined;
    // 服务端事件重置是回合级终止：activeRequestId 与 abortSentFor 必须成对清。
    s.activeRequestId = undefined;
    s.abortSentFor = undefined;
    // 服务端事件被重置：审批也从头重建（快照只带 pending，历史来自重放）。
    s.pendingApprovals = [];
    s.approvalHistory = [];
    s.historyTruncatedBefore = undefined;
    s.failedTurn = undefined;
  }
  const truncated = msg.truncatedBeforeSeq;
  if (
    typeof truncated === "number" &&
    Number.isInteger(truncated) &&
    truncated > s.lastSeq + 1
  ) {
    // 有事件落在 (lastSeq, truncatedBeforeSeq) 之间没有补发：记下缺口。
    // 保留更早的那个缺口（多次截断时用户最先缺的是最小下界）。
    s.historyTruncatedBefore =
      s.historyTruncatedBefore === undefined
        ? truncated
        : Math.min(s.historyTruncatedBefore, truncated);
  }
  if (msg.isStreaming) {
    s.isStreaming = true;
  } else if (s.activeRequestId || s.abortSentFor) {
    // 已认领/已 abort 的回合：空闲快照是终止证据，成对清 requestId/abort。
    s.isStreaming = false;
    s.activeRequestId = undefined;
    s.abortSentFor = undefined;
  } else {
    // 从未开始的乐观回合（有 requestId、未认领）不被空闲快照打断；
    // 等 turn.start 到达再收口。没有乐观块时才接受 idle=false。
    const hasOptimistic = s.blocks.some(
      (block) =>
        block.kind === "user" &&
        Boolean(block.requestId) &&
        !block.turnId &&
        !block.rejected,
    );
    s.isStreaming = hasOptimistic;
  }
  // 按 id 合并：本地已发出/已解决的审批不能被快照重置回 pending。
  const local = new Map(s.pendingApprovals.map((a) => [a.id, a]));
  const merged: ApprovalItem[] = [];
  for (const payload of msg.pendingApprovals) {
    const existing = local.get(payload.id);
    if (existing) {
      merged.push({
        ...existing,
        tool: payload.tool || existing.tool,
        params: payload.params ?? existing.params,
        preview: parseApprovalPreview(payload.preview) ?? existing.preview,
      });
      local.delete(payload.id);
    } else {
      merged.push({ ...payload, preview: parseApprovalPreview(payload.preview), status: "pending" });
    }
  }
  s.pendingApprovals = merged;
  if (!next.activeId) next.activeId = s.info.id;
  return next;
}

function applyApproval(state: AppState, sessionId: string, payload: ApprovalPayload): AppState {
  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, sessionId);
  if (s.pendingApprovals.some((a) => a.id === payload.id)) return state; // 幂等。
  s.pendingApprovals.push({ ...payload, preview: parseApprovalPreview(payload.preview), status: "pending" });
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
      s.local = false; // daemon 在 start_turn 里已 upsert 该会话。
      s.abortSentFor = undefined;
      s.turnError = undefined;
      // 新回合开始：上一轮的失败横幅不再适用。
      s.failedTurn = undefined;
      if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      // turn.start.data.requestId 由 runtime 下发，是 abort 的关联键。
      // 新回合没有 requestId 时也不能沿用上一回合的关联键。
      s.activeRequestId =
        typeof data.requestId === "string" ? data.requestId : undefined;
      const text = typeof data.text === "string" ? data.text : "";
      const turnId = msg.turnId;
      const requestId =
        typeof data.requestId === "string" ? data.requestId : undefined;
      const mode: SessionMode | undefined =
        data.mode === "plan" ? "plan" : data.mode === "normal" ? "normal" : undefined;
      // 优先按 requestId 精确认领；同文本的另一个 requestId 不能被旧回合认领。
      const byRequest = requestId
        ? [...s.blocks]
            .reverse()
            .find(
              (b) =>
                b.kind === "user" &&
                b.requestId === requestId &&
                !b.turnId,
            )
        : undefined;
      if (byRequest && byRequest.kind === "user") {
        byRequest.turnId = turnId;
        byRequest.rejected = false;
        break;
      }
      // 只有 turn.start 完全没有 requestId（旧 daemon 兼容）才允许文本回退。
      // 带 requestId 但未匹配时必须视为另一回合，不能抢走别的乐观块。
      if (!requestId) {
        const lastUser = [...s.blocks].reverse().find((b) => b.kind === "user");
        if (
          lastUser &&
          lastUser.kind === "user" &&
          lastUser.text === text &&
          !lastUser.turnId
        ) {
          lastUser.turnId = turnId;
          lastUser.rejected = false;
          break;
        }
      }
      // 重放/迟到 turn.start：同 turnId 的用户块已存在时不得重复插入。
      if (
        text &&
        !s.blocks.some((b) => b.kind === "user" && b.turnId === turnId)
      ) {
        s.blocks.push({ kind: "user", text, turnId, mode });
      }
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
      // 只有缺 callId 的旧事件才按“上一个同名待执行卡片”归并；带 callId 时
      // 必须精确匹配，否则同名多次调用（A、B）会被错误合并成一张卡。
      if (!card && !callId) {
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
      if (!target) {
        // 仅在事件缺 callId（或卡片还没有 callId）时按同名未完成卡片回退，
        // 避免结束事件串到另一个同名调用上。
        const last = lastTool(s);
        if (
          last &&
          last.name === name &&
          (!callId || !last.callId) &&
          (last.status === "pending" || last.status === "running")
        ) {
          target = last;
        }
      }
      const failure = data.error ?? data.result;
      if (target) {
        target.status = ok ? "success" : "error";
        if (callId) target.callId = callId;
        if (!ok) {
          target.error = errorMessage(failure);
          target.errorData = structuredErrorData(data.result ?? data.error);
          target.result = undefined;
        } else {
          target.result = resultToString(data.result);
          target.error = undefined;
          target.errorData = undefined;
        }
      } else {
        a.tools.push({
          key: callId ?? `${msg.turnId}:${msg.seq}`,
          callId,
          name,
          status: ok ? "success" : "error",
          params: {},
          result: ok ? resultToString(data.result) : undefined,
          error: ok ? undefined : errorMessage(failure),
          errorData: ok ? undefined : structuredErrorData(data.result ?? data.error),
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
          preview: parseApprovalPreview(data.preview),
          status: "pending",
        });
      }
      s.isStreaming = true;
      break;

    case "approval.resolved": {
      const id = String(data.id ?? "");
      if (!id) break;
      const pending = s.pendingApprovals.find((p) => p.id === id);
      const decision =
        typeof data.decision === "string" && data.decision
          ? data.decision
          : pending?.decision ?? "unknown";
      s.pendingApprovals = s.pendingApprovals.filter((p) => p.id !== id);
      const item: ApprovalHistoryItem = {
        id,
        tool: pending?.tool ?? (typeof data.tool === "string" && data.tool ? data.tool : "工具"),
        params: pending?.params ?? ((data.params as Record<string, unknown>) ?? {}),
        risk: pending?.risk ?? (typeof data.risk === "string" ? data.risk : undefined),
        preview: pending?.preview ?? parseApprovalPreview(data.preview),
        decision,
        at: msg.ts,
      };
      const existing = s.approvalHistory.find((h) => h.id === id);
      if (existing) Object.assign(existing, item);
      else s.approvalHistory.push(item);
      break;
    }

    case "context": {
      const categories =
        typeof data.categories === "object" && data.categories !== null
          ? (data.categories as Record<string, unknown>)
          : {};
      const numberOrZero = (value: unknown): number =>
        typeof value === "number" && Number.isFinite(value) ? value : 0;
      const window = numberOrZero(data.contextWindow);
      const free = typeof categories.free === "number" ? categories.free : null;
      next.context = {
        estimated: data.estimated === true,
        totalEstimated: numberOrZero(data.totalEstimated),
        contextWindow: window > 0 ? window : null,
        categories: {
          system: numberOrZero(categories.system),
          messages: numberOrZero(categories.messages),
          tools: numberOrZero(categories.tools),
          skills: numberOrZero(categories.skills),
          free,
        },
        messageCount: numberOrZero(data.messageCount),
        toolCount: numberOrZero(data.toolCount),
      };
      break;
    }

    case "usage": {
      const a = currentAssistant(s);
      // daemon 的 usage 键是 input / output / total（agent/llm.py）；
      // 扩展字段兼容 camelCase 与 snake_case，缺失保持 undefined。
      a.usage = {
        inputTokens: usageNumber(data, "input", "inputTokens", "input_tokens"),
        outputTokens: usageNumber(data, "output", "outputTokens", "output_tokens"),
        totalTokens: usageNumber(data, "total", "totalTokens", "total_tokens"),
        cost: usageNumber(data, "cost"),
        requests: usageNumber(data, "requests"),
        cacheRead: usageNumber(data, "cacheRead", "cache_read"),
        cacheWrite: usageNumber(data, "cacheWrite", "cache_write"),
        errors: usageNumber(data, "errors"),
      };
      break;
    }

    case "error": {
      const a = currentAssistant(s);
      const message = typeof data.message === "string" ? data.message : "出现未知错误";
      a.turnError = message;
      a.streaming = false;
      s.isStreaming = false;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      // 未认领的乐观消息从未被服务端接受；error 后不能留在“待发送”。
      for (const block of s.blocks) {
        if (block.kind === "user" && !block.turnId) block.rejected = true;
      }
      // 轮次级失败由随后的 turn.end（status/error_code）统一收口到
      // failedTurn；这里不再写全局 lastError，避免出现第二个旧语义横幅。
      break;
    }

    case "turn.end": {
      const a = currentAssistant(s);
      const finishedRequestId = s.activeRequestId;
      s.isStreaming = false;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      a.streaming = false;
      if (finishedRequestId && next.receipts[finishedRequestId]) {
        const receipts = { ...next.receipts };
        delete receipts[finishedRequestId];
        next.receipts = receipts;
      }
      const status = typeof data.status === "string" ? data.status : "";
      const errorCode =
        typeof data.error_code === "string" && data.error_code
          ? data.error_code
          : undefined;
      if (status === "error" || errorCode !== undefined) {
        // 失败轮：把横幅绑定到这一轮的用户输入与错误码，而不是「最后一条输入」。
        const user = turnUserBlock(s, msg.turnId);
        const reason =
          (typeof data.message === "string" && data.message) ||
          a.turnError ||
          "本轮执行失败";
        s.failedTurn = {
          turnId: msg.turnId,
          text: user?.text ?? "",
          code: errorCode ?? "turn_error",
          message: reason,
          requestId: user?.requestId,
          mode: user?.mode,
          permission: user?.permission,
          model: user?.model,
        };
        if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      } else {
        // done / aborted / paused_budget：这一轮没有失败，清掉旧失败标记。
        s.failedTurn = undefined;
        if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      }
      break;
    }

    case "session.updated": {
      // data 形状宽松：尽量吸收 id/title/model/updatedAt。
      const info = s.info;
      if (typeof data.title === "string") info.title = data.title;
      if (typeof data.archived === "boolean") info.archived = data.archived;
      else if (typeof data.archived === "number") info.archived = data.archived;
      if (typeof data.model === "string") info.model = data.model;
      if (typeof data.permissionMode === "string") info.permissionMode = data.permissionMode;
      if (typeof data.mode === "string") info.mode = data.mode;
      if (typeof data.stateVersion === "number") info.stateVersion = data.stateVersion;
      if (typeof data.updatedAt === "number") info.updatedAt = data.updatedAt;
      if (typeof data.id === "string" && data.id !== info.id) {
        // 会话改名：迁移 activeId。
        info.id = data.id;
        if (next.activeId === sessionId) next.activeId = data.id;
      }
      // 最近更新的会话排最前（侧栏顺序与 daemon 的 updated_at 排序一致）。
      const index = next.sessions.indexOf(s);
      if (index > 0) {
        next.sessions.splice(index, 1);
        next.sessions.unshift(s);
      }
      break;
    }
  }

  if (!next.activeId) next.activeId = s.info.id;
  return next;
}
