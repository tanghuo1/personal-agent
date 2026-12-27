// 桌面端协议 v1（daemon/protocol.py 的 TS 镜像；线上形状以 Python 侧为准）。

import { applyPreviewConflicts, type ApprovalPreviewConflicts } from "./approvalConflicts";
import { parseMailHtmlPreview, type ApprovalPreviewResource, type MailHtmlAnalysisExtra } from "./approvalMailPreview";
import { parseEditPreviewFields, type ApprovalEditedField } from "./approvalEditPreview";

export const PROTOCOL_VERSION = 1;

// ---- 客户端 → 服务端 ----

export interface HelloMessage {
  type: "hello";
  protocol: number;
  token: string;
  client: string;
  /**
   * 续传游标（可选）：daemon/server.py `Connection.run` 读取 hello 的
   * `sessionId`（默认 "default"）与 `lastSeq`（必须是 int），把该会话
   * `seq > lastSeq` 的事件在 welcome + snapshot 之后补发。
   * 注意：`lastSeq` 是**单个整数**而非按会话的映射——传对象会被 daemon 以
   * `bad_message` 关闭连接（code 1008）。
   */
  sessionId?: string;
  lastSeq?: number;
}

export interface PromptMessage {
  type: "prompt";
  requestId: string;
  sessionId: string;
  text: string;
  mode: "normal" | "plan";
  permission?: "readonly" | "ask" | "auto" | null;
  /** 附加字段：协议校验放行未知键，daemon 侧按会话落库。 */
  model?: string;
}

export interface AbortMessage {
  type: "abort";
  requestId: string;
  sessionId: string;
}

export interface ApprovalRespondMessage {
  type: "approval.respond";
  id: string;
  /** `allow_always` 仍被协议接受，但 daemon 会降级为一次授权。 */
  decision: "allow_once" | "allow_always" | "deny";
}

/** 审批卡片只提供一次性授权或拒绝；不向用户提供“始终允许”。 */
export const APPROVAL_UI_DECISIONS: readonly ApprovalRespondMessage["decision"][] = [
  "allow_once",
  "deny",
];

export interface SubscribeMessage {
  type: "subscribe";
  sessionId: string;
  /** 只补发 seq > lastSeq 的事件；省略时 daemon 视为 0。 */
  lastSeq: number;
}

export interface UnsubscribeMessage {
  type: "unsubscribe";
  sessionId: string;
}

export type ClientMessage =
  | HelloMessage
  | PromptMessage
  | AbortMessage
  | ApprovalRespondMessage
  | SubscribeMessage
  | UnsubscribeMessage;

// ---- 服务端 → 客户端 ----

export interface WelcomeMessage {
  type: "welcome";
  protocol: number;
  runtimeId: string;
  epoch: number;
  capabilities: string[];
}

export interface SnapshotMessage {
  type: "snapshot";
  sessionId: string;
  stateVersion: number;
  lastSeq: number;
  isStreaming: boolean;
  pendingApprovals: ApprovalPayload[];
  /**
   * 补发窗口被截断时出现：本次实际补发的第一条事件 seq。
   * seq 小于它的旧事件本次没有下发（仍保留在服务端）；未截断时字段不出现。
   */
  truncatedBeforeSeq?: number;
}

export interface ReceiptMessage {
  type: "receipt";
  requestId: string;
  status: "accepted" | "rejected";
  /** 回执所属会话；旧 daemon 缺省时按 active session 兼容。 */
  sessionId?: string;
  message?: string;
}

/** apply_patch 审批预览里的单个文件摘要（daemon 已规范化，不含原始参数）。 */
export interface ApprovalPreviewFile {
  path: string;
  additions: number;
  deletions: number;
  hunks?: number;
  beforeSha256: string;
  afterSha256: string;
}

/** C1：edit_file 审批预览的行级 diff（后端生成并脱敏）。 */
export interface ApprovalPreviewDiffRow {
  kind: "context" | "add" | "remove";
  text: string;
}

