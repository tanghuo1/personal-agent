// 运维面板 API：GET /api/tasks、GET /api/runs、/api/mcp、POST /api/mcp/reload、GET /api/logs。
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

/** B06 运行记录：GET /api/runs?sessionId=...（turns 表即 run 日志）。 */
export interface RunBudget {
  /** 本轮工具调用上限；旧记录未知时为 null。 */
  limit: number | null;
  /** 已执行的工具调用数。 */
  used: number;
  /** 是否因预算耗尽丢弃了模型请求的工具调用（状态 paused_budget）。 */
  exhausted: boolean;
}

export interface RunItem {
  id: string;
  requestId: string;
  sessionId: string;
  /** running / done / paused_budget / outcome_unknown / aborted / error */
  status: string;
  prompt: string;
  reply: string | null;
  error: string | null;
  startedAt: number | null;
  finishedAt: number | null;
  /**
   * false 表示该回合早于请求指纹（request_fingerprint）功能：请求内容无法
   * 与重发比对，只能按“旧记录”展示，不能当成已核对的新请求。
   */
  fingerprintKnown: boolean;
  /** 按执行顺序排列的工具名（只含名字，不含参数）；旧记录/无工具为 []。 */
  tools: string[];
  budget: RunBudget;
}

export interface RunsPayload {
  runs: RunItem[];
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

/** P4-4：mcp.json 里的一条 server 声明（不包含 env，避免泄露密钥）。 */
export interface McpServerEntry {
  name: string;
  transport: string;
  command: string;
  args: string[];
  url: string;
}

export interface McpServersPayload {
  servers: McpServerEntry[];
}

export interface McpServerTestResult {
  name: string;
  transport: string;
  status: string;
  tools: string[];
  toolCount: number;
  error: string;
}

export interface McpServerInput {
  name: string;
  transport: "stdio" | "http";
  command?: string;
  args?: string[];
  url?: string;
}

export interface LogsPayload {
  name: LogName;
  path: string;
  lines: string[];
}

/** 工具/skill/prompt 清单：GET /api/tools。 */
export interface ToolInfo {
  name: string;
  description: string;
  parameters?: unknown;
}

export interface SkillInfo {
  name: string;
  description: string;
  source: string;
  /** F4：通过安装器安装的用户技能（带 .source.json）。 */
  installed?: boolean;
  thirdParty?: boolean;
  origin?: string;
  ref?: string;
}

/** F4：技能安装预览（POST /api/skills/install，只读不落盘）。 */
export interface SkillInstallFile {
  path: string;
  size: number;
}

export interface SkillInstallPreview {
  token: string;
  name: string;
  description: string;
  source: string;
  sourceKind: string;
  ref: string;
  sha256: string;
  totalSize: number;
  files: SkillInstallFile[];
  skillMd: string;
  overwrite: boolean;
  diff: string;
  capabilities: string[];
  thirdParty: boolean;
}

export interface SkillInstallResult {
  ok: boolean;
  name: string;
  path: string;
  overwritten: boolean;
}

export interface SkillRemoveResult {
  ok: boolean;
  name: string;
}

export interface PromptInfo {
  name: string;
  description: string;
  source: string;
}

export interface ToolsPayload {
  tools: ToolInfo[];
  skills: SkillInfo[];
  prompts: PromptInfo[];
  warnings: string[];
}

/** 记忆事实与偏好：GET /api/memory。字段名与后端契约一致（snake_case）。 */
export interface MemoryFact {
  id: string;
  text: string;
  created_at: string;
  /** M13：是否为模型推断（未确认）的事实。 */
  inferred?: boolean;
  /** M13：最近一次被注入使用的时间。 */
  last_used_at?: string;
}

export interface MemoryPreferences {
  name?: string;
  persona?: string;
  reply_length?: string;
  structure?: string;
  tone?: string;
  extra?: string;
}

export interface MemoryPayload {
  facts: MemoryFact[];
  preferences: MemoryPreferences;
}

/** F5 待确认规则：GET /api/rule-proposals。 */
export interface RuleProposal {
  id: string;
  rule: string;
  scope: "project" | "user";
  created_at: string;
}

export interface RuleProposalsPayload {
  proposals: RuleProposal[];
}

/** 会话检查点：GET /api/sessions/{id}/checkpoints。 */
export interface Checkpoint {
  id: string;
  label: string;
  lastSeq: number | null;
  stateVersion: number | null;
  createdAt: string;
}

export interface CheckpointsPayload {
  checkpoints: Checkpoint[];
}

/** POST /api/sessions/{id}/checkpoints/{cid}/restore 的响应。 */
export interface RestoreCheckpointResult {
  restored: boolean;
}

/** PATCH /api/preferences 的请求体：只带需要更新的字段。 */
export interface PreferencesPatch {
  name?: string;
  tone?: string;
  persona?: string;
  reply_length?: string;
  structure?: string;
}

/** 项目规则文件：GET /api/project-rules（只读）。 */
export interface RuleFile {
  name: string;
  path: string;
  content: string;
}

export interface RulesPayload {
  files: RuleFile[];
  warnings: string[];
}

/** 单项诊断状态：GET /api/diagnostics（只读）。 */
export type DiagnosticStatus = "ok" | "warn" | "error";

export interface DiagnosticCheck {
  id: string;
  status: DiagnosticStatus;
  summary: string;
  detail?: string;
}

export interface DiagnosticsPayload {
  ok: boolean;
  checks: DiagnosticCheck[];
  generatedAt: string;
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

function normalizeRunBudget(row: Record<string, unknown>): RunBudget {
  const raw = typeof row.budget === "object" && row.budget !== null
    ? (row.budget as Record<string, unknown>)
    : {};
  const limit =
    pickNumber(raw, "limit") ?? pickNumber(row, "toolBudget", "tool_budget");
  const used =
    pickNumber(raw, "used") ?? pickNumber(row, "toolCalls", "tool_calls") ?? 0;
  let exhausted = raw.exhausted === true;
  if (typeof raw.exhausted !== "boolean") {
    exhausted = row.budgetExhausted === true || row.budget_exhausted === true;
  }
  return { limit, used, exhausted };
}

/** 运行记录归一化：字段缺失时退默认值，缺 id 的条目丢弃。 */
export function normalizeRuns(raw: unknown): RunsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const runs: RunItem[] = [];
  for (const entry of Array.isArray(body.runs) ? body.runs : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    runs.push({
      id,
      requestId: asString(row.requestId) || asString(row.request_id),
      sessionId: asString(row.sessionId) || asString(row.session_id),
      status: asString(row.status) || "unknown",
      prompt: asString(row.prompt),
      reply: typeof row.reply === "string" ? row.reply : null,
      error: typeof row.error === "string" ? row.error : null,
      startedAt: pickNumber(row, "startedAt", "started_at"),
      finishedAt: pickNumber(row, "finishedAt", "finished_at"),
      // 旧 daemon 不返回该字段；只有显式 false/legacy 才降级为旧记录。
      fingerprintKnown: row.fingerprintKnown !== false && row.legacy !== true,
      tools: asStringArray(row.tools).filter((name) => name.trim().length > 0),
      budget: normalizeRunBudget(row),
    });
  }
  return { runs };
}

/** 运行结果分类（中文展示标签）。 */
export type RunOutcome =
  | "成功"
  | "运行中"
  | "模型不可用"
  | "预算耗尽"
  | "权限拒绝"
  | "工具失败"
  | "超时"
  | "中断"
  | "其他";

/**
 * 根据 status / error 文案给出可读的运行结果分类。
 *
 * 只做明确匹配：状态优先（运行中、中断、预算、成功），error 文本再按
 * 超时、权限、模型、工具的固定关键词判断；都不命中时一律「其他」，不猜测。
 */
export function classifyRunOutcome(
  run: Pick<RunItem, "status" | "error" | "budget">,
): RunOutcome {
  const status = String(run.status || "").trim().toLowerCase();
  if (status === "running") return "运行中";
  if (status === "aborted" || status === "outcome_unknown") return "中断";
  if (status === "paused_budget" || run.budget?.exhausted === true) return "预算耗尽";
  if (status === "done") return "成功";

  const error = String(run.error || "").trim().toLowerCase();
  if (!error) return "其他";
  if (error.includes("超时") || error.includes("timeout") || error.includes("timed out")) {
    return "超时";
  }
  if (
    error.includes("权限") ||
    error.includes("permission denied") ||
    error.includes("permission_denied") ||
    error.includes("eacces") ||
    error.includes("只读") ||
    error.includes("readonly") ||
    error.includes("未获批准") ||
    error.includes("审批拒绝") ||
    error.includes("用户拒绝")
  ) {
    return "权限拒绝";
  }
  if (
    error.includes("模型") ||
    error.includes("model") ||
    error.includes("api key") ||
    error.includes("鉴权") ||
    error.includes("网关") ||
    error.includes("gateway") ||
    error.includes("openai")
  ) {
    return "模型不可用";
  }
  if (
    error.includes("工具") ||
    error.includes("tool") ||
    error.includes("exit code") ||
    error.includes("退出码") ||
    error.includes("命令") ||
    error.includes("shell") ||
    error.includes("mcp")
  ) {
    return "工具失败";
  }
  return "其他";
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

export function normalizeMcpServerEntry(raw: unknown): McpServerEntry {
  const row = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const command = asString(row.command);
  const url = asString(row.url);
  return {
    name: asString(row.name).trim(),
    transport: asString(row.transport) || (url ? "http" : command ? "stdio" : "invalid"),
    command,
    args: asStringArray(row.args),
    url,
  };
}

export function normalizeMcpServers(raw: unknown): McpServersPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const rows = Array.isArray(body.servers) ? body.servers : [];
  return {
    servers: rows
      .map((entry) => normalizeMcpServerEntry(entry))
      .filter((entry) => entry.name !== ""),
  };
}

export function normalizeMcpServerTest(raw: unknown): McpServerTestResult {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const tools = asStringArray(body.tools);
  return {
    name: asString(body.name),
    transport: asString(body.transport),
    status: asString(body.status) || "degraded",
    tools,
    toolCount: pickNumber(body, "toolCount", "tool_count") ?? tools.length,
    error: asString(body.error),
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

function normalizeNamedEntries(raw: unknown): SkillInfo[] {
  const list = Array.isArray(raw) ? raw : [];
  const out: SkillInfo[] = [];
  for (const entry of list) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const name = asString(row.name).trim();
    if (!name) continue;
    const skill: SkillInfo = {
      name,
      description: asString(row.description),
      source: asString(row.source).trim(),
    };
    if (row.installed === true) skill.installed = true;
    if (row.thirdParty === true || row.third_party === true) skill.thirdParty = true;
    const origin = asString(row.origin).trim();
    if (origin) skill.origin = origin;
    const ref = asString(row.ref).trim();
    if (ref) skill.ref = ref;
    out.push(skill);
  }
  return out;
}

/** F4：技能安装预览归一化（缺 token 时无法确认，按无效预览处理为空字段）。 */
export function normalizeSkillInstallPreview(raw: unknown): SkillInstallPreview {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const files: SkillInstallFile[] = [];
  for (const entry of Array.isArray(body.files) ? body.files : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const path = asString(row.path).trim();
    if (!path) continue;
    const rawSize = typeof row.size === "number" ? row.size : Number(asString(row.size));
    files.push({ path, size: Number.isFinite(rawSize) && rawSize >= 0 ? rawSize : 0 });
  }
  const rawTotal =
    pickNumber(body, "totalSize", "total_size") ??
    (Number.isFinite(Number(asString(body.totalSize ?? body.total_size)))
      ? Number(asString(body.totalSize ?? body.total_size))
      : undefined);
  return {
    token: asString(body.token),
    name: asString(body.name).trim(),
    description: asString(body.description),
    source: asString(body.source),
    sourceKind: asString(body.sourceKind) || asString(body.source_kind),
    ref: asString(body.ref),
    sha256: asString(body.sha256),
    totalSize: rawTotal ?? files.reduce((sum, item) => sum + item.size, 0),
    files,
    skillMd: asString(body.skillMd) || asString(body.skill_md),
    overwrite: body.overwrite === true,
    diff: asString(body.diff),
    capabilities: asStringArray(body.capabilities),
    thirdParty: body.thirdParty === true || body.third_party === true,
  };
}

/** 工具清单归一化：缺名的条目丢弃，parameters 原样保留。 */
export function normalizeTools(raw: unknown): ToolsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const tools: ToolInfo[] = [];
  for (const entry of Array.isArray(body.tools) ? body.tools : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const name = asString(row.name).trim();
    if (!name) continue;
    const tool: ToolInfo = { name, description: asString(row.description) };
    if (row.parameters !== undefined && row.parameters !== null) tool.parameters = row.parameters;
    tools.push(tool);
  }
  return {
    tools,
    skills: normalizeNamedEntries(body.skills),
    prompts: normalizeNamedEntries(body.prompts),
    warnings: asStringArray(body.warnings),
  };
}

const PREFERENCE_KEYS = [
  "name",
  "persona",
  "reply_length",
  "structure",
  "tone",
  "extra",
] as const;

/** 偏好归一化：只保留非空字符串字段；GET /api/memory 与 PATCH /api/preferences 共用。 */
export function normalizePreferences(raw: unknown): MemoryPreferences {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const preferences: MemoryPreferences = {};
  for (const key of PREFERENCE_KEYS) {
    const value = body[key];
    if (typeof value === "string" && value.trim()) preferences[key] = value;
  }
  return preferences;
}

/** 单条事实归一化：必须带 id，推断/使用时间字段存在时才保留。 */
export function normalizeMemoryFact(raw: unknown): MemoryFact | null {
  if (typeof raw !== "object" || raw === null) return null;
  const row = raw as Record<string, unknown>;
  const id = asString(row.id).trim();
  if (!id) return null;
  const fact: MemoryFact = {
    id,
    text: asString(row.text),
    created_at: asString(row.created_at),
  };
  if (typeof row.inferred === "boolean") fact.inferred = row.inferred;
  if (typeof row.last_used_at === "string" && row.last_used_at) {
    fact.last_used_at = row.last_used_at;
  }
  return fact;
}

/** 记忆归一化：facts 必须带 id，偏好只保留字符串字段。 */
export function normalizeMemory(raw: unknown): MemoryPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const facts: MemoryFact[] = [];
  for (const entry of Array.isArray(body.facts) ? body.facts : []) {
    const fact = normalizeMemoryFact(entry);
    if (fact) facts.push(fact);
  }
  return { facts, preferences: normalizePreferences(body.preferences) };
}

