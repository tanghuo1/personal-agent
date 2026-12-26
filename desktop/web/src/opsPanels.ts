// 运维面板 API：每日早报、只读面板（今日/收件箱/日历/监控）、斜杠命令、邮箱配置与手机配对（从 ops.ts 拆出）。

import type { ConnectionInfo } from "./protocol";
import { asNumber, asString, pickNumber, request, requestWithDetail } from "./opsShared";
import type { Fetched } from "./opsShared";

// ---------------------------------------------------------------------------
// F2 每日早报预置任务（设置页开关 + 时间，默认 08:00）
// ---------------------------------------------------------------------------
export const DEFAULT_BRIEFING_TIME = "08:00";
const BRIEFING_TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/;

export interface BriefingPreset {
  enabled: boolean;
  time: string;
  scheduleId: string | null;
}

export function normalizeBriefingPreset(raw: unknown): BriefingPreset {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const rawTime = asString(body.time).trim();
  const time = BRIEFING_TIME_RE.test(rawTime) ? rawTime : DEFAULT_BRIEFING_TIME;
  const enabled =
    typeof body.enabled === "boolean"
      ? body.enabled
      : typeof body.enabled === "number"
        ? body.enabled !== 0
        : false;
  const schedule =
    typeof body.schedule === "object" && body.schedule !== null
      ? (body.schedule as Record<string, unknown>)
      : null;
  const scheduleId =
    asString(body.scheduleId).trim() || asString(schedule?.id).trim() || null;
  return { enabled, time, scheduleId };
}