/** C1：mail_send 收件人及其是否首次发送。 */
export interface ApprovalPreviewRecipient {
  address: string;
  firstTime: boolean;
  /** A1：来自联系人名字解析时的原名字（显示为「名字 → 地址」）。 */
  resolvedFrom?: string;
}

/** C1：待批准列表里 mail_send 附件的名称与大小。 */
export interface ApprovalPreviewAttachmentDetail {
  name: string;
  size: number | null;
}

/** C1：calendar_accept_invite 预览里的单个邀请事件（字段已打码）。 */
export interface ApprovalPreviewInviteEvent {
  uid: string;
  title: string;
  start: string;
  end: string;
  allDay: boolean;
  location: string;
  organizer: string;
  rrule: string;
  note: string;
}

/** C1：calendar_accept_invite 预览里的来源邮件信息（字段已打码）。 */
export interface ApprovalPreviewInviteSource {
  account: string;
  uid: number | null;
  from: string;
  subject: string;
}

/** 审批预览：各工具由 daemon 规范化并脱敏，前端只负责渲染。 */
export interface ApprovalPreview extends MailHtmlAnalysisExtra {
  kind: "apply_patch" | string;
  fileCount?: number;
  additions?: number;
  deletions?: number;
  hunks?: number;
  files: ApprovalPreviewFile[];
  diff: string;
  diffTruncated?: boolean;
  /** F6 browser_click / browser_fill 审批卡片字段。 */
  url?: string;
  elementText?: string;
  value?: string;
  selector?: string;
  tool?: string;
  /** C1 write_file。 */
  path?: string;
  action?: "create" | "overwrite" | string;
  exists?: boolean;
  bytes?: number;
  lines?: string[];
  lineCount?: number;
  truncated?: boolean;
  /** C1 edit_file。 */
  diffRows?: ApprovalPreviewDiffRow[];
  /** C1 mail_send。 */
  recipients?: ApprovalPreviewRecipient[];
  subject?: string;
  bodyPreview?: string;
  bodyTruncated?: boolean;
  /** C1：待批准列表里的打码后全文。 */
  body?: string;
  /** A1：mail_send 预览规则版本、账户、回复原信与 HTML 正文。 */
  version?: number;
  account?: string;
  replyToUid?: number;
  replyFrom?: string;
  replySubject?: string;
  htmlPresent?: boolean;
  htmlText?: string;
  htmlTruncated?: boolean;
  htmlLinks?: string[];
  htmlMatchesBody?: boolean;
  /** A1：HTML 隐藏文字与资源地址（旧预览可能没有）。 */
  htmlHidden?: string;
  htmlResources?: ApprovalPreviewResource[];
  htmlOnly?: boolean;
  attachments?: string[];
  /** C1：待批准列表里的附件名与大小。 */
  attachmentDetails?: ApprovalPreviewAttachmentDetail[];
  /** C1 待批准编辑：可改字段、修改次数与已改字段原值（打码）。 */
  editable?: string[]; editCount?: number; editedFields?: ApprovalEditedField[];
  /** C1 calendar_add 预览。 */
  title?: string;
  start?: string;
  end?: string;
  allDay?: boolean;
  location?: string;
  note?: string;
  rrule?: string;
  /** C1 calendar_accept_invite 预览。 */
  events?: ApprovalPreviewInviteEvent[];
  organizer?: string;
  source?: ApprovalPreviewInviteSource;
  error?: string;
  /** C2：calendar_add / calendar_accept_invite 的冲突提示。 */
  conflicts?: ApprovalPreviewConflicts;
  /** C1 run_shell。 */
  command?: string;
  cwd?: string;
  /** C1 schedule_create。 */
  cron?: string;
  cronDescription?: string;
  prompt?: string;
  name?: string;
  /** C1 mail_save_attachment。 */
  uid?: number;
  filename?: string;
  savedName?: string;
  renamed?: boolean;
  dest?: string;
  /** C1：命中 persist 时显示醒目说明。 */
  persist?: boolean;
}

/** C2：外部内容来源（工具名 + 来源标识，不含外部原文）。 */
export interface TaintSource {
  tool: string;
  source: string;
}