/** F5 待确认规则归一化：缺 id 或 rule 的条目丢弃。 */
export function normalizeRuleProposals(raw: unknown): RuleProposalsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const proposals: RuleProposal[] = [];
  for (const entry of Array.isArray(body.proposals) ? body.proposals : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    const rule = asString(row.rule).trim();
    if (!id || !rule) continue;
    proposals.push({
      id,
      rule,
      scope: asString(row.scope).trim().toLowerCase() === "user" ? "user" : "project",
      created_at: asString(row.created_at),
    });
  }
  return { proposals };
}

function asTimestamp(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : date.toISOString();
  }
  return "";
}

/** 单个检查点归一化：缺 id 视为无效；时间戳兼容数字与 snake_case。 */
export function normalizeCheckpoint(raw: unknown): Checkpoint | null {
  if (typeof raw !== "object" || raw === null) return null;
  const row = raw as Record<string, unknown>;
  const id = asString(row.id).trim();
  if (!id) return null;
  return {
    id,
    label: asString(row.label),
    lastSeq: pickNumber(row, "lastSeq", "last_seq"),
    stateVersion: pickNumber(row, "stateVersion", "state_version"),
    createdAt: asTimestamp(row.createdAt ?? row.created_at),
  };
}

/** 检查点列表归一化：保留顺序，丢弃畸形条目。 */
export function normalizeCheckpoints(raw: unknown): CheckpointsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const checkpoints: Checkpoint[] = [];
  for (const entry of Array.isArray(body.checkpoints) ? body.checkpoints : []) {
    const checkpoint = normalizeCheckpoint(entry);
    if (checkpoint) checkpoints.push(checkpoint);
  }
  return { checkpoints };
}