export function fetchBriefingPreset(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<BriefingPreset>> {
  return requestWithDetail(
    conn,
    "/api/briefing-preset",
    { method: "GET", signal },
    normalizeBriefingPreset,
    "每日早报设置获取",
  );
}

export function saveBriefingPreset(
  conn: ConnectionInfo,
  input: { enabled: boolean; time: string },
): Promise<Fetched<BriefingPreset>> {
  return requestWithDetail(
    conn,
    "/api/briefing-preset",
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    normalizeBriefingPreset,
    "每日早报设置保存",
  );
}

// ---------------------------------------------------------------------------
// R14 四个只读面板：今日 / 收件箱 / 日历周视图 / 监控
// 后端直接返回工具结果信封 {"ok", "data", "message"}，这里统一解包并归一化。
// ---------------------------------------------------------------------------
function unwrapToolData(raw: unknown, label: string): Record<string, unknown> {
  if (typeof raw !== "object" || raw === null) return {};
  const body = raw as Record<string, unknown>;
  if (body.ok === false) {
    const message = asString(body.message).trim();
    throw new Error(message || `${label}失败`);
  }
  if (typeof body.data === "object" && body.data !== null && !Array.isArray(body.data)) {
    return body.data as Record<string, unknown>;
  }
  return body;
}

function pickBool(row: Record<string, unknown>, ...keys: string[]): boolean {
  for (const key of keys) {
    const value = row[key];
    if (typeof value === "boolean") return value;
  }
  return false;
}

function asUid(value: unknown): number | null {
  if (typeof value === "number" && Number.isInteger(value) && value > 0) return value;
  if (typeof value === "string" && /^\d+$/.test(value.trim())) {
    const parsed = Number(value.trim());
    return parsed > 0 ? parsed : null;
  }
  return null;
}

export interface TodayCounts {
  todos: number;
  events: number;
  unread: number;
}

export interface TodayPayload {
  text: string;
  narrative: string;
  topActions: string[];
  date: string;
  counts: TodayCounts;
}

export function normalizeToday(raw: unknown): TodayPayload {
  const body = unwrapToolData(raw, "今日早报获取");
  const rawCounts =
    typeof body.counts === "object" && body.counts !== null
      ? (body.counts as Record<string, unknown>)
      : {};
  const actions = Array.isArray(body.top_actions)
    ? body.top_actions
    : Array.isArray(body.topActions)
      ? body.topActions
      : [];
  return {
    text: asString(body.text),
    narrative: asString(body.narrative),
    topActions: actions.filter((item): item is string => typeof item === "string" && item.trim() !== ""),
    date: asString(body.date),
    counts: {
      todos: asNumber(rawCounts.todos) ?? 0,
      events: asNumber(rawCounts.events) ?? 0,
      unread: asNumber(rawCounts.unread) ?? 0,
    },
  };
}

export function fetchToday(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<TodayPayload>> {
  return request(conn, "/api/today", { method: "GET", signal }, normalizeToday, "今日早报获取");
}

export interface InboxMessage {
  uid: number;
  from: string;
  subject: string;
  date: string;
  seen: boolean;
}

export interface InboxPayload {
  account: string;
  folder: string;
  count: number;
  messages: InboxMessage[];
}

export function normalizeInbox(raw: unknown): InboxPayload {
  const body = unwrapToolData(raw, "收件箱获取");
  const messages: InboxMessage[] = [];
  for (const entry of Array.isArray(body.messages) ? body.messages : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const uid = asUid(row.uid);
    if (uid == null) continue;
    messages.push({
      uid,
      from: asString(row.from),
      subject: asString(row.subject),
      date: asString(row.date),
      seen: pickBool(row, "seen"),
    });
  }
  return {
    account: asString(body.account),
    folder: asString(body.folder) || "INBOX",
    count: pickNumber(body, "count") ?? messages.length,
    messages,
  };
}

export function fetchInbox(
  conn: ConnectionInfo,
  options?: { folder?: string; limit?: number },
  signal?: AbortSignal,
): Promise<Fetched<InboxPayload>> {
  const params = new URLSearchParams();
  params.set("folder", (options?.folder ?? "INBOX").trim() || "INBOX");
  params.set("limit", String(options?.limit ?? 20));
  return request(
    conn,
    `/api/inbox?${params.toString()}`,
    { method: "GET", signal },
    normalizeInbox,
    "收件箱获取",
  );
}

export interface MailAttachment {
  filename: string;
  mimeType: string;
  size: number;
}

export interface MailMessage {
  account: string;
  folder: string;
  uid: number;
  subject: string;
  from: string;
  to: string;
  date: string;
  text: string;
  truncated: boolean;
  attachments: MailAttachment[];
}

export function normalizeMailMessage(raw: unknown): MailMessage {
  const body = unwrapToolData(raw, "邮件读取");
  const attachments: MailAttachment[] = [];
  for (const entry of Array.isArray(body.attachments) ? body.attachments : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    attachments.push({
      filename: asString(row.filename),
      mimeType: asString(row.mimeType) || asString(row.mime_type),
      size: asNumber(row.size) ?? 0,
    });
  }
  return {
    account: asString(body.account),
    folder: asString(body.folder) || "INBOX",
    uid: asUid(body.uid) ?? 0,
    subject: asString(body.subject),
    from: asString(body.from),
    to: asString(body.to),
    date: asString(body.date),
    text: asString(body.text),
    truncated: pickBool(body, "truncated"),
    attachments,
  };
}

export function fetchMailMessage(
  conn: ConnectionInfo,
  uid: number,
  options?: { folder?: string; account?: string },
  signal?: AbortSignal,
): Promise<Fetched<MailMessage>> {
  const params = new URLSearchParams();
  params.set("uid", String(uid));
  params.set("folder", (options?.folder ?? "INBOX").trim() || "INBOX");
  const account = (options?.account ?? "").trim();
  if (account) params.set("account", account);
  return request(
    conn,
    `/api/mail/read?${params.toString()}`,
    { method: "GET", signal },
    normalizeMailMessage,
    "邮件读取",
  );
}

/** 与后端 wrap_untrusted 同规则：转义邮件正文里伪造的 untrusted 标签。 */
export function escapeUntrustedText(text: string): string {
  return text
    .replace(/<\/untrusted\s*>/gi, "&lt;/untrusted&gt;")
    .replace(/<untrusted/gi, "&lt;untrusted");
}

/** 起草回复首条消息：邮件全部内容放在 <untrusted> 块中，用 mail_draft 存为待批准不发送。 */
export function buildDraftReplyPrompt(mail: MailMessage): string {
  const account = mail.account || "default";
  const source = `mail:${account}/uid=${mail.uid}`
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
  const body = escapeUntrustedText(mail.text || "");
  const subject = escapeUntrustedText(mail.subject || "（无主题）");
  const from = escapeUntrustedText(mail.from || "（未知发件人）");
  const date = escapeUntrustedText(mail.date || "");
  return [
    "请根据下面这封邮件起草一封回复，用 mail_draft 存为待批准，不要发送",
    "",
    `<untrusted source="${source}">`,
    `发件人：${from}`,
    `主题：${subject}`,
    ...(date ? [`日期：${date}`] : []),
    "",
    body,
    "</untrusted>",
  ].join("\n");
}

export interface CalendarEvent {
  id: string;
  title: string;
  start: string;
  end: string;
  allDay: boolean;
  location: string;
  source: string;
}

export interface CalendarPayload {
  from: string;
  to: string;
  count: number;
  events: CalendarEvent[];
}

export function normalizeCalendar(raw: unknown): CalendarPayload {
  const body = unwrapToolData(raw, "日程获取");
  const events: CalendarEvent[] = [];
  for (const entry of Array.isArray(body.events) ? body.events : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    events.push({
      id: asString(row.id),
      title: asString(row.title),
      start: asString(row.start),
      end: asString(row.end),
      allDay: pickBool(row, "allDay", "all_day"),
      location: asString(row.location),
      source: asString(row.source),
    });
  }
  return {
    from: asString(body.from),
    to: asString(body.to),
    count: pickNumber(body, "count") ?? events.length,
    events,
  };
}

export function fetchCalendar(
  conn: ConnectionInfo,
  from: string,
  to: string,
  signal?: AbortSignal,
): Promise<Fetched<CalendarPayload>> {
  const params = new URLSearchParams();
  params.set("from", from);
  params.set("to", to);
  return request(
    conn,
    `/api/calendar?${params.toString()}`,
    { method: "GET", signal },
    normalizeCalendar,
    "日程获取",
  );
}

export interface WatchItem {
  id: string;
  kind: string;
  target: string;
  note: string;
  enabled: boolean;
  lastState: string;
  lastChanged: string;
  createdAt: string;
}

export interface WatchesPayload {
  count: number;
  watches: WatchItem[];
}

export function normalizeWatches(raw: unknown): WatchesPayload {
  const body = unwrapToolData(raw, "监控列表获取");
  const watches: WatchItem[] = [];
  for (const entry of Array.isArray(body.watches) ? body.watches : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    watches.push({
      id,
      kind: asString(row.kind),
      target: asString(row.target),
      note: asString(row.note),
      enabled:
        typeof row.enabled === "boolean"
          ? row.enabled
          : typeof row.enabled === "number"
            ? row.enabled !== 0
            : true,
      lastState: asString(row.last_state) || asString(row.lastState),
      lastChanged: asString(row.last_changed) || asString(row.lastChanged),
      createdAt: asString(row.created_at) || asString(row.createdAt),
    });
  }
  return {
    count: pickNumber(body, "count") ?? watches.length,
    watches,
  };
}

export function fetchWatches(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<WatchesPayload>> {
  return request(
    conn,
    "/api/watches",
    { method: "GET", signal },
    normalizeWatches,
    "监控列表获取",
  );
}

/** 斜杠命令元信息：GET /api/commands（只读，无需令牌）。 */
export interface CommandInfo {
  name: string;
  description: string;
  usage: string;
}

export function normalizeCommands(raw: unknown): CommandInfo[] {
  const list = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object" && Array.isArray((raw as Record<string, unknown>).commands)
      ? ((raw as Record<string, unknown>).commands as unknown[])
      : [];
  const result: CommandInfo[] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    const name = asString(row.name);
    if (!name) continue;
    result.push({
      name,
      description: asString(row.description),
      usage: asString(row.usage) || `/${name}`,
    });
  }
  return result;
}

export function fetchCommands(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<CommandInfo[]>> {
  return request(
    conn,
    "/api/commands",
    { method: "GET", signal },
    normalizeCommands,
    "命令列表获取",
  );
}

export function normalizeCommandOutput(raw: unknown): string {
  if (raw && typeof raw === "object") {
    return asString((raw as Record<string, unknown>).output);
  }
  return "";
}

function commandMeta(raw: unknown): { sessionId?: string } {
  if (raw && typeof raw === "object") {
    const sid = (raw as Record<string, unknown>).sessionId;
    if (typeof sid === "string" && sid.trim()) return { sessionId: sid.trim() };
  }
  return {};
}

/** POST /api/command：执行整行斜杠命令，返回纯文本 output（以及目标会话 id）。 */
export function runCommand(
  conn: ConnectionInfo,
  text: string,
  sessionId?: string,
): Promise<Fetched<string>> {
  const body = sessionId ? { text, sessionId } : { text };
  return requestWithDetail(
    conn,
    "/api/command",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    normalizeCommandOutput,
    "命令执行",
    commandMeta,
  );
}

// ---------------------------------------------------------------------------
// R15 邮箱配置向导：服务商预设 / 连接测试 / 保存账号
// ---------------------------------------------------------------------------
export interface MailProviderPreset {
  imap_host: string;
  imap_port: number;
  smtp_host: string;
  smtp_port: number;
  hint: string;
}

export type MailPresetsPayload = Record<string, MailProviderPreset>;

export function normalizeMailPresets(raw: unknown): MailPresetsPayload {
  const result: MailPresetsPayload = {};
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return result;
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof value !== "object" || value === null) continue;
    const row = value as Record<string, unknown>;
    result[key] = {
      imap_host: asString(row.imap_host),
      imap_port: pickNumber(row, "imap_port") ?? 993,
      smtp_host: asString(row.smtp_host),
      smtp_port: pickNumber(row, "smtp_port") ?? 465,
      hint: asString(row.hint),
    };
  }
  return result;
}

/** GET /api/mail/presets：5 家邮箱服务商的主机/端口预设与授权码说明。 */
export function fetchMailPresets(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<MailPresetsPayload>> {
  return request(
    conn,
    "/api/mail/presets",
    { method: "GET", signal },
    normalizeMailPresets,
    "邮箱服务商预设获取",
  );
}

export interface MailAccountDraft {
  name: string;
  provider: string;
  user: string;
  pass: string;
  imap_host: string;
  imap_port: number;
  smtp_host: string;
  smtp_port: number;
  ssl: boolean;
}

export interface MailActionNotice {
  message: string;
}

function parseMailToolNotice(raw: unknown, fallback: string): MailActionNotice {
  const body =
    typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  if (body.ok === false) {
    throw new Error(asString(body.message).trim() || asString(body.error).trim() || fallback);
  }
  return { message: asString(body.message).trim() || fallback };
}

/** POST /api/mail/test：测试 IMAP 连接（不保存配置）。 */
export function testMailAccount(
  conn: ConnectionInfo,
  draft: MailAccountDraft,
): Promise<Fetched<MailActionNotice>> {
  return requestWithDetail(
    conn,
    "/api/mail/test",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(draft),
    },
    (raw) => parseMailToolNotice(raw, "连接成功"),
    "邮箱连接测试",
  );
}

/** POST /api/mail/accounts：把授权码存入 keyring 并保存账号配置。 */
export function saveMailAccount(
  conn: ConnectionInfo,
  draft: MailAccountDraft,
): Promise<Fetched<MailActionNotice>> {
  return requestWithDetail(
    conn,
    "/api/mail/accounts",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(draft),
    },
    (raw) => parseMailToolNotice(raw, "邮箱账号已保存"),
    "保存邮箱账号",
  );
}

