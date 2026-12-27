// 运维面板 API：操作记录、用量面板与浏览器持久资料（从 ops.ts 拆出）。

import { httpOrigin, parseApprovalPreview, parseTaintSources, type ApprovalPreview, type ConnectionInfo, type TaintSource } from "./protocol";
import { asNumber, asString, asStringArray, pickNumber, request, requestWithDetail } from "./opsShared";
import type { Fetched } from "./opsShared";

// ---------------------------------------------------------------------------
// R21（阶段 E · F11）：操作记录页
// 后端 GET /api/actions 返回 camelCase；同时兼容 snake_case 联调。
// ---------------------------------------------------------------------------
export interface ActionItem {
  id: string;
  ts: number;
  sessionId: string | null;
  turnId: string | null;
  tool: string;
  capabilities: string[];
  summary: string;
  target: string;
  approvedBy: string;
  result: string;
  /** F12：延迟发信仍可撤回时的队列 id；其他操作为 null/undefined。 */
  queueId?: string | null;
}

export interface ActionsPayload {
  actions: ActionItem[];
}

export type ActionFilter = "all" | "execute" | "send_external" | "delete" | "write" | "persist";

export const ACTION_FILTERS: { id: ActionFilter; label: string }[] = [
  { id: "all", label: "全部" },
  { id: "execute", label: "执行" },
  { id: "send_external", label: "外发" },
  { id: "delete", label: "删除" },
  { id: "write", label: "写文件" },
  { id: "persist", label: "定时" },
];

export const ACTION_CAPABILITY_LABELS: Record<string, string> = {
  execute: "执行",
  send_external: "外发",
  delete: "删除",
  write_workspace: "写文件",
  write_outside: "写文件",
  persist: "定时",
  read_local: "读取",
  read_external: "读取外部",
};

export function actionCapabilityLabels(action: Pick<ActionItem, "tool" | "capabilities">): string[] {
  // C1 mail_draft：按工具名显示「起草邮件」，不显示成 write_workspace 的「写文件」。
  if (action.tool === "mail_draft") return ["起草邮件"];
  const caps = Array.from(new Set(action.capabilities.map((cap) => ACTION_CAPABILITY_LABELS[cap] ?? cap)));
  return caps;
}

export function actionMatchesFilter(action: ActionItem, filter: ActionFilter): boolean {
  if (filter === "all") return true;
  if (filter === "write") {
    return action.capabilities.includes("write_workspace") || action.capabilities.includes("write_outside");
  }
  return action.capabilities.includes(filter);
}

export function normalizeAction(raw: unknown): ActionItem | null {
  if (typeof raw !== "object" || raw === null) return null;
  const row = raw as Record<string, unknown>;
  const id = asString(row.id).trim();
  if (!id) return null;
  const sessionId = asString(row.sessionId) || asString(row.session_id);
  const turnId = asString(row.turnId) || asString(row.turn_id);
  const rawQueue = row.queueId ?? row.queue_id;
  return {
    id,
    ts: pickNumber(row, "ts") ?? 0,
    sessionId: sessionId ? sessionId : null,
    turnId: turnId ? turnId : null,
    tool: asString(row.tool),
    capabilities: asStringArray(row.capabilities),
    summary: asString(row.summary),
    target: asString(row.target),
    approvedBy: asString(row.approvedBy) || asString(row.approved_by),
    result: asString(row.result) || "ok",
    queueId: typeof rawQueue === "string" && rawQueue.trim() ? rawQueue.trim() : null,
  };
}

export function normalizeActions(raw: unknown): ActionsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const list = Array.isArray(raw) ? raw : Array.isArray(body.actions) ? body.actions : [];
  const actions: ActionItem[] = [];
  for (const entry of list) {
    const item = normalizeAction(entry);
    if (item) actions.push(item);
  }
  return { actions };
}