/** 项目规则归一化：name 缺失时用 path 末段兜底，两者都空则丢弃。 */
export function normalizeRules(raw: unknown): RulesPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const files: RuleFile[] = [];
  for (const entry of Array.isArray(body.files) ? body.files : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const path = asString(row.path);
    const name = asString(row.name).trim() || path.split(/[\\/]/).pop() || "";
    if (!name) continue;
    files.push({ name, path, content: asString(row.content) });
  }
  return { files, warnings: asStringArray(body.warnings) };
}

/** 诊断归一化：缺 id 的条目丢弃；未知状态按 warn 处理，避免把异常静默标成正常。 */
export function normalizeDiagnostics(raw: unknown): DiagnosticsPayload {
  const body = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const checks: DiagnosticCheck[] = [];
  for (const entry of Array.isArray(body.checks) ? body.checks : []) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    const detail = asString(row.detail);
    const status: DiagnosticStatus =
      row.status === "ok" || row.status === "warn" || row.status === "error"
        ? row.status
        : "warn";
    const check: DiagnosticCheck = { id, status, summary: asString(row.summary) };
    if (detail.trim()) check.detail = detail;
    checks.push(check);
  }
  return {
    ok: typeof body.ok === "boolean" ? body.ok : checks.every((check) => check.status === "ok"),
    checks,
    generatedAt: asTimestamp(body.generatedAt ?? body.generated_at),
  };
}