/** approval.request / snapshot.pendingApprovals 共用形状。 */
export interface ApprovalPayload {
  id: string;
  tool: string;
  params: Record<string, unknown>;
  risk?: string;
  sessionId?: string;
  /** 仅 apply_patch 等可复核工具提供；缺失时 UI 回退到 params。 */
  preview?: ApprovalPreview;
  /** C2：本次调用的能力标签（中文说明由前端渲染）。 */
  capabilities?: string[];
  /** C2：本轮已读外部内容的来源（不含 untrusted 原文）。 */
  taintSources?: TaintSource[];
  /** C2：需要确认的原因代码（tainted / ask / unknown_recipient 等）。 */
  reason?: string;
  permissionMode?: string;
}

/** 校验并规范化能力标签列表；接受数组，忽略非法项。 */
export function parseCapabilities(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const items = value.filter((item): item is string => typeof item === "string" && item.length > 0);
  return items.length > 0 ? items : undefined;
}

/** 校验并规范化污染来源列表；接受 {tool, source} 对象或字符串。 */
export function parseTaintSources(value: unknown): TaintSource[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const items: TaintSource[] = [];
  for (const entry of value) {
    if (typeof entry === "object" && entry !== null) {
      const raw = entry as Record<string, unknown>;
      const source = typeof raw.source === "string" ? raw.source : "";
      if (!source) continue;
      items.push({ tool: typeof raw.tool === "string" ? raw.tool : "", source });
    } else if (typeof entry === "string" && entry) {
      items.push({ tool: "", source: entry });
    }
  }
  return items.length > 0 ? items : undefined;
}

function previewNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** 校验线上 JSON 里的 preview；形状不对返回 undefined，让 UI 回退到 params。 */
export function parseApprovalPreview(value: unknown): ApprovalPreview | undefined {
  if (typeof value !== "object" || value === null) return undefined;
  const raw = value as Record<string, unknown>;
  if (raw.kind === "browser_act") {
    return {
      kind: "browser_act",
      files: [],
      diff: "",
      url: typeof raw.url === "string" ? raw.url : "",
      elementText: typeof raw.elementText === "string" ? raw.elementText : "",
      value: typeof raw.value === "string" ? raw.value : undefined,
      selector: typeof raw.selector === "string" ? raw.selector : undefined,
      tool: typeof raw.tool === "string" ? raw.tool : undefined,
    };
  }
  const kind = typeof raw.kind === "string" ? raw.kind : "";
  if (kind === "write_file") {
    if (typeof raw.path !== "string" || !Array.isArray(raw.lines)) return undefined;
    if (!raw.lines.every((line): line is string => typeof line === "string")) return undefined;
    return {
      kind,
      files: [],
      diff: "",
      path: raw.path,
      action: raw.action === "overwrite" ? "overwrite" : "create",
      exists: raw.exists === true,
      bytes: previewNumber(raw.bytes) ?? 0,
      lines: [...raw.lines],
      lineCount: previewNumber(raw.lineCount) ?? raw.lines.length,
      truncated: raw.truncated === true,
      persist: raw.persist === true,
    };
  }
  if (kind === "edit_file") {
    if (typeof raw.path !== "string" || !Array.isArray(raw.diffRows)) return undefined;
    const diffRows: ApprovalPreviewDiffRow[] = [];
    for (const entry of raw.diffRows) {
      if (typeof entry !== "object" || entry === null) return undefined;
      const row = entry as Record<string, unknown>;
      if (
        (row.kind !== "context" && row.kind !== "add" && row.kind !== "remove") ||
        typeof row.text !== "string"
      ) {
        return undefined;
      }
      diffRows.push({ kind: row.kind, text: row.text });
    }
    return {
      kind,
      files: [],
      diff: "",
      path: raw.path,
      additions: previewNumber(raw.additions) ?? diffRows.filter((row) => row.kind === "add").length,
      deletions:
        previewNumber(raw.deletions) ?? diffRows.filter((row) => row.kind === "remove").length,
      diffRows,
      persist: raw.persist === true,
    };
  }
  if (kind === "mail_send") {
    if (!Array.isArray(raw.recipients)) return undefined;
    const recipients: ApprovalPreviewRecipient[] = [];
    for (const entry of raw.recipients) {
      if (typeof entry !== "object" || entry === null) return undefined;
      const item = entry as Record<string, unknown>;
      if (typeof item.address !== "string") return undefined;
      const recipient: ApprovalPreviewRecipient = {
        address: item.address,
        firstTime: item.firstTime === true,
      };
      if (typeof item.resolvedFrom === "string" && item.resolvedFrom) {
        recipient.resolvedFrom = item.resolvedFrom;
      }
      recipients.push(recipient);
    }
    const attachments: string[] = [];
    if (Array.isArray(raw.attachments)) {
      for (const entry of raw.attachments) {
        if (typeof entry === "string") attachments.push(entry);
      }
    }
    const attachmentDetails: ApprovalPreviewAttachmentDetail[] = [];
    if (Array.isArray(raw.attachmentDetails)) {
      for (const entry of raw.attachmentDetails) {
        if (typeof entry !== "object" || entry === null) continue;
        const detail = entry as Record<string, unknown>;
        if (typeof detail.name !== "string") continue;
        const size = previewNumber(detail.size);
        attachmentDetails.push({ name: detail.name, size: size ?? null });
      }
    }
    return {
      kind,
      files: [],
      diff: "",
      recipients,
      subject: typeof raw.subject === "string" ? raw.subject : "",
      bodyPreview: typeof raw.bodyPreview === "string" ? raw.bodyPreview : "",
      bodyTruncated: raw.bodyTruncated === true,
      body: typeof raw.body === "string" ? raw.body : undefined,
      version: previewNumber(raw.version),
      account: typeof raw.account === "string" ? raw.account : undefined,
      replyToUid: previewNumber(raw.replyToUid),
      replyFrom: typeof raw.replyFrom === "string" ? raw.replyFrom : undefined,
      replySubject: typeof raw.replySubject === "string" ? raw.replySubject : undefined,
      ...parseMailHtmlPreview(raw),
      attachments,
      attachmentDetails,
      ...parseEditPreviewFields(raw),
      persist: raw.persist === true,
    };
  }
  if (kind === "calendar_add") {
    if (typeof raw.title !== "string" || typeof raw.start !== "string") return undefined;
    return applyPreviewConflicts<ApprovalPreview>({
      kind,
      files: [],
      diff: "",
      title: raw.title,
      start: raw.start,
      end: typeof raw.end === "string" ? raw.end : "",
      allDay: raw.allDay === true,
      location: typeof raw.location === "string" ? raw.location : "",
      note: typeof raw.note === "string" ? raw.note : "",
      rrule: typeof raw.rrule === "string" ? raw.rrule : "",
      ...parseEditPreviewFields(raw),
      persist: raw.persist === true,
    }, raw);
  }
  if (kind === "calendar_accept_invite") {
    if (!Array.isArray(raw.events)) return undefined;
    const events: ApprovalPreviewInviteEvent[] = [];
    for (const entry of raw.events) {
      if (typeof entry !== "object" || entry === null) return undefined;
      const item = entry as Record<string, unknown>;
      if (typeof item.title !== "string" || typeof item.start !== "string") return undefined;
      events.push({
        uid: typeof item.uid === "string" ? item.uid : "",
        title: item.title,
        start: item.start,
        end: typeof item.end === "string" ? item.end : "",
        allDay: item.allDay === true,
        location: typeof item.location === "string" ? item.location : "",
        organizer: typeof item.organizer === "string" ? item.organizer : "",
        rrule: typeof item.rrule === "string" ? item.rrule : "",
        note: typeof item.note === "string" ? item.note : "",
      });
    }
    const rawSource = typeof raw.source === "object" && raw.source !== null
      ? (raw.source as Record<string, unknown>) : {};
    return applyPreviewConflicts<ApprovalPreview>({
      kind,
      files: [],
      diff: "",
      events,
      organizer: typeof raw.organizer === "string" ? raw.organizer : "",
      source: {
        account: typeof rawSource.account === "string" ? rawSource.account : "",
        uid: previewNumber(rawSource.uid) ?? null,
        from: typeof rawSource.from === "string" ? rawSource.from : "",
        subject: typeof rawSource.subject === "string" ? rawSource.subject : "",
      },
      error: typeof raw.error === "string" ? raw.error : undefined,
      persist: raw.persist === true,
    }, raw);
  }
  if (kind === "run_shell") {
    if (typeof raw.command !== "string") return undefined;
    return {
      kind,
      files: [],
      diff: "",
      command: raw.command,
      cwd: typeof raw.cwd === "string" ? raw.cwd : "",
      persist: raw.persist === true,
    };
  }
  if (kind === "schedule_create") {
    if (typeof raw.cron !== "string" || typeof raw.prompt !== "string") return undefined;
    return {
      kind,
      files: [],
      diff: "",
      cron: raw.cron,
      cronDescription:
        typeof raw.cronDescription === "string" && raw.cronDescription
          ? raw.cronDescription
          : raw.cron,
      prompt: raw.prompt,
      name: typeof raw.name === "string" ? raw.name : undefined,
      persist: raw.persist === true,
    };
  }
  if (kind === "mail_save_attachment") {
    if (typeof raw.path !== "string") return undefined;
    return {
      kind,
      files: [],
      diff: "",
      uid: previewNumber(raw.uid),
      filename: typeof raw.filename === "string" ? raw.filename : "",
      savedName: typeof raw.savedName === "string" ? raw.savedName : "",
      path: raw.path,
      dest: typeof raw.dest === "string" ? raw.dest : "",
      renamed: raw.renamed === true,
      persist: raw.persist === true,
    };
  }
  if (!Array.isArray(raw.files) || typeof raw.diff !== "string") return undefined;
  const files: ApprovalPreviewFile[] = [];
  for (const entry of raw.files) {
    if (typeof entry !== "object" || entry === null) return undefined;
    const file = entry as Record<string, unknown>;
    if (
      typeof file.path !== "string" ||
      typeof file.additions !== "number" ||
      typeof file.deletions !== "number" ||
      typeof file.beforeSha256 !== "string" ||
      typeof file.afterSha256 !== "string"
    ) {
      return undefined;
    }
    files.push({
      path: file.path,
      additions: file.additions,
      deletions: file.deletions,
      hunks: previewNumber(file.hunks),
      beforeSha256: file.beforeSha256,
      afterSha256: file.afterSha256,
    });
  }
  return {
    kind: typeof raw.kind === "string" && raw.kind ? raw.kind : "apply_patch",
    fileCount: previewNumber(raw.fileCount),
    additions: previewNumber(raw.additions),
    deletions: previewNumber(raw.deletions),
    hunks: previewNumber(raw.hunks),
    files,
    diff: raw.diff,
    diffTruncated:
      typeof raw.diffTruncated === "boolean" ? raw.diffTruncated : undefined,
  };
}