/** 按本地日期分组（最新在前），供「操作记录」按天展示。 */
export function groupActionsByDay(actions: ActionItem[]): { day: string; items: ActionItem[] }[] {
  const sorted = [...actions].sort((a, b) => b.ts - a.ts);
  const pad = (part: number) => String(part).padStart(2, "0");
  const groups: { day: string; items: ActionItem[] }[] = [];
  for (const item of sorted) {
    const date = new Date(item.ts * 1000);
    const day = Number.isNaN(date.getTime())
      ? "未知日期"
      : `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
    const current = groups[groups.length - 1];
    if (current && current.day === day) {
      current.items.push(item);
    } else {
      groups.push({ day, items: [item] });
    }
  }
  return groups;
}

export function fetchActions(
  conn: ConnectionInfo,
  options: { since?: number; capability?: string; session?: string } = {},
  signal?: AbortSignal,
): Promise<Fetched<ActionsPayload>> {
  const params = new URLSearchParams();
  if (options.since != null) params.set("since", String(options.since));
  if (options.capability) params.set("capability", options.capability);
  if (options.session) params.set("session", options.session);
  const query = params.toString();
  return request(
    conn,
    `/api/actions${query ? `?${query}` : ""}`,
    { method: "GET", signal },
    normalizeActions,
    "操作记录获取",
  );
}

export function clearActions(conn: ConnectionInfo): Promise<Fetched<number>> {
  return requestWithDetail(
    conn,
    "/api/actions/clear",
    { method: "POST" },
    (raw) => {
      if (raw && typeof raw === "object") {
        return pickNumber(raw as Record<string, unknown>, "deleted") ?? 0;
      }
      return 0;
    },
    "清空操作记录",
  );
}

/** F12：POST /api/mail/queue/{queueId}/withdraw：撤回窗口内的延迟邮件。 */
export function withdrawQueuedMail(
  conn: ConnectionInfo,
  queueId: string,
): Promise<Fetched<{ ok: boolean; id: string }>> {
  return requestWithDetail(
    conn,
    `/api/mail/queue/${encodeURIComponent(queueId)}/withdraw`,
    { method: "POST" },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { ok: body.ok !== false, id: asString(body.id) || queueId };
    },
    "撤回邮件",
  );
}

// ---------------------------------------------------------------------------
// C1 离线待批：GET /api/parked、POST /api/parked/{id}/approve|reject
// 列表只返回预览、来源、时间与状态，不包含原始 params。
// ---------------------------------------------------------------------------
export interface ParkedAction {
  id: string;
  sessionId: string | null;
  scheduleId: string | null;
  tool: string;
  preview?: ApprovalPreview;
  capabilities: string[];
  taintSources: TaintSource[];
  trigger: string;
  createdAt: number;
  decidedAt: number | null;
  expiresAt: number;
  status: string;
  result: string;
  sessionDeleted: boolean;
}

export interface ParkedPayload {
  parked: ParkedAction[];
}

export function normalizeParkedAction(raw: unknown): ParkedAction | null {
  if (typeof raw !== "object" || raw === null) return null;
  const row = raw as Record<string, unknown>;
  const id = asString(row.id).trim();
  if (!id) return null;
  const sessionId = asString(row.sessionId) || asString(row.session_id);
  const scheduleId = asString(row.scheduleId) || asString(row.schedule_id);
  const decidedAt = pickNumber(row, "decidedAt", "decided_at");
  return {
    id,
    sessionId: sessionId || null,
    scheduleId: scheduleId || null,
    tool: asString(row.tool),
    preview: parseApprovalPreview(row.preview),
    capabilities: asStringArray(row.capabilities),
    taintSources: parseTaintSources(row.taintSources ?? row.taint_sources) ?? [],
    trigger: asString(row.trigger),
    createdAt: pickNumber(row, "createdAt", "created_at") ?? 0,
    decidedAt,
    expiresAt: pickNumber(row, "expiresAt", "expires_at") ?? 0,
    status: asString(row.status) || "pending",
    result: asString(row.result),
    sessionDeleted: row.sessionDeleted === true || row.session_deleted === true,
  };
}

export function normalizeParked(raw: unknown): ParkedPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const list = Array.isArray(raw) ? raw : Array.isArray(body.parked) ? body.parked : [];
  const parked: ParkedAction[] = [];
  for (const entry of list) {
    const item = normalizeParkedAction(entry);
    if (item) parked.push(item);
  }
  return { parked };
}

export function fetchParked(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<ParkedPayload>> {
  return request(conn, "/api/parked", { method: "GET", signal }, normalizeParked, "待批准列表获取");
}

/** C2：按通知 action_ref 查询单条待批准行最新状态；404 返回「不存在」错误。 */
export async function fetchParkedItem(
  conn: ConnectionInfo,
  parkedId: string,
  signal?: AbortSignal,
): Promise<Fetched<ParkedAction>> {
  try {
    const response = await fetch(
      `${httpOrigin(conn.wsUrl)}/api/parked/${encodeURIComponent(parkedId)}`,
      { method: "GET", headers: { "X-PA-Token": conn.token }, signal },
    );
    if (response.status === 404) return { error: "该事项已处理（待批准操作不存在）" };
    if (!response.ok) return { error: `待批准操作查询失败（HTTP ${response.status}）` };
    const raw = (await response.json()) as { parked?: unknown } | null;
    const item = normalizeParkedAction(raw?.parked);
    if (!item) return { error: "待批准操作返回格式异常" };
    return { data: item };
  } catch (err) {
    if (signal?.aborted) return { aborted: true };
    const detail = err instanceof Error ? err.message : String(err);
    return { error: `待批准操作查询失败（${detail}）` };
  }
}

export interface ParkedDecisionResult {
  ok: boolean;
  parked?: ParkedAction;
  result: unknown;
}

function parseParkedDecision(raw: unknown): ParkedDecisionResult {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  return {
    ok: body.ok !== false,
    parked: normalizeParkedAction(body.parked) ?? undefined,
    result: body.result,
  };
}

export function approveParked(
  conn: ConnectionInfo,
  parkedId: string,
): Promise<Fetched<ParkedDecisionResult>> {
  return requestWithDetail(
    conn,
    `/api/parked/${encodeURIComponent(parkedId)}/approve`,
    { method: "POST" },
    parseParkedDecision,
    "批准待批准操作",
  );
}

export function rejectParked(
  conn: ConnectionInfo,
  parkedId: string,
): Promise<Fetched<ParkedDecisionResult>> {
  return requestWithDetail(
    conn,
    `/api/parked/${encodeURIComponent(parkedId)}/reject`,
    { method: "POST" },
    parseParkedDecision,
    "拒绝待批准操作",
  );
}

export interface ParkedEditRequest {
  editCount: number;
  set: Record<string, unknown>;
  remove: Record<string, unknown>;
}

export function editParked(
  conn: ConnectionInfo,
  parkedId: string,
  edit: ParkedEditRequest,
): Promise<Fetched<ParkedDecisionResult>> {
  return requestWithDetail(
    conn,
    `/api/parked/${encodeURIComponent(parkedId)}/edit`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(edit),
    },
    parseParkedDecision,
    "修改待批准操作",
  );
}

// ---------------------------------------------------------------------------
// F10 用量面板：GET /api/usage（今日/本月/上限/按模型拆分）
// ---------------------------------------------------------------------------
export interface UsageModelRow {
  model: string;
  dailyUsed: number;
  monthlyUsed: number;
}

export interface UsagePayload {
  date: string;
  month: string;
  dailyUsed: number;
  dailyLimit: number | null;
  monthlyUsed: number;
  monthlyLimit: number | null;
  dailyRatio: number | null;
  monthlyRatio: number | null;
  models: UsageModelRow[];
}

function positiveLimit(value: unknown): number | null {
  const n = asNumber(value);
  return n != null && n > 0 ? n : null;
}

export function normalizeUsage(raw: unknown): UsagePayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const dailyUsed = pickNumber(body, "dailyUsed", "daily_used") ?? 0;
  const monthlyUsed = pickNumber(body, "monthlyUsed", "monthly_used") ?? 0;
  const dailyLimit = positiveLimit(body.dailyLimit ?? body.daily_limit);
  const monthlyLimit = positiveLimit(body.monthlyLimit ?? body.monthly_limit);
  const rawDailyRatio = pickNumber(body, "dailyRatio", "daily_ratio");
  const rawMonthlyRatio = pickNumber(body, "monthlyRatio", "monthly_ratio");
  const models: UsageModelRow[] = [];
  for (const entry of Array.isArray(body.models) ? body.models : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const model = asString(row.model).trim();
    if (!model) continue;
    models.push({
      model,
      dailyUsed: pickNumber(row, "dailyUsed", "daily_used") ?? 0,
      monthlyUsed: pickNumber(row, "monthlyUsed", "monthly_used") ?? 0,
    });
  }
  models.sort(
    (a, b) =>
      b.monthlyUsed - a.monthlyUsed ||
      b.dailyUsed - a.dailyUsed ||
      a.model.localeCompare(b.model),
  );
  return {
    date: asString(body.date),
    month: asString(body.month),
    dailyUsed,
    dailyLimit,
    monthlyUsed,
    monthlyLimit,
    dailyRatio: rawDailyRatio ?? (dailyLimit ? dailyUsed / dailyLimit : null),
    monthlyRatio: rawMonthlyRatio ?? (monthlyLimit ? monthlyUsed / monthlyLimit : null),
    models,
  };
}

export function fetchUsage(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<UsagePayload>> {
  return request(
    conn,
    "/api/usage",
    { method: "GET", signal },
    normalizeUsage,
    "用量获取",
  );
}

// ---------------------------------------------------------------------------
// F6 受控浏览器办事：持久 profile 状态与一键清除
// ---------------------------------------------------------------------------
export interface BrowserProfileStatus {
  persistent: boolean;
  profileDir: string;
  exists: boolean;
}

export function normalizeBrowserProfileStatus(raw: unknown): BrowserProfileStatus {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  return {
    persistent: body.persistent === true,
    profileDir: asString(body.profileDir).trim(),
    exists: body.exists === true,
  };
}

export function fetchBrowserProfile(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<BrowserProfileStatus>> {
  return requestWithDetail(
    conn,
    "/api/browser-profile",
    { method: "GET", signal },
    normalizeBrowserProfileStatus,
    "浏览器持久资料状态获取",
  );
}

export function clearBrowserProfile(
  conn: ConnectionInfo,
): Promise<Fetched<BrowserProfileStatus>> {
  return requestWithDetail(
    conn,
    "/api/browser-profile/clear",
    { method: "POST" },
    normalizeBrowserProfileStatus,
    "清除浏览器持久资料",
  );
}