/** 整体状态：error 优先于 warn；ok=false 且无异常明细时按 error 显示。 */
export function diagnosticsOverallStatus(payload: DiagnosticsPayload): DiagnosticStatus {
  if (payload.checks.some((check) => check.status === "error")) return "error";
  if (payload.checks.some((check) => check.status === "warn")) return "warn";
  return payload.ok ? "ok" : "error";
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

/** 与 request 相同，但把后端返回的 {"error": "..."} 详情带进错误文案。 */
async function requestWithDetail<T>(
  conn: ConnectionInfo,
  path: string,
  init: RequestInit,
  parse: (raw: unknown) => T,
  label: string,
): Promise<Fetched<T>> {
  try {
    const response = await fetch(`${httpOrigin(conn.wsUrl)}${path}`, {
      ...init,
      headers: { "X-PA-Token": conn.token, ...(init.headers ?? {}) },
    });
    if (!response.ok) {
      let detail = "";
      try {
        const body = (await response.json()) as Record<string, unknown> | null;
        if (body && typeof body.error === "string") detail = body.error;
      } catch {
        // 非 JSON 错误体：退回状态码提示。
      }
      if (response.status === 401) return { error: `${label}失败（令牌无效（401））` };
      return { error: detail ? `${label}失败：${detail}` : `${label}失败（HTTP ${response.status}）` };
    }
    let raw: unknown = {};
    try {
      raw = await response.json();
    } catch {
      // 空响应体按空对象处理。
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

/** 起草回复首条消息：邮件全部内容放在 <untrusted> 块中，只起草不发送。 */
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
    "请根据下面这封邮件起草一封回复草稿。只输出草稿，不要发送邮件，也不要在草稿之外执行任何写操作。",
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

/** POST /api/command：执行整行斜杠命令，返回纯文本 output。 */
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