export interface ApprovalRequestMessage extends ApprovalPayload {
  type: "approval.request";
}

export interface ErrorMessage {
  type: "error";
  code: string;
  message: string;
  requestId?: string;
}

/** 事件名全集（daemon/protocol.py EVENT_NAMES）。 */
export type EventName =
  | "turn.start"
  | "assistant.delta"
  | "assistant.done"
  | "reasoning.delta"
  | "tool.requested"
  | "tool.start"
  | "tool.end"
  | "approval.request"
  | "approval.resolved"
  | "usage"
  | "context"
  | "error"
  | "turn.end"
  | "session.updated"
  | "session.tainted"
  | "schedule.fired";

export interface EventMessage {
  type: "event";
  seq: number;
  turnId: string;
  sessionId: string;
  name: EventName;
  ts: number;
  data: Record<string, unknown>;
}

/** GET /api/sessions 里会话的正在运行回合进度（daemon/server.py）。 */
export interface SessionActiveInfo {
  turnId: string;
  requestId: string;
  /** Unix 秒（浮点）；缺失/未知时为 null。 */
  startedAt: number | null;
  elapsedMs: number;
  status: string;
  currentTool: string | null;
  toolCount: number;
  /** Unix 秒（浮点）；该回合没有任何事件时为 null。 */
  lastEventAt: number | null;
}