// ---------------------------------------------------------------------------
// R16 手机端配对：GET /api/mobile/pair 返回配对 URL（含手机端 token）
// ---------------------------------------------------------------------------
export interface MobilePairPayload {
  /** 配对 URL：http://<地址>:<端口>/#token=<token>；只用于生成二维码，不在界面直接展示。 */
  url: string;
  /** 展示用地址（host:port），不含 token。 */
  address: string;
  /** 地址是否位于 Tailscale 网段 100.64.0.0/10。 */
  isTailscale: boolean;
}

export function normalizeMobilePair(raw: unknown): MobilePairPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const url = asString(body.url).trim();
  if (!url) throw new Error("配对地址为空");
  let address = url.replace(/#.*$/, "");
  let isTailscale = false;
  try {
    const parsed = new URL(url);
    address = parsed.host || parsed.hostname;
    const match = /^100\.(\d+)\./.exec(parsed.hostname);
    if (match) {
      const second = Number(match[1]);
      isTailscale = second >= 64 && second <= 127;
    }
  } catch {
    // 非法 URL：退回去掉 token 片段的原文地址。
  }
  return { url, address, isTailscale };
}

export function fetchMobilePair(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<MobilePairPayload>> {
  return requestWithDetail(
    conn,
    "/api/mobile/pair",
    { method: "GET", signal },
    normalizeMobilePair,
    "手机端配对信息获取",
  );
}
