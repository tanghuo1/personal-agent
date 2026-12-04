// 运维面板 API：GET /api/tasks、/api/mcp、POST /api/mcp/reload、GET /api/logs。
// 全部带 X-PA-Token；失败只回中文说明（不抛），面板据此做非阻塞提示。
// 形状以 P3-3 契约为准（camelCase）；同时容忍 snake_case，便于旧 daemon 联调。

import { httpOrigin, type ConnectionInfo } from "./protocol";

export const TASKS_POLL_MS = 2_000;
export const LOG_LINES = 200;

export type LogName = "agent" | "shell";

export const LOG_NAMES: LogName[] = ["agent", "shell"];

export const LOG_LABELS: Record<LogName, string> = {
  agent: "agent 日志",
  shell: "shell 日志",
};

export interface TaskItem {
  id: string;
  command: string;
  status: string;
  startedAt: number | null;
  endedAt: number | null;
  durationS: number | null;
  exitCode: number | null;
  error: string;
  output: string;
}

export interface TasksPayload {
  tasks: TaskItem[];
  active: number;
}

export interface McpServerInfo {
  name: string;
  status: string;
  error: string;
  tools: string[];
  prompts: string[];
  promptCount: number;
}

export interface McpStatus {
  enabled: boolean;
  servers: McpServerInfo[];
  toolCount: number;
  promptCount: number;
  errors: string[];
}

export interface LogsPayload {
  name: LogName;
  path: string;
  lines: string[];
}

/** 日志级别：与 agent/logging_setup.py 的 LOG_FORMAT 对齐。 */
export type LogLevel = "DEBUG" | "INFO" | "WARNING" | "ERROR" | "CRITICAL";

/** 面板筛选项；ERROR 同时覆盖 CRITICAL（文件里可能出现的最高级别）。 */
export type LogLevelFilter = "all" | "DEBUG" | "INFO" | "WARNING" | "ERROR";

/** 一行日志的结构化视图；解析失败时 level 为空、message 为整行原文。 */
export interface LogEntry {
  raw: string;
  at: string;
  level: LogLevel | "";
  logger: string;
  message: string;
}

/** 请求结果：成功给 data，失败给中文 error；aborted 表示被后一次请求取代。 */
export interface Fetched<T> {
  data?: T;
  error?: string;
  aborted?: boolean;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function asStringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

function pickNumber(row: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const n = asNumber(row[key]);
    if (n != null) return n;
  }
  return null;
}

/** 任务列表归一化：字段缺失时退默认值，畸形条目丢弃。 */
export function normalizeTasks(raw: unknown): TasksPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const list = Array.isArray(body.tasks) ? body.tasks : [];
  const tasks: TaskItem[] = [];
  for (const entry of list) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    tasks.push({
      id,
      command: asString(row.command),
      status: asString(row.status) || "unknown",
      startedAt: pickNumber(row, "startedAt", "started_at"),
      endedAt: pickNumber(row, "endedAt", "ended_at"),
      durationS: pickNumber(row, "durationS", "duration_s"),
      exitCode: pickNumber(row, "exitCode", "exit_code"),
      error: asString(row.error),
      output: asString(row.output),
    });
  }
  const active = asNumber(body.active);
  return {
    tasks,
    active: active ?? tasks.filter((t) => t.status === "running" || t.status === "queued").length,
  };
}

/** MCP 状态归一化：promptCount 缺失时按 prompts 长度推算。 */
export function normalizeMcp(raw: unknown): McpStatus {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const rawServers = Array.isArray(body.servers) ? body.servers : [];
  const servers: McpServerInfo[] = [];
  for (const entry of rawServers) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const name = asString(row.name).trim();
    if (!name) continue;
    const tools = asStringArray(row.tools);
    const prompts = asStringArray(row.prompts);
    servers.push({
      name,
      status: asString(row.status) || "offline",
      error: asString(row.error),
      tools,
      prompts,
      promptCount: pickNumber(row, "promptCount", "prompt_count") ?? prompts.length,
    });
  }
  return {
    enabled: body.enabled === true,
    servers,
    toolCount:
      pickNumber(body, "toolCount", "tool_count") ??
      servers.reduce((sum, s) => sum + s.tools.length, 0),
    promptCount:
      pickNumber(body, "promptCount", "prompt_count") ??
      servers.reduce((sum, s) => sum + s.promptCount, 0),
    errors: asStringArray(body.errors),
  };
}

