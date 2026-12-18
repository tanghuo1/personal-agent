// 运维面板 API 请求：任务 / MCP / 日志 / 工具 / 记忆 / 规则 / 检查点 / 诊断 / 通知 / 定时任务（从 ops.ts 拆出）。

import type { ConnectionInfo } from "./protocol";
import { LOG_LINES, normalizeCheckpoint, normalizeCheckpoints, normalizeDiagnostics, normalizeLogs, normalizeMcp, normalizeMcpServerEntry, normalizeMcpServerTest, normalizeMcpServers, normalizeMemory, normalizeMemoryFact, normalizePreferences, normalizeRuleProposals, normalizeRules, normalizeRuns, normalizeSkillInstallPreview, normalizeTasks, normalizeTools } from "./opsNormalize";
import type { Checkpoint, CheckpointsPayload, DiagnosticsPayload, LogName, LogsPayload, McpServerEntry, McpServerInput, McpServerTestResult, McpServersPayload, McpStatus, MemoryFact, MemoryPayload, MemoryPreferences, PreferencesPatch, RestoreCheckpointResult, RuleProposalsPayload, RulesPayload, RunsPayload, SkillInstallPreview, SkillInstallResult, SkillRemoveResult, TasksPayload, ToolsPayload } from "./opsNormalize";
import { asNumber, asString, pickNumber, request, requestWithDetail } from "./opsShared";
import type { Fetched } from "./opsShared";