/** GET /api/sessions 的条目（daemon/server.py list_sessions_endpoint）。 */
export interface SessionSummary {
  id: string;
  /** 用户可编辑标题（≤80 字符）；null 表示沿用首条用户消息回退。 */
  title?: string | null;
  /** SQLite 里是 INTEGER；JSON 里可能是 bool 或 0/1。 */
  archived?: boolean | number | null;
  model?: string | null;
  permissionMode?: string | null;
  mode?: string | null;
  stateVersion?: number;
  /** Unix 秒（浮点）。 */
  createdAt?: number;
  updatedAt?: number;
  /** 有在跑回合时的进度；空闲/旧 daemon 为 null/缺失。 */
  active?: SessionActiveInfo | null;
  [key: string]: unknown;
}

export interface SessionsResponse {
  sessions: SessionSummary[];
}

/** 会话可落库的权限模式（daemon/server.py PATCH /api/sessions/{id}）。 */
export type PermissionMode = "readonly" | "ask" | "auto";

/** 会话模式：普通对话或计划模式。 */
export type SessionMode = "normal" | "plan";

/** GET /api/models 的条目（P1 契约）。 */
export interface ModelInfo {
  id: string;
  displayName: string;
  contextWindow?: number;
  maxOutputTokens?: number;
  reasoning?: boolean;
  toolCall?: boolean;
}

export interface ModelsResponse {
  models: ModelInfo[];
  /** 网关来源，例如 "magpie"。 */
  source?: string;
}

/** PATCH /api/sessions/{id} 的请求体。 */
export interface SessionConfigPatch {
  model?: string;
  permissionMode?: PermissionMode;
  mode?: SessionMode;
  /** ≤80 字符；P3-2 契约。 */
  title?: string;
  archived?: boolean;
}

/** 前端会话视图里的信息：daemon 摘要直接复用。 */
export type SessionInfo = SessionSummary;

export type ServerMessage =
  | WelcomeMessage
  | SnapshotMessage
  | ReceiptMessage
  | EventMessage
  | ApprovalRequestMessage
  | ErrorMessage;

export function isServerMessage(raw: unknown): raw is ServerMessage {
  if (typeof raw !== "object" || raw === null) return false;
  if (!("type" in raw)) return false;
  // `in` 收窄后 type 为 unknown，再做字符串判定。
  return typeof raw.type === "string";
}

export function makeHello(token: string, resume?: { sessionId: string; lastSeq: number }): HelloMessage {
  const msg: HelloMessage = { type: "hello", protocol: PROTOCOL_VERSION, token, client: "web" };
  if (resume) {
    msg.sessionId = resume.sessionId;
    msg.lastSeq = resume.lastSeq;
  }
  return msg;
}

export function makePrompt(
  requestId: string,
  sessionId: string,
  text: string,
  mode: "normal" | "plan",
  permission: "readonly" | "ask" | "auto" | null,
  model?: string,
): PromptMessage {
  const msg: PromptMessage = { type: "prompt", requestId, sessionId, text, mode, permission };
  if (model) msg.model = model;
  return msg;
}

export function makeAbort(requestId: string, sessionId: string): AbortMessage {
  return { type: "abort", requestId, sessionId };
}

export function makeApprovalRespond(
  id: string,
  decision: ApprovalRespondMessage["decision"],
): ApprovalRespondMessage {
  return { type: "approval.respond", id, decision };
}

/** 订阅一个会话：daemon 先回快照，再补发 seq > lastSeq 的事件。 */
export function makeSubscribe(sessionId: string, lastSeq = 0): SubscribeMessage {
  return { type: "subscribe", sessionId, lastSeq: Math.max(0, Math.floor(lastSeq)) };
}