/** 日志归一化：name 只认 agent/shell，lines 仅保留字符串行。 */
export function normalizeLogs(raw: unknown, fallbackName: LogName): LogsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const name = body.name === "shell" ? "shell" : body.name === "agent" ? "agent" : fallbackName;
  return {
    name,
    path: asString(body.path),
    lines: asStringArray(body.lines),
  };
}

// 与后端 LOG_FORMAT 对齐：``2026-12-04 09:07:29 | INFO | agent.llm | 消息``。
// message 允许包含 "|"；logger 取到下一个分隔符为止。
const LOG_LINE_PATTERN =
  /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\s*\|\s*(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\s*\|\s*([^|]*?)\s*\|\s?([\s\S]*)$/;

/** 单行解析：不匹配时保留整行原文，避免结构化视图吞掉 traceback 等非标准行。 */
export function parseLogLine(raw: string): LogEntry {
  const text = raw.replace(/\r+$/, "");
  const match = LOG_LINE_PATTERN.exec(text);
  if (!match) return { raw, at: "", level: "", logger: "", message: raw };
  const [, date, time, level, logger, message] = match;
  return {
    raw,
    at: `${date} ${time}`,
    level: level === "WARN" ? "WARNING" : (level as LogLevel),
    logger: logger.trim(),
    message,
  };
}

export function parseLogLines(lines: string[]): LogEntry[] {
  return lines.map(parseLogLine);
}

/** 级别筛选：all 原样返回；ERROR 也包含 CRITICAL。 */
export function filterLogEntries(entries: LogEntry[], level: LogLevelFilter): LogEntry[] {
  if (level === "all") return entries;
  return entries.filter((entry) => entry.level === level || (level === "ERROR" && entry.level === "CRITICAL"));
}

function failure(status: number, hint?: Record<number, string>): string {
  if (status === 401) return "令牌无效（401）";
  return hint?.[status] ?? `HTTP ${status}`;
}

/** 通用 JSON GET/POST：非 2xx 与网络错误都转成中文 error。 */
async function request<T>(
  conn: ConnectionInfo,
  path: string,
  init: RequestInit,
  parse: (raw: unknown) => T,
  label: string,
  hints?: Record<number, string>,
): Promise<Fetched<T>> {
  try {
    const response = await fetch(`${httpOrigin(conn.wsUrl)}${path}`, {
      ...init,
      headers: { "X-PA-Token": conn.token, ...(init.headers ?? {}) },
    });
    if (!response.ok) {
      return { error: `${label}失败（${failure(response.status, hints)}）` };
    }
    let raw: unknown = {};
    try {
      raw = await response.json();
    } catch {
      // 空响应体（如 204）按空对象处理，由 parse 兜底。
    }
    return { data: parse(raw) };
  } catch (err) {
    if (init.signal?.aborted) return { aborted: true };
    const detail = err instanceof Error ? err.message : String(err);
    return { error: `${label}失败（${detail}）` };
  }
}

export function fetchTasks(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<TasksPayload>> {
  return request(
    conn,
    "/api/tasks",
    { method: "GET", signal },
    normalizeTasks,
    "任务列表获取",
  );
}

export function fetchMcp(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<McpStatus>> {
  return request(conn, "/api/mcp", { method: "GET", signal }, normalizeMcp, "MCP 状态获取");
}

/** POST /api/mcp/reload：daemon 重连所有 server 后返回同一份状态。 */
export function reloadMcp(conn: ConnectionInfo): Promise<Fetched<McpStatus>> {
  return request(conn, "/api/mcp/reload", { method: "POST" }, normalizeMcp, "MCP 重载");
}

export function fetchLogs(
  conn: ConnectionInfo,
  name: LogName,
  signal?: AbortSignal,
): Promise<Fetched<LogsPayload>> {
  const query = `?name=${encodeURIComponent(name)}&lines=${LOG_LINES}`;
  return request(
    conn,
    `/api/logs${query}`,
    { method: "GET", signal },
    (raw) => normalizeLogs(raw, name),
    "日志读取",
    { 400: "日志类型无效", 404: "日志文件不存在" },
  );
}