export function fetchTasks(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<TasksPayload>> {
  return request(
    conn,
    "/api/tasks",
    { method: "GET", signal },
    normalizeTasks,
    "任务列表获取",
  );
}

/** GET /api/runs?sessionId=...：任务页签的运行记录（最新在前）。 */
export function fetchRuns(
  conn: ConnectionInfo,
  sessionId: string,
  signal?: AbortSignal,
): Promise<Fetched<RunsPayload>> {
  const query = `?sessionId=${encodeURIComponent(sessionId)}`;
  return request(
    conn,
    `/api/runs${query}`,
    { method: "GET", signal },
    normalizeRuns,
    "运行记录获取",
    { 400: "会话 id 无效", 404: "会话不存在" },
  );
}

export function fetchMcp(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<McpStatus>> {
  return request(conn, "/api/mcp", { method: "GET", signal }, normalizeMcp, "MCP 状态获取");
}

/** POST /api/mcp/reload：daemon 重连所有 server 后返回同一份状态。 */
export function reloadMcp(conn: ConnectionInfo): Promise<Fetched<McpStatus>> {
  return request(conn, "/api/mcp/reload", { method: "POST" }, normalizeMcp, "MCP 重载");
}

/** P4-4：GET /api/mcp/servers：mcp.json 中的 server 声明。 */
export function fetchMcpServers(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<McpServersPayload>> {
  return requestWithDetail(
    conn,
    "/api/mcp/servers",
    { method: "GET", signal },
    normalizeMcpServers,
    "MCP server 列表获取",
  );
}

export function createMcpServer(
  conn: ConnectionInfo,
  input: McpServerInput,
): Promise<Fetched<McpServerEntry>> {
  return requestWithDetail(
    conn,
    "/api/mcp/servers",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    (raw) => normalizeMcpServerEntry((raw as Record<string, unknown> | null)?.server),
    "MCP server 添加",
  );
}

export function updateMcpServer(
  conn: ConnectionInfo,
  name: string,
  input: McpServerInput,
): Promise<Fetched<McpServerEntry>> {
  return requestWithDetail(
    conn,
    `/api/mcp/servers/${encodeURIComponent(name)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    (raw) => normalizeMcpServerEntry((raw as Record<string, unknown> | null)?.server),
    "MCP server 更新",
  );
}

export function deleteMcpServer(
  conn: ConnectionInfo,
  name: string,
): Promise<Fetched<{ deleted: string }>> {
  return requestWithDetail(
    conn,
    `/api/mcp/servers/${encodeURIComponent(name)}`,
    { method: "DELETE" },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { deleted: asString(body.deleted) || name };
    },
    "MCP server 删除",
  );
}

/** POST /api/mcp/servers/{name}/test：只连这一个 server，返回 online/degraded。 */
export function testMcpServer(
  conn: ConnectionInfo,
  name: string,
): Promise<Fetched<McpServerTestResult>> {
  return requestWithDetail(
    conn,
    `/api/mcp/servers/${encodeURIComponent(name)}/test`,
    { method: "POST" },
    normalizeMcpServerTest,
    "MCP 连接测试",
  );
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

export function fetchTools(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<ToolsPayload>> {
  return request(conn, "/api/tools", { method: "GET", signal }, normalizeTools, "工具清单获取");
}

/** F4：POST /api/skills/install：技能安装预览（只读，不落盘）。 */
export function previewSkillInstall(
  conn: ConnectionInfo,
  source: string,
  signal?: AbortSignal,
): Promise<Fetched<SkillInstallPreview>> {
  return requestWithDetail(
    conn,
    "/api/skills/install",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source }),
      signal,
    },
    normalizeSkillInstallPreview,
    "技能安装预览",
  );
}

/** F4：POST /api/skills/install/confirm：用户确认后写入用户技能目录。 */
export function confirmSkillInstall(
  conn: ConnectionInfo,
  token: string,
  signal?: AbortSignal,
): Promise<Fetched<SkillInstallResult>> {
  return requestWithDetail(
    conn,
    "/api/skills/install/confirm",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
      signal,
    },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return {
        ok: body.ok !== false,
        name: asString(body.name),
        path: asString(body.path),
        overwritten: body.overwritten === true,
      };
    },
    "技能安装",
  );
}

/** F4：POST /api/skills/remove：移除用户目录下已安装的技能。 */
export function removeSkill(
  conn: ConnectionInfo,
  name: string,
  signal?: AbortSignal,
): Promise<Fetched<SkillRemoveResult>> {
  return requestWithDetail(
    conn,
    "/api/skills/remove",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
      signal,
    },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { ok: body.ok !== false, name: asString(body.removed) || name };
    },
    "移除技能",
  );
}

/** F3：query 非空时以 ``?q=`` 走 daemon 的混合检索过滤。 */
export function fetchMemory(
  conn: ConnectionInfo,
  signal?: AbortSignal,
  query?: string,
): Promise<Fetched<MemoryPayload>> {
  const q = (query ?? "").trim();
  const path = q ? `/api/memory?q=${encodeURIComponent(q)}` : "/api/memory";
  return request(conn, path, { method: "GET", signal }, normalizeMemory, "记忆获取");
}

/** F5：GET /api/rule-proposals：列出待确认规则。 */
export function fetchRuleProposals(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<RuleProposalsPayload>> {
  return request(
    conn,
    "/api/rule-proposals",
    { method: "GET", signal },
    normalizeRuleProposals,
    "待确认规则获取",
  );
}

/** F5：POST /api/rule-proposals/{id}/save：用户确认后写入规则文件。 */
export function saveRuleProposal(
  conn: ConnectionInfo,
  proposalId: string,
  signal?: AbortSignal,
): Promise<Fetched<{ ok: boolean; id: string; path: string; rule: string }>> {
  return request(
    conn,
    `/api/rule-proposals/${encodeURIComponent(proposalId)}/save`,
    { method: "POST", signal },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      const proposal =
        typeof body.proposal === "object" && body.proposal !== null
          ? (body.proposal as Record<string, unknown>)
          : {};
      return {
        ok: body.ok !== false,
        id: asString(proposal.id) || proposalId,
        path: asString(proposal.path),
        rule: asString(proposal.rule),
      };
    },
    "规则保存",
    { 404: "待确认规则不存在" },
  );
}

/** F5：POST /api/rule-proposals/{id}/dismiss：忽略一条待确认规则。 */
export function dismissRuleProposal(
  conn: ConnectionInfo,
  proposalId: string,
  signal?: AbortSignal,
): Promise<Fetched<{ ok: boolean; id: string }>> {
  return request(
    conn,
    `/api/rule-proposals/${encodeURIComponent(proposalId)}/dismiss`,
    { method: "POST", signal },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { ok: body.ok !== false, id: asString(body.dismissed) || proposalId };
    },
    "规则忽略",
    { 404: "待确认规则不存在" },
  );
}

/** M13：POST /api/memory/{id}/confirm：确认推断事实（inferred 置 False）。 */
export function confirmMemoryFact(
  conn: ConnectionInfo,
  factId: string,
  signal?: AbortSignal,
): Promise<Fetched<{ ok: boolean; fact: MemoryFact | null }>> {
  return request(
    conn,
    `/api/memory/${encodeURIComponent(factId)}/confirm`,
    { method: "POST", signal },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { ok: body.ok !== false, fact: normalizeMemoryFact(body.fact) };
    },
    "事实确认",
    { 404: "事实不存在" },
  );
}

/** M13：DELETE /api/memory/{id}：删除指定事实。 */
export function deleteMemoryFact(
  conn: ConnectionInfo,
  factId: string,
  signal?: AbortSignal,
): Promise<Fetched<{ deleted: string }>> {
  return request(
    conn,
    `/api/memory/${encodeURIComponent(factId)}`,
    { method: "DELETE", signal },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { deleted: asString(body.deleted) || factId };
    },
    "事实删除",
    { 404: "事实不存在" },
  );
}

function checkpointPath(sessionId: string, suffix = ""): string {
  return `/api/sessions/${encodeURIComponent(sessionId)}/checkpoints${suffix}`;
}

/** GET /api/sessions/{id}/checkpoints：返回该会话的全部检查点。 */
export function fetchCheckpoints(
  conn: ConnectionInfo,
  sessionId: string,
  signal?: AbortSignal,
): Promise<Fetched<CheckpointsPayload>> {
  return request(
    conn,
    checkpointPath(sessionId),
    { method: "GET", signal },
    normalizeCheckpoints,
    "检查点获取",
    { 404: "会话不存在" },
  );
}

/** POST /api/sessions/{id}/checkpoints：创建后返回单个检查点。 */
export function createCheckpoint(
  conn: ConnectionInfo,
  sessionId: string,
  label: string,
  signal?: AbortSignal,
): Promise<Fetched<Checkpoint>> {
  return request(
    conn,
    checkpointPath(sessionId),
    {
      method: "POST",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label }),
    },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      const checkpoint = normalizeCheckpoint(body.checkpoint);
      if (!checkpoint) throw new Error("响应缺少 checkpoint");
      return checkpoint;
    },
    "检查点创建",
    { 400: "标签无效", 404: "会话不存在" },
  );
}

/** POST /api/sessions/{id}/checkpoints/{cid}/restore：恢复会话状态。 */
export function restoreCheckpoint(
  conn: ConnectionInfo,
  sessionId: string,
  checkpointId: string,
  signal?: AbortSignal,
): Promise<Fetched<RestoreCheckpointResult>> {
  return request(
    conn,
    checkpointPath(sessionId, `/${encodeURIComponent(checkpointId)}/restore`),
    { method: "POST", signal },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return { restored: body.restored === true };
    },
    "检查点恢复",
    { 404: "检查点不存在" },
  );
}

/** PATCH /api/preferences：部分更新偏好，返回 daemon 合并后的偏好（{preferences:{...}}）。 */
export function savePreferences(
  conn: ConnectionInfo,
  patch: PreferencesPatch,
  signal?: AbortSignal,
): Promise<Fetched<MemoryPreferences>> {
  return request(
    conn,
    "/api/preferences",
    {
      method: "PATCH",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    },
    (raw) => {
      const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
      return normalizePreferences(body.preferences);
    },
    "偏好保存",
    { 400: "偏好值无效" },
  );
}

export function fetchRules(conn: ConnectionInfo, signal?: AbortSignal): Promise<Fetched<RulesPayload>> {
  return request(
    conn,
    "/api/project-rules",
    { method: "GET", signal },
    normalizeRules,
    "项目规则获取",
  );
}

/** GET /api/diagnostics：只读健康检查，不触发任何修复动作。 */
export function fetchDiagnostics(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<DiagnosticsPayload>> {
  return request(
    conn,
    "/api/diagnostics",
    { method: "GET", signal },
    normalizeDiagnostics,
    "诊断获取",
    { 404: "诊断接口不可用" },
  );
}

/** R12 通知中心：GET /api/notifications。 */
export interface NotificationItem {
  id: string;
  createdAt: number;
  title: string;
  body: string;
  source: string;
  sessionId: string | null;
  read: boolean;
  /** F12：通知上的操作按钮文案（如「撤回」）；无操作时为空串。 */
  actionLabel?: string;
  /** F12：操作对应的引用（延迟发信队列 id）。 */
  actionRef?: string | null;
}

export interface NotificationsPayload {
  notifications: NotificationItem[];
  unreadCount: number;
}

export function normalizeNotifications(raw: unknown): NotificationsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(body.notifications)
      ? body.notifications
      : [];
  const notifications: NotificationItem[] = [];
  for (const entry of list) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    const rawSession =
      typeof row.sessionId === "string"
        ? row.sessionId
        : typeof row.session_id === "string"
          ? row.session_id
          : "";
    const rawActionRef = row.actionRef ?? row.action_ref;
    const item: NotificationItem = {
      id,
      createdAt: pickNumber(row, "createdAt", "created_at") ?? 0,
      title: asString(row.title),
      body: asString(row.body),
      source: asString(row.source),
      sessionId: rawSession.trim() ? rawSession : null,
      read: Boolean(row.read),
    };
    const actionLabel = asString(row.actionLabel ?? row.action_label).trim();
    const actionRef =
      typeof rawActionRef === "string" && rawActionRef.trim() ? rawActionRef.trim() : null;
    if (actionLabel) item.actionLabel = actionLabel;
    if (actionRef) item.actionRef = actionRef;
    notifications.push(item);
  }
  const unread = asNumber(body.unreadCount ?? body.unread_count);
  return {
    notifications,
    unreadCount: unread ?? notifications.filter((item) => !item.read).length,
  };
}

/** 默认轮询间隔（毫秒）。 */
export const NOTIFICATIONS_POLL_MS = 30_000;

export function fetchNotifications(
  conn: ConnectionInfo,
  options?: { unread?: boolean; limit?: number },
  signal?: AbortSignal,
): Promise<Fetched<NotificationsPayload>> {
  const params = new URLSearchParams();
  if (options?.unread) params.set("unread", "1");
  params.set("limit", String(options?.limit ?? 50));
  return request(
    conn,
    `/api/notifications?${params.toString()}`,
    { method: "GET", signal },
    normalizeNotifications,
    "通知列表获取",
  );
}

export function markNotificationRead(
  conn: ConnectionInfo,
  notificationId: string,
): Promise<Fetched<string>> {
  return request(
    conn,
    `/api/notifications/${encodeURIComponent(notificationId)}/read`,
    { method: "POST" },
    (raw) => {
      if (raw && typeof raw === "object") {
        return asString((raw as Record<string, unknown>).id) || notificationId;
      }
      return notificationId;
    },
    "标记通知已读",
  );
}

export function markAllNotificationsRead(conn: ConnectionInfo): Promise<Fetched<number>> {
  return request(
    conn,
    "/api/notifications/read-all",
    { method: "POST" },
    (raw) => {
      if (raw && typeof raw === "object") {
        const updated = asNumber((raw as Record<string, unknown>).updated);
        if (updated != null) return updated;
      }
      return 0;
    },
    "全部标为已读",
  );
}

/** R13 定时任务：GET /api/schedules 的条目（含名字与最近一次结果）。 */
export interface ScheduleItem {
  id: string;
  sessionId: string;
  name: string;
  prompt: string;
  cron: string;
  /** R18：user=用户创建；agent=助手经 schedule_create 创建。 */
  createdBy: "user" | "agent";
  enabled: boolean;
  createdAt: number;
  lastRunAt: number | null;
  nextRunAt: number | null;
  /** 最近一次结果摘要（来自 R12 通知），无记录时为 null。 */
  lastResult: string | null;
  lastResultAt: number | null;
}

export interface SchedulesPayload {
  schedules: ScheduleItem[];
}

export function normalizeSchedules(raw: unknown): SchedulesPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(body.schedules)
      ? body.schedules
      : [];
  const schedules: ScheduleItem[] = [];
  for (const entry of list) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    const resultText = asString(row.lastResult ?? row.last_result).trim();
    const createdBy =
      asString(row.createdBy ?? row.created_by).trim().toLowerCase() === "agent"
        ? "agent"
        : "user";
    const enabled =
      typeof row.enabled === "boolean"
        ? row.enabled
        : typeof row.enabled === "number"
          ? row.enabled !== 0
          : true;
    schedules.push({
      id,
      sessionId: asString(row.sessionId) || asString(row.session_id),
      name: asString(row.name),
      prompt: asString(row.prompt),
      cron: asString(row.cron),
      createdBy,
      enabled,
      createdAt: pickNumber(row, "createdAt", "created_at") ?? 0,
      lastRunAt: pickNumber(row, "lastRunAt", "last_run_at"),
      nextRunAt: pickNumber(row, "nextRunAt", "next_run_at"),
      lastResult: resultText ? resultText : null,
      lastResultAt: pickNumber(row, "lastResultAt", "last_result_at"),
    });
  }
  return { schedules };
}

export function fetchSchedules(
  conn: ConnectionInfo,
  signal?: AbortSignal,
): Promise<Fetched<SchedulesPayload>> {
  return request(
    conn,
    "/api/schedules",
    { method: "GET", signal },
    normalizeSchedules,
    "定时任务获取",
  );
}

export function deleteSchedule(
  conn: ConnectionInfo,
  scheduleId: string,
): Promise<Fetched<string>> {
  return requestWithDetail(
    conn,
    `/api/schedules/${encodeURIComponent(scheduleId)}`,
    { method: "DELETE" },
    (raw) => {
      if (raw && typeof raw === "object") {
        return asString((raw as Record<string, unknown>).deleted) || scheduleId;
      }
      return scheduleId;
    },
    "删除定时任务",
  );
}
