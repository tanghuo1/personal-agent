// 运维面板 API 的类型与响应归一化（从 ops.ts 拆出）。

import { asNumber, asString, asStringArray, pickNumber } from "./opsShared";
import { normalizeSecurityChecks, type SecurityCheck } from "./securityNormalize";

export type { SecurityCheck } from "./securityNormalize";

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
  /** B3：发信撤回窗口（秒），优先于环境变量 MAIL_SEND_DELAY_SECONDS。 */
  mailSendDelaySeconds?: number;
  /** C1：审批超时/守卫拦截时是否转为待批准操作（默认开）。 */
  parkUnconfirmedActions?: boolean;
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
  quote: string;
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
  /** B4：null 表示清除偏好，回退到环境变量 MAIL_SEND_DELAY_SECONDS。 */
  mailSendDelaySeconds?: number | null;
  /** C1：null 表示清除偏好（默认开启）。 */
  parkUnconfirmedActions?: boolean | null;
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
  security?: SecurityCheck[];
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
  const delay = body.mailSendDelaySeconds;
  if (typeof delay === "number" && Number.isFinite(delay) && delay >= 0) {
    preferences.mailSendDelaySeconds = delay;
  }
  if (typeof body.parkUnconfirmedActions === "boolean") preferences.parkUnconfirmedActions = body.parkUnconfirmedActions;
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
      quote: asString(row.quote).trim(),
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
  const payload: DiagnosticsPayload = {
    ok: typeof body.ok === "boolean" ? body.ok : checks.every((check) => check.status === "ok"),
    checks,
    generatedAt: asTimestamp(body.generatedAt ?? body.generated_at),
  };
  const security = normalizeSecurityChecks(body.security);
  if (security) payload.security = security;
  return payload;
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