export function makeUnsubscribe(sessionId: string): UnsubscribeMessage {
  return { type: "unsubscribe", sessionId };
}

/** 由 WS 地址推导 HTTP 源（同端口的 /api/sessions）。 */
export function httpOrigin(wsUrl: string): string {
  const url = new URL(wsUrl, window.location.href);
  return `${url.protocol === "wss:" ? "https:" : "http:"}//${url.host}`;
}

/** 连接信息的注入与回退解析。
 * 优先级：window.__PA_CONNECTION__（shell 注入）→
 *         window.personalAgent.getConnection()（Electron preload）→
 *         VITE_WS_URL + VITE_PA_TOKEN（开发，指向 mock）→ localStorage("pa_conn")。
 *
 * 生产构建不读 localStorage 里的令牌：只有开发环境（import.meta.env.DEV）或显式
 * window.__PA_ALLOW_STORAGE__ === true 时才走该回退。全都拿不到时返回
 * configured:false（不是猜一个 8765 端口），由 UI 提示从桌面壳启动。 */
export interface ConnectionInfo {
  /** 完整 ws:// 或 wss:// 地址；未配置时为空串。 */
  wsUrl: string;
  token: string;
  source: "shell" | "preload" | "env" | "storage" | "unconfigured";
  /** false 表示没有任何可用的连接注入：不要建连、不要重连。 */
  configured: boolean;
}

declare global {
  interface Window {
    __PA_CONNECTION__?: { port: number; token: string };
    /** 本地调试逃生口：生产构建也允许读 localStorage("pa_conn")。 */
    __PA_ALLOW_STORAGE__?: boolean;
    personalAgent?: {
      getConnection: () => { port: number; token: string } | null;
      /** F1：系统通知设置读写（Electron preload 桥）。 */
      getNotificationPrefs?: () => unknown;
      setNotificationPrefs?: (prefs: unknown) => unknown;
      /** F1：点击系统通知后主进程发来跳转事件；返回取消订阅函数。 */
      onNotificationJump?: (
        callback: (payload: { sessionId?: string | null; notificationId?: string | null; parkedId?: string | null }) => void,
      ) => (() => void) | void;
    };
  }
}

function fromPort(port: number, token: string, source: ConnectionInfo["source"]): ConnectionInfo {
  return { wsUrl: `ws://127.0.0.1:${port}/ws`, token, source, configured: true };
}

export function resolveConnection(): ConnectionInfo {
  const injected = window.__PA_CONNECTION__;
  if (injected && injected.port && typeof injected.token === "string") {
    return fromPort(injected.port, injected.token, "shell");
  }
  try {
    const fromPreload = window.personalAgent?.getConnection();
    if (fromPreload && fromPreload.port) {
      return fromPort(fromPreload.port, fromPreload.token ?? "", "preload");
    }
  } catch {
    // preload 未就绪，继续回退。
  }
  const envUrl = import.meta.env.VITE_WS_URL as string | undefined;
  if (envUrl) {
    return { wsUrl: envUrl, token: (import.meta.env.VITE_PA_TOKEN as string | undefined) ?? "", source: "env", configured: true };
  }
  // 生产构建里 import.meta.env.DEV 被静态替换为 false，令牌不会从页面存储泄漏；
  // window.__PA_ALLOW_STORAGE__ 是给本地手工调试留的显式逃生口。
  if (import.meta.env.DEV || window.__PA_ALLOW_STORAGE__ === true) {
    try {
      const stored = window.localStorage.getItem("pa_conn");
      if (stored) {
        const parsed = JSON.parse(stored) as { wsUrl?: string; token?: string };
        if (parsed.wsUrl) {
          return { wsUrl: parsed.wsUrl, token: parsed.token ?? "", source: "storage", configured: true };
        }
      }
    } catch {
      // 忽略坏数据。
    }
  }
  return { wsUrl: "", token: "", source: "unconfigured", configured: false };
}

export function newRequestId(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return crypto.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}
