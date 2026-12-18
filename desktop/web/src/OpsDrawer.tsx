// 运维抽屉：任务 / MCP / 工具 / 记忆 / 上下文 / 日志 / 诊断页签。关闭即卸载，轮询随 effect 清理停止。
// 所有请求带 X-PA-Token；失败只在面板内提示，不阻塞对话与审批。

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { redactSecrets } from "./markdown";
import { buildQrSvgModel } from "./mobileQr";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";
import {
  loadNotificationPrefs,
  saveNotificationPrefs,
  type SystemNotificationPrefs,
} from "./notificationSettings";
import {
  ACTION_CAPABILITY_LABELS,
  ACTION_FILTERS,
  actionMatchesFilter,
  buildDraftReplyPrompt,
  clearActions,
  confirmMemoryFact,
  confirmSkillInstall,
  createCheckpoint,
  classifyRunOutcome,
  createMcpServer,
  deleteMcpServer,
  deleteMemoryFact,
  deleteSchedule,
  diagnosticsOverallStatus,
  dismissRuleProposal,
  DEFAULT_BRIEFING_TIME,
  fetchActions,
  fetchBriefingPreset,
  fetchBrowserProfile,
  clearBrowserProfile,
  fetchCalendar,
  fetchCheckpoints,
  fetchDiagnostics,
  fetchInbox,
  fetchLogs,
  fetchMailMessage,
  fetchMailPresets,
  fetchMcp,
  fetchMcpServers,
  fetchMemory,
  fetchMobilePair,
  fetchRuleProposals,
  fetchRules,
  fetchRuns,
  fetchSchedules,
  fetchTasks,
  fetchToday,
  fetchTools,
  fetchUsage,
  fetchWatches,
  filterLogEntries,
  groupActionsByDay,
  parseLogLines,
  previewSkillInstall,
  reloadMcp,
  removeSkill,
  restoreCheckpoint,
  saveBriefingPreset,
  saveMailAccount,
  savePreferences,
  saveRuleProposal,
  testMailAccount,
  testMcpServer,
  withdrawQueuedMail,
  LOG_LABELS,
  LOG_LINES,
  LOG_NAMES,
  TASKS_POLL_MS,
  type ActionFilter,
  type ActionItem,
  type ActionsPayload,
  type BriefingPreset,
  type BrowserProfileStatus,
  type CalendarPayload,
  type Checkpoint,
  type DiagnosticStatus,
  type DiagnosticsPayload,
  type InboxPayload,
  type LogLevelFilter,
  type LogName,
  type LogsPayload,
  type MailAccountDraft,
  type MailMessage,
  type MailPresetsPayload,
  type MobilePairPayload,
  type McpServersPayload,
  type McpServerTestResult,
  type McpStatus,
  type MemoryFact,
  type MemoryPayload,
  type MemoryPreferences,
  type PreferencesPatch,
  type RuleProposal,
  type RulesPayload,
  type SkillInstallPreview,
  type RunsPayload,
  type SchedulesPayload,
  type ScheduleItem,
  type TasksPayload,
  type TodayPayload,
  type ToolsPayload,
  type UsagePayload,
  type WatchesPayload,
} from "./ops";

export type OpsTab =
  | "tasks"
  | "schedules"
  | "actions"
  | "today"
  | "inbox"
  | "mail"
  | "mobile"
  | "calendar"
  | "watches"
  | "mcp"
  | "tools"
  | "memory"
  | "context"
  | "logs"
  | "diagnostics"
  | "settings";

const TABS: { id: OpsTab; label: string }[] = [
  { id: "tasks", label: "任务" },
  { id: "schedules", label: "定时任务" },
  { id: "actions", label: "操作记录" },
  { id: "today", label: "今日" },
  { id: "inbox", label: "收件箱" },
  { id: "mail", label: "邮箱" },
  { id: "mobile", label: "手机端" },
  { id: "calendar", label: "日历" },
  { id: "watches", label: "监控" },
  { id: "mcp", label: "MCP" },
  { id: "tools", label: "工具" },
  { id: "memory", label: "记忆" },
  { id: "context", label: "上下文" },
  { id: "logs", label: "日志" },
  { id: "diagnostics", label: "诊断" },
  { id: "settings", label: "设置" },
];

const MAIL_PROVIDER_LABELS: Record<string, string> = {
  "163": "163 邮箱",
  "126": "126 邮箱",
  qq: "QQ 邮箱",
  gmail: "Gmail",
  outlook: "Outlook",
  other: "其他",
};

const DIAGNOSTIC_STATUS_LABELS: Record<DiagnosticStatus, string> = {
  ok: "正常",
  warn: "警告",
  error: "错误",
};

const TASK_STATUS_LABELS: Record<string, string> = {
  queued: "排队",
  running: "运行中",
  ok: "完成",
  error: "失败",
};

const ACTION_RESULT_LABELS: Record<string, string> = {
  ok: "成功",
  error: "失败",
  pending: "待发送",
  cancelled: "已撤回",
};

const RUN_STATUS_LABELS: Record<string, string> = {
  running: "运行中",
  done: "完成",
  paused_budget: "预算暂停",
  outcome_unknown: "结果未知",
  aborted: "已取消",
  error: "失败",
};

/** 「最近运行」里工具序列默认折叠的胶囊数；超出部分用 +N 展开。 */
const RUN_TOOL_PILL_LIMIT = 6;

const RUN_TOOL_PILL_STYLE: CSSProperties = {
  display: "inline-block",
  padding: "1px 7px",
  borderRadius: 999,
  border: "1px solid var(--border-muted)",
  color: "var(--muted)",
  fontSize: 11,
  lineHeight: 1.5,
};

const RUN_TOOL_MORE_STYLE: CSSProperties = {
  padding: "0 7px",
  borderRadius: 999,
  fontSize: 11,
  lineHeight: 1.5,
};

const RUN_TOOLS_ROW_STYLE: CSSProperties = {
  display: "flex",
  flexWrap: "wrap",
  alignItems: "center",
  gap: 4,
  marginTop: 4,
};

const MCP_STATUS_LABELS: Record<string, string> = {
  online: "在线",
  offline: "离线",
  degraded: "降级",
  pending: "等待中",
  connecting: "连接中",
};

const LOG_LEVELS: { id: LogLevelFilter; label: string }[] = [
  { id: "all", label: "全部" },
  { id: "DEBUG", label: "DEBUG" },
  { id: "INFO", label: "INFO" },
  { id: "WARNING", label: "WARNING" },
  { id: "ERROR", label: "ERROR" },
];

const PREFERENCE_ROWS: { key: keyof MemoryPreferences; label: string }[] = [
  { key: "name", label: "名称" },
  { key: "persona", label: "人设" },
  { key: "reply_length", label: "回复长度" },
  { key: "structure", label: "结构" },
  { key: "tone", label: "语气" },
  { key: "extra", label: "其他" },
];

/** 可编辑偏好字段：顺序即表单顺序，契约见 PATCH /api/preferences。 */
type PreferenceField = "name" | "tone" | "persona" | "reply_length" | "structure";

const PREFERENCE_FIELDS: PreferenceField[] = ["name", "tone", "persona", "reply_length", "structure"];

interface PreferenceOption {
  value: string;
  label: string;
}

const PERSONA_OPTIONS: PreferenceOption[] = [
  { value: "companion", label: "陪伴" },
  { value: "assistant", label: "助理" },
  { value: "analyst", label: "分析师" },
  { value: "coach", label: "教练" },
];

const REPLY_LENGTH_OPTIONS: PreferenceOption[] = [
  { value: "concise", label: "简洁" },
  { value: "detailed", label: "详细" },
];

const STRUCTURE_OPTIONS: PreferenceOption[] = [
  { value: "conclusion-first", label: "结论先行" },
  { value: "step-by-step", label: "分步说明" },
];

type PreferenceDraft = Record<PreferenceField, string>;

const EMPTY_PREFERENCE_DRAFT: PreferenceDraft = {
  name: "",
  tone: "",
  persona: "",
  reply_length: "",
  structure: "",
};

function draftFromPreferences(prefs: MemoryPreferences): PreferenceDraft {
  return {
    name: prefs.name ?? "",
    tone: prefs.tone ?? "",
    persona: prefs.persona ?? "",
    reply_length: prefs.reply_length ?? "",
    structure: prefs.structure ?? "",
  };
}

/** 下拉选项：保留未知的当前值（如旧版人设），避免静默替换成第一个选项。 */
function withCurrentOption(options: PreferenceOption[], current: string): PreferenceOption[] {
  if (!current) return [{ value: "", label: "未设置" }, ...options];
  if (options.some((option) => option.value === current)) return options;
  return [{ value: current, label: `${current}（当前）` }, ...options];
}

/** 只提交非空字段：空下拉值表示未设置，不写回 daemon。 */
function buildPreferencesPatch(draft: PreferenceDraft): PreferencesPatch {
  const patch: PreferencesPatch = { name: draft.name, tone: draft.tone };
  if (draft.persona) patch.persona = draft.persona;
  if (draft.reply_length) patch.reply_length = draft.reply_length;
  if (draft.structure) patch.structure = draft.structure;
  return patch;
}

function formatSeconds(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m${s.toString().padStart(2, "0")}s`;
}

/** Unix 秒 → 本地时区 YYYY-MM-DD HH:MM；缺失/非法时间显示 —。 */
function formatDateTime(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

/** Unix 秒 → 本地时区 HH:MM:SS；缺失/非法时间显示 —。 */
function formatClock(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

const WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

function localDateKey(date: Date): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 以周一为一周起点；offset 为相对本周的周数（-1 上一周，+1 下一周）。 */
function buildWeek(offset: number): {
  mondayKey: string;
  sundayKey: string;
  label: string;
  days: { key: string; monthDay: string; weekday: string }[];
} {
  const now = new Date();
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  monday.setDate(monday.getDate() - ((monday.getDay() + 6) % 7) + offset * 7);
  const days = Array.from({ length: 7 }, (_, index) => {
    const day = new Date(monday);
    day.setDate(monday.getDate() + index);
    return {
      key: localDateKey(day),
      monthDay: `${day.getMonth() + 1}/${day.getDate()}`,
      weekday: WEEKDAY_LABELS[index],
    };
  });
  const sunday = new Date(monday);
  sunday.setDate(monday.getDate() + 6);
  return {
    mondayKey: localDateKey(monday),
    sundayKey: localDateKey(sunday),
    label: `${localDateKey(monday)} ~ ${localDateKey(sunday)}`,
    days,
  };
}

function calendarEventDate(start: string): string {
  const match = /^(\d{4}-\d{2}-\d{2})/.exec(start.trim());
  return match ? match[1] : "";
}

function calendarEventTime(event: { start: string; allDay: boolean }): string {
  if (event.allDay) return "全天";
  const match = /T(\d{2}:\d{2})/.exec(event.start);
  return match ? match[1] : "";
}

export default function OpsDrawer({
  conn,
  onClose,
  context,
  sessionId,
  reloadPage,
  onDraftReply,
  onSelectSession,
}: {
  conn: ConnectionInfo;
  onClose: () => void;
  context?: ContextSnapshot;
  sessionId?: string | null;
  /** 恢复检查点后重建页面；测试注入桩函数，避免触发真实 reload。 */
  reloadPage?: () => void;
  /** R14：收件箱「让 agent 起草回复」→ 新建会话并发送首条用户消息。 */
  onDraftReply?: (prompt: string) => void;
  /** R21：操作记录每行「跳到会话」回调。 */
  onSelectSession?: (sessionId: string) => void;
}) {
  const [tab, setTab] = useState<OpsTab>("tasks");
  // F1：系统通知开关（默认开）与免打扰时段（默认 23:00–08:00）。
  const [notifPrefs, setNotifPrefs] = useState<SystemNotificationPrefs>(() =>
    loadNotificationPrefs(),
  );
  const [notifSaved, setNotifSaved] = useState(false);
  const updateNotifPrefs = (patch: Partial<SystemNotificationPrefs>) => {
    const saved = saveNotificationPrefs({ ...notifPrefs, ...patch });
    setNotifPrefs(saved);
    setNotifSaved(true);
  };
  // F2：每日早报开关与时间（默认 08:00），由 daemon 管理预设定时任务。
  const [briefingPreset, setBriefingPreset] = useState<BriefingPreset>({
    enabled: false,
    time: DEFAULT_BRIEFING_TIME,
    scheduleId: null,
  });
  const [briefingError, setBriefingError] = useState<string | null>(null);
  const [briefingSaved, setBriefingSaved] = useState(false);
  const briefingAbortRef = useRef<AbortController | null>(null);
  // F10：用量面板（今日/本月/上限/按模型拆分）。
  const [usage, setUsage] = useState<UsagePayload | null>(null);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const usageAbortRef = useRef<AbortController | null>(null);
  // F6：浏览器持久 profile 状态与一键清除。
  const [browserProfile, setBrowserProfile] = useState<BrowserProfileStatus | null>(null);
  const [browserProfileError, setBrowserProfileError] = useState<string | null>(null);
  const [browserProfileCleared, setBrowserProfileCleared] = useState(false);
  const browserProfileAbortRef = useRef<AbortController | null>(null);

  const [tasks, setTasks] = useState<TasksPayload | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunsPayload | null>(null);
  const [runsError, setRunsError] = useState<string | null>(null);
  /** 「最近运行」里哪些 run 的工具序列已展开（+N → 收起）。 */
  const [expandedRunTools, setExpandedRunTools] = useState<Set<string>>(new Set());

  const [mcp, setMcp] = useState<McpStatus | null>(null);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [mcpLoading, setMcpLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const mcpAbortRef = useRef<AbortController | null>(null);

  // P4-4：mcp.json 的 server 配置管理与单 server 连接测试。
  const [mcpServers, setMcpServers] = useState<McpServersPayload | null>(null);
  const [mcpServersError, setMcpServersError] = useState<string | null>(null);
  const [mcpServersLoading, setMcpServersLoading] = useState(false);
  const mcpServersAbortRef = useRef<AbortController | null>(null);
  const [mcpFormName, setMcpFormName] = useState("");
  const [mcpFormTransport, setMcpFormTransport] = useState<"stdio" | "http">("stdio");
  const [mcpFormCommand, setMcpFormCommand] = useState("");
  const [mcpFormArgs, setMcpFormArgs] = useState("");
  const [mcpFormUrl, setMcpFormUrl] = useState("");
  const [mcpFormError, setMcpFormError] = useState<string | null>(null);
  const [mcpFormSaving, setMcpFormSaving] = useState(false);
  const [mcpTestResults, setMcpTestResults] = useState<Record<string, McpServerTestResult>>({});
  const [mcpTesting, setMcpTesting] = useState<string | null>(null);

  const [tools, setTools] = useState<ToolsPayload | null>(null);
  const [toolsError, setToolsError] = useState<string | null>(null);
  const [toolsLoading, setToolsLoading] = useState(false);
  const [toolsQuery, setToolsQuery] = useState("");
  const toolsAbortRef = useRef<AbortController | null>(null);
  // F4：技能安装（预览 → 用户确认 → 落盘）与移除。
  const [skillInstallSource, setSkillInstallSource] = useState("");
  const [skillInstallPreview, setSkillInstallPreview] = useState<SkillInstallPreview | null>(null);
  const [skillInstallError, setSkillInstallError] = useState<string | null>(null);
  const [skillInstallNotice, setSkillInstallNotice] = useState<string | null>(null);
  const [skillInstallBusy, setSkillInstallBusy] = useState(false);
  const [skillRemoving, setSkillRemoving] = useState<string | null>(null);

  const [rules, setRules] = useState<RulesPayload | null>(null);
  const [rulesError, setRulesError] = useState<string | null>(null);
  const [rulesLoading, setRulesLoading] = useState(false);
  const rulesAbortRef = useRef<AbortController | null>(null);

  const [memory, setMemory] = useState<MemoryPayload | null>(null);
  const [memoryError, setMemoryError] = useState<string | null>(null);
  const [memoryLoading, setMemoryLoading] = useState(false);
  const memoryAbortRef = useRef<AbortController | null>(null);
  const [prefDraft, setPrefDraft] = useState<PreferenceDraft>(EMPTY_PREFERENCE_DRAFT);
  const [prefSaving, setPrefSaving] = useState(false);
  const [prefSaved, setPrefSaved] = useState(false);
  const [prefError, setPrefError] = useState<string | null>(null);
  // 保存期间到达的 GET /api/memory 不能重置表单，否则会覆盖用户输入。
  const prefSavingRef = useRef(false);
  // M13：记忆事实筛选（all / pending=仅 inferred 待确认）与操作中的事实 id。
  const [memoryFilter, setMemoryFilter] = useState<"all" | "pending">("all");
  const [memoryBusyId, setMemoryBusyId] = useState<string | null>(null);
  // F3：记忆搜索框与「忘掉…」关键词批量删除（二次确认后删除并再检索确认为空）。
  const [memoryQuery, setMemoryQuery] = useState("");
  const [memorySearch, setMemorySearch] = useState<{ query: string; facts: MemoryFact[] } | null>(
    null,
  );
  const [memorySearching, setMemorySearching] = useState(false);
  const [forgetQuery, setForgetQuery] = useState("");
  const [forgetMatches, setForgetMatches] = useState<{ query: string; facts: MemoryFact[] } | null>(
    null,
  );
  const [forgetting, setForgetting] = useState(false);
  const [forgetNotice, setForgetNotice] = useState<string | null>(null);
  // F5：边用边学产生的待确认规则（保存/忽略前绝不写规则文件）。
  const [ruleProposals, setRuleProposals] = useState<RuleProposal[] | null>(null);
  const [ruleProposalsError, setRuleProposalsError] = useState<string | null>(null);
  const [ruleProposalBusyId, setRuleProposalBusyId] = useState<string | null>(null);
  const ruleProposalsAbortRef = useRef<AbortController | null>(null);

  const [checkpoints, setCheckpoints] = useState<Checkpoint[] | null>(null);
  const [checkpointsError, setCheckpointsError] = useState<string | null>(null);
  const [checkpointsLoading, setCheckpointsLoading] = useState(false);
  const [checkpointLabel, setCheckpointLabel] = useState("");
  const [checkpointCreating, setCheckpointCreating] = useState(false);
  const [checkpointRestoring, setCheckpointRestoring] = useState<string | null>(null);
  const [checkpointNotice, setCheckpointNotice] = useState<string | null>(null);
  const checkpointAbortRef = useRef<AbortController | null>(null);

  const [logName, setLogName] = useState<LogName>("agent");
  const [logLevel, setLogLevel] = useState<LogLevelFilter>("all");
  const [logs, setLogs] = useState<LogsPayload | null>(null);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const logAbortRef = useRef<AbortController | null>(null);

  const [diagnostics, setDiagnostics] = useState<DiagnosticsPayload | null>(null);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false);
  const diagnosticsAbortRef = useRef<AbortController | null>(null);

  const [schedules, setSchedules] = useState<SchedulesPayload | null>(null);
  const [schedulesError, setSchedulesError] = useState<string | null>(null);
  const [schedulesLoading, setSchedulesLoading] = useState(false);
  const [scheduleDeleting, setScheduleDeleting] = useState<string | null>(null);
  const schedulesAbortRef = useRef<AbortController | null>(null);

  // R21 操作记录：按天分组 + 能力类型筛选 + 跳到会话 + 清空。
  const [actions, setActions] = useState<ActionsPayload | null>(null);
  const [actionsError, setActionsError] = useState<string | null>(null);
  const [actionsLoading, setActionsLoading] = useState(false);
  const [actionsClearing, setActionsClearing] = useState(false);
  const [actionWithdrawing, setActionWithdrawing] = useState<string | null>(null);
  const [actionFilter, setActionFilter] = useState<ActionFilter>("all");
  const actionsAbortRef = useRef<AbortController | null>(null);

  // R14 只读面板：今日 / 收件箱 / 日历周视图 / 监控。
  const [today, setToday] = useState<TodayPayload | null>(null);
  const [todayError, setTodayError] = useState<string | null>(null);
  const [todayLoading, setTodayLoading] = useState(false);
  const todayAbortRef = useRef<AbortController | null>(null);

  const [inbox, setInbox] = useState<InboxPayload | null>(null);
  const [inboxError, setInboxError] = useState<string | null>(null);
  const [inboxLoading, setInboxLoading] = useState(false);
  const inboxAbortRef = useRef<AbortController | null>(null);
  const [mailMessage, setMailMessage] = useState<MailMessage | null>(null);
  const [mailError, setMailError] = useState<string | null>(null);
  const [mailLoadingUid, setMailLoadingUid] = useState<number | null>(null);
  const mailAbortRef = useRef<AbortController | null>(null);

  // R15 邮箱配置向导：服务商预设 + 添加邮箱表单（授权码只提交给后端存 keyring）。
  const [mailPresets, setMailPresets] = useState<MailPresetsPayload | null>(null);
  const [mailPresetsError, setMailPresetsError] = useState<string | null>(null);
  const [mailPresetsLoading, setMailPresetsLoading] = useState(false);
  const [mailName, setMailName] = useState("");
  const [mailProvider, setMailProvider] = useState("");
  const [mailUser, setMailUser] = useState("");
  const [mailPass, setMailPass] = useState("");
  const [mailImapHost, setMailImapHost] = useState("");
  const [mailImapPort, setMailImapPort] = useState("993");
  const [mailSmtpHost, setMailSmtpHost] = useState("");
  const [mailSmtpPort, setMailSmtpPort] = useState("465");
  const [mailSsl, setMailSsl] = useState(true);
  const [mailTesting, setMailTesting] = useState(false);
  const [mailSaving, setMailSaving] = useState(false);
  const [mailNotice, setMailNotice] = useState<string | null>(null);
  const [mailFormError, setMailFormError] = useState<string | null>(null);

  // R16 手机端配对：配对 URL + 本地生成的 SVG 二维码（不依赖 canvas）。
  const [mobilePair, setMobilePair] = useState<MobilePairPayload | null>(null);
  const [mobileError, setMobileError] = useState<string | null>(null);
  const [mobileLoading, setMobileLoading] = useState(false);
  const mobileAbortRef = useRef<AbortController | null>(null);
  const mobileQr = useMemo(
    () => (mobilePair ? buildQrSvgModel(mobilePair.url) : null),
    [mobilePair],
  );

  const [calendar, setCalendar] = useState<CalendarPayload | null>(null);
  const [calendarError, setCalendarError] = useState<string | null>(null);
  const [calendarLoading, setCalendarLoading] = useState(false);
  const calendarAbortRef = useRef<AbortController | null>(null);
  const [calendarWeekOffset, setCalendarWeekOffset] = useState(0);

  const [watches, setWatches] = useState<WatchesPayload | null>(null);
  const [watchesError, setWatchesError] = useState<string | null>(null);
  const [watchesLoading, setWatchesLoading] = useState(false);
  const watchesAbortRef = useRef<AbortController | null>(null);

  const logEntries = useMemo(() => (logs ? parseLogLines(logs.lines) : []), [logs]);
  const visibleLogEntries = useMemo(() => filterLogEntries(logEntries, logLevel), [logEntries, logLevel]);

  const visibleTools = useMemo(() => {
    if (!tools) return null;
    const query = toolsQuery.trim().toLowerCase();
    if (!query) return tools;
    const match = (name: string, description: string, source = "") =>
      `${name}\n${description}\n${source}`.toLowerCase().includes(query);
    return {
      tools: tools.tools.filter((tool) => match(tool.name, tool.description)),
      skills: tools.skills.filter((skill) => match(skill.name, skill.description, skill.source)),
      prompts: tools.prompts.filter((prompt) => match(prompt.name, prompt.description, prompt.source)),
      warnings: tools.warnings,
    };
  }, [tools, toolsQuery]);

  const hasAnyTools = tools
    ? tools.tools.length + tools.skills.length + tools.prompts.length > 0
    : false;
  const preferenceCount = memory
    ? PREFERENCE_ROWS.filter(({ key }) => memory.preferences[key]).length
    : 0;
  const memoryEmpty = memory ? memory.facts.length === 0 && preferenceCount === 0 : false;
  const diagnosticsStatus: DiagnosticStatus | null = diagnostics
    ? diagnosticsOverallStatus(diagnostics)
    : null;

  // 任务页签：打开即拉取，之后每 2 秒轮询；离开页签/关闭抽屉时中止在途请求。
  useEffect(() => {
    if (tab !== "tasks") return;
    const controller = new AbortController();
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      const [taskResult, runResult] = await Promise.all([
        fetchTasks(conn, controller.signal),
        sessionId
          ? fetchRuns(conn, sessionId, controller.signal)
          : Promise.resolve(null),
      ]);
      inFlight = false;
      if (controller.signal.aborted) return;
      if (taskResult.data) {
        setTasks(taskResult.data);
        setTasksError(null);
      } else if (taskResult.error) {
        setTasksError(taskResult.error);
      }
      if (runResult) {
        if (runResult.data) {
          setRuns(runResult.data);
          setRunsError(null);
        } else if (runResult.error) {
          setRunsError(runResult.error);
        }
      } else {
        setRuns(null);
        setRunsError(null);
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), TASKS_POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [tab, conn, sessionId]);

  const loadSchedules = useCallback(async () => {
    schedulesAbortRef.current?.abort();
    const controller = new AbortController();
    schedulesAbortRef.current = controller;
    setSchedulesLoading(true);
    const result = await fetchSchedules(conn, controller.signal);
    if (controller.signal.aborted) return;
    setSchedulesLoading(false);
    if (result.data) {
      setSchedules(result.data);
      setSchedulesError(null);
    } else if (result.error) {
      setSchedulesError(result.error);
    }
  }, [conn]);

  // 定时任务页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab === "schedules") {
      void loadSchedules();
    } else {
      schedulesAbortRef.current?.abort();
    }
  }, [tab, loadSchedules]);

  const loadBriefingPreset = useCallback(async () => {
    briefingAbortRef.current?.abort();
    const controller = new AbortController();
    briefingAbortRef.current = controller;
    const result = await fetchBriefingPreset(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      setBriefingPreset(result.data);
      setBriefingError(null);
    } else if (result.error) {
      setBriefingError(result.error);
    }
  }, [conn]);

  const loadUsage = useCallback(async () => {
    usageAbortRef.current?.abort();
    const controller = new AbortController();
    usageAbortRef.current = controller;
    setUsageLoading(true);
    const result = await fetchUsage(conn, controller.signal);
    if (controller.signal.aborted) return;
    setUsageLoading(false);
    if (result.data) {
      setUsage(result.data);
      setUsageError(null);
    } else if (result.error) {
      setUsageError(result.error);
    }
  }, [conn]);

  const loadBrowserProfile = useCallback(async () => {
    browserProfileAbortRef.current?.abort();
    const controller = new AbortController();
    browserProfileAbortRef.current = controller;
    const result = await fetchBrowserProfile(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      setBrowserProfile(result.data);
      setBrowserProfileError(null);
    } else if (result.error) {
      setBrowserProfileError(result.error);
    }
  }, [conn]);

  const handleClearBrowserProfile = useCallback(() => {
    setBrowserProfileError(null);
    setBrowserProfileCleared(false);
    void clearBrowserProfile(conn).then((result) => {
      if (result.data) {
        setBrowserProfile(result.data);
        setBrowserProfileCleared(true);
      } else if (result.error) {
        setBrowserProfileError(result.error);
      }
    });
  }, [conn]);

  // 设置页签：切入时读取每日早报设置、用量与浏览器持久资料；离开时中止。
  useEffect(() => {
    if (tab === "settings") {
      void loadBriefingPreset();
      void loadUsage();
      void loadBrowserProfile();
    } else {
      briefingAbortRef.current?.abort();
      usageAbortRef.current?.abort();
      browserProfileAbortRef.current?.abort();
      browserProfileAbortRef.current?.abort();
    }
  }, [tab, loadBriefingPreset, loadUsage, loadBrowserProfile]);

  const updateBriefingPreset = (patch: Partial<{ enabled: boolean; time: string }>) => {
    const next = {
      enabled: briefingPreset.enabled,
      time: briefingPreset.time,
      ...patch,
    };
    setBriefingPreset((prev) => ({ ...prev, ...patch }));
    setBriefingError(null);
    setBriefingSaved(false);
    void saveBriefingPreset(conn, { enabled: next.enabled, time: next.time }).then(
      (result) => {
        if (result.data) {
          setBriefingPreset(result.data);
          setBriefingSaved(true);
        } else if (result.error) {
          setBriefingError(result.error);
        }
      },
    );
  };

  const loadActions = useCallback(async () => {
    actionsAbortRef.current?.abort();
    const controller = new AbortController();
    actionsAbortRef.current = controller;
    setActionsLoading(true);
    const result = await fetchActions(conn, {}, controller.signal);
    if (controller.signal.aborted) return;
    setActionsLoading(false);
    if (result.data) {
      setActions(result.data);
      setActionsError(null);
    } else if (result.error) {
      setActionsError(result.error);
    }
  }, [conn]);

  // 操作记录页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab === "actions") {
      void loadActions();
    } else {
      actionsAbortRef.current?.abort();
    }
  }, [tab, loadActions]);

  const handleWithdrawAction = useCallback(
    async (item: ActionItem) => {
      if (!item.queueId || actionWithdrawing) return;
      setActionWithdrawing(item.queueId);
      setActionsError(null);
      const result = await withdrawQueuedMail(conn, item.queueId);
      setActionWithdrawing(null);
      if (result.error) {
        setActionsError(result.error);
      }
      await loadActions();
    },
    [actionWithdrawing, conn, loadActions],
  );

  const handleClearActions = useCallback(async () => {
    if (actionsClearing) return;
    if (!window.confirm("确定清空全部操作记录？此操作不可撤销。")) return;
    setActionsClearing(true);
    const result = await clearActions(conn);
    setActionsClearing(false);
    if (result.error) {
      setActionsError(result.error);
      return;
    }
    setActionsError(null);
    await loadActions();
  }, [actionsClearing, conn, loadActions]);

  const visibleActionGroups = useMemo(() => {
    if (!actions) return [];
    const filtered = actions.actions.filter((item) => actionMatchesFilter(item, actionFilter));
    return groupActionsByDay(filtered);
  }, [actions, actionFilter]);

  const loadToday = useCallback(async () => {
    todayAbortRef.current?.abort();
    const controller = new AbortController();
    todayAbortRef.current = controller;
    setTodayLoading(true);
    const result = await fetchToday(conn, controller.signal);
    if (controller.signal.aborted) return;
    setTodayLoading(false);
    if (result.data) {
      setToday(result.data);
      setTodayError(null);
    } else if (result.error) {
      setTodayError(result.error);
    }
  }, [conn]);

  const loadInbox = useCallback(async () => {
    inboxAbortRef.current?.abort();
    const controller = new AbortController();
    inboxAbortRef.current = controller;
    setInboxLoading(true);
    const result = await fetchInbox(conn, { folder: "INBOX", limit: 20 }, controller.signal);
    if (controller.signal.aborted) return;
    setInboxLoading(false);
    if (result.data) {
      setInbox(result.data);
      setInboxError(null);
    } else if (result.error) {
      setInboxError(result.error);
    }
  }, [conn]);

  const loadMail = useCallback(
    async (uid: number, folder: string, account: string) => {
      mailAbortRef.current?.abort();
      const controller = new AbortController();
      mailAbortRef.current = controller;
      setMailLoadingUid(uid);
      setMailError(null);
      const result = await fetchMailMessage(
        conn,
        uid,
        { folder, account },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      setMailLoadingUid(null);
      if (result.data) {
        setMailMessage(result.data);
        setMailError(null);
      } else if (result.error) {
        setMailError(result.error);
      }
    },
    [conn],
  );

  // 邮箱向导：切入页签时拉取一次服务商预设。
  useEffect(() => {
    if (tab !== "mail" || mailPresets) return;
    let cancelled = false;
    setMailPresetsLoading(true);
    void fetchMailPresets(conn).then((result) => {
      if (cancelled) return;
      setMailPresetsLoading(false);
      if (result.data) {
        setMailPresets(result.data);
        setMailPresetsError(null);
      } else if (result.error) {
        setMailPresetsError(result.error);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [tab, mailPresets, conn]);

  const loadMobilePair = useCallback(async () => {
    mobileAbortRef.current?.abort();
    const controller = new AbortController();
    mobileAbortRef.current = controller;
    setMobileLoading(true);
    setMobileError(null);
    const result = await fetchMobilePair(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMobileLoading(false);
    if (result.data) {
      setMobilePair(result.data);
      setMobileError(null);
    } else if (result.error) {
      setMobilePair(null);
      setMobileError(result.error);
    }
  }, [conn]);

  // 手机端页签：切入时拉取配对信息；离开时中止在途请求。
  useEffect(() => {
    if (tab === "mobile") {
      void loadMobilePair();
    } else {
      mobileAbortRef.current?.abort();
    }
  }, [tab, loadMobilePair]);

  const handleMailProviderChange = (value: string) => {
    setMailProvider(value);
    setMailFormError(null);
    setMailNotice(null);
    const preset = mailPresets?.[value];
    if (preset) {
      setMailImapHost(preset.imap_host);
      setMailImapPort(String(preset.imap_port));
      setMailSmtpHost(preset.smtp_host);
      setMailSmtpPort(String(preset.smtp_port));
    } else if (value === "other") {
      setMailImapHost("");
      setMailSmtpHost("");
      setMailImapPort("993");
      setMailSmtpPort("465");
    }
  };

  const buildMailDraft = (): MailAccountDraft => ({
    name: mailName.trim() || mailUser.trim(),
    provider: mailProvider,
    user: mailUser.trim(),
    pass: mailPass,
    imap_host: mailImapHost.trim(),
    imap_port: Number.parseInt(mailImapPort, 10) || 0,
    smtp_host: mailSmtpHost.trim(),
    smtp_port: Number.parseInt(mailSmtpPort, 10) || 0,
    ssl: mailSsl,
  });

  const handleTestMail = async () => {
    setMailTesting(true);
    setMailFormError(null);
    setMailNotice(null);
    const result = await testMailAccount(conn, buildMailDraft());
    setMailTesting(false);
    if (result.data) {
      setMailNotice(result.data.message);
    } else if (result.error) {
      setMailFormError(result.error);
    }
  };

  const handleSaveMail = async () => {
    setMailSaving(true);
    setMailFormError(null);
    setMailNotice(null);
    const result = await saveMailAccount(conn, buildMailDraft());
    setMailSaving(false);
    if (result.data) {
      setMailNotice(result.data.message);
      setMailPass("");
    } else if (result.error) {
      setMailFormError(result.error);
    }
  };

  const calendarWeek = useMemo(() => buildWeek(calendarWeekOffset), [calendarWeekOffset]);

  const loadCalendar = useCallback(async () => {
    calendarAbortRef.current?.abort();
    const controller = new AbortController();
    calendarAbortRef.current = controller;
    setCalendarLoading(true);
    const result = await fetchCalendar(
      conn,
      calendarWeek.mondayKey,
      calendarWeek.sundayKey,
      controller.signal,
    );
    if (controller.signal.aborted) return;
    setCalendarLoading(false);
    if (result.data) {
      setCalendar(result.data);
      setCalendarError(null);
    } else if (result.error) {
      setCalendarError(result.error);
    }
  }, [conn, calendarWeek.mondayKey, calendarWeek.sundayKey]);

  const loadWatches = useCallback(async () => {
    watchesAbortRef.current?.abort();
    const controller = new AbortController();
    watchesAbortRef.current = controller;
    setWatchesLoading(true);
    const result = await fetchWatches(conn, controller.signal);
    if (controller.signal.aborted) return;
    setWatchesLoading(false);
    if (result.data) {
      setWatches(result.data);
      setWatchesError(null);
    } else if (result.error) {
      setWatchesError(result.error);
    }
  }, [conn]);

  useEffect(() => {
    if (tab === "today") void loadToday();
    else todayAbortRef.current?.abort();
  }, [tab, loadToday]);

  useEffect(() => {
    if (tab === "inbox") void loadInbox();
    else {
      inboxAbortRef.current?.abort();
      mailAbortRef.current?.abort();
      setMailLoadingUid(null);
    }
  }, [tab, loadInbox]);

  useEffect(() => {
    if (tab === "calendar") void loadCalendar();
    else calendarAbortRef.current?.abort();
  }, [tab, loadCalendar]);

  useEffect(() => {
    if (tab === "watches") void loadWatches();
    else watchesAbortRef.current?.abort();
  }, [tab, loadWatches]);

  const handleDeleteSchedule = async (item: ScheduleItem) => {
    if (scheduleDeleting) return;
    const label = item.name.trim() || item.prompt.trim() || item.id;
    if (!window.confirm(`删除定时任务「${label}」？此操作不可撤销。`)) return;
    setScheduleDeleting(item.id);
    setSchedulesError(null);
    const result = await deleteSchedule(conn, item.id);
    setScheduleDeleting(null);
    if (result.error) {
      setSchedulesError(result.error);
      return;
    }
    await loadSchedules();
  };

  const loadMcp = useCallback(async () => {
    mcpAbortRef.current?.abort();
    const controller = new AbortController();
    mcpAbortRef.current = controller;
    setMcpLoading(true);
    const result = await fetchMcp(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMcpLoading(false);
    if (result.data) {
      setMcp(result.data);
      setMcpError(null);
    } else if (result.error) {
      setMcpError(result.error);
    }
  }, [conn]);

  const loadMcpServers = useCallback(async () => {
    mcpServersAbortRef.current?.abort();
    const controller = new AbortController();
    mcpServersAbortRef.current = controller;
    setMcpServersLoading(true);
    const result = await fetchMcpServers(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMcpServersLoading(false);
    if (result.data) {
      setMcpServers(result.data);
      setMcpServersError(null);
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  }, [conn]);

  // MCP 页签：每次切入拉一次状态与 mcp.json 配置。
  useEffect(() => {
    if (tab === "mcp") {
      void loadMcp();
      void loadMcpServers();
    } else {
      mcpAbortRef.current?.abort();
      mcpServersAbortRef.current?.abort();
    }
  }, [tab, loadMcp, loadMcpServers]);

  // 工具页签：切入时并行拉取工具清单与项目规则；离开时中止。
  useEffect(() => {
    if (tab !== "tools") {
      toolsAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    toolsAbortRef.current = controller;
    setToolsLoading(true);
    void fetchTools(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setToolsLoading(false);
      if (result.data) {
        setTools(result.data);
        setToolsError(null);
      } else if (result.error) {
        setToolsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  useEffect(() => {
    if (tab !== "tools") {
      rulesAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    rulesAbortRef.current = controller;
    setRulesLoading(true);
    void fetchRules(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setRulesLoading(false);
      if (result.data) {
        setRules(result.data);
        setRulesError(null);
      } else if (result.error) {
        setRulesError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // 记忆页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab !== "memory") {
      memoryAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    memoryAbortRef.current = controller;
    setMemoryLoading(true);
    setPrefSaved(false);
    setPrefError(null);
    setMemorySearch(null);
    setForgetMatches(null);
    setForgetNotice(null);
    void fetchMemory(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setMemoryLoading(false);
      if (result.data) {
        setMemory(result.data);
        setMemoryError(null);
        // 保存过程中不重置表单，避免覆盖用户正在编辑的内容。
        if (!prefSavingRef.current) setPrefDraft(draftFromPreferences(result.data.preferences));
      } else if (result.error) {
        setMemoryError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // F5：记忆页签同时拉取待确认规则；离开时中止。
  useEffect(() => {
    if (tab !== "memory") {
      ruleProposalsAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    ruleProposalsAbortRef.current = controller;
    setRuleProposalsError(null);
    setRuleProposalBusyId(null);
    void fetchRuleProposals(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      if (result.data) {
        setRuleProposals(result.data.proposals);
      } else if (result.error) {
        setRuleProposalsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // 检查点依赖真实会话：没有 sessionId 时不发请求，只显示提示。
  useEffect(() => {
    if (tab !== "memory") {
      checkpointAbortRef.current?.abort();
      return;
    }
    if (!sessionId) {
      checkpointAbortRef.current?.abort();
      setCheckpoints(null);
      setCheckpointsError(null);
      setCheckpointsLoading(false);
      setCheckpointNotice(null);
      return;
    }
    const controller = new AbortController();
    checkpointAbortRef.current = controller;
    setCheckpoints(null);
    setCheckpointsError(null);
    setCheckpointsLoading(true);
    setCheckpointNotice(null);
    void fetchCheckpoints(conn, sessionId, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setCheckpointsLoading(false);
      if (result.data) {
        setCheckpoints(result.data.checkpoints);
      } else if (result.error) {
        setCheckpointsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn, sessionId]);

  const changePreference = (key: PreferenceField, value: string) => {
    setPrefSaved(false);
    setPrefDraft((prev) => ({ ...prev, [key]: value }));
  };

  // PATCH /api/preferences：成功时把返回值合并进记忆，并只回填用户没再改过的字段。
  // M13：确认推断事实（POST /api/memory/{id}/confirm）。
  const handleConfirmFact = async (fact: MemoryFact) => {
    if (memoryBusyId) return;
    setMemoryBusyId(fact.id);
    setMemoryError(null);
    const result = await confirmMemoryFact(conn, fact.id);
    setMemoryBusyId(null);
    if (result.data) {
      const updated = result.data.fact ?? { ...fact, inferred: false };
      setMemory((prev) =>
        prev
          ? { ...prev, facts: prev.facts.map((item) => (item.id === fact.id ? updated : item)) }
          : prev,
      );
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // M13：删除事实（DELETE /api/memory/{id}）。
  const handleDeleteFact = async (fact: MemoryFact) => {
    if (memoryBusyId) return;
    setMemoryBusyId(fact.id);
    setMemoryError(null);
    const result = await deleteMemoryFact(conn, fact.id);
    setMemoryBusyId(null);
    if (result.data) {
      setMemory((prev) =>
        prev ? { ...prev, facts: prev.facts.filter((item) => item.id !== fact.id) } : prev,
      );
      setMemorySearch((prev) =>
        prev ? { ...prev, facts: prev.facts.filter((item) => item.id !== fact.id) } : prev,
      );
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // F4：预览技能安装（POST /api/skills/install；只读，不落盘）。
  const handlePreviewSkillInstall = async () => {
    const source = skillInstallSource.trim();
    if (!source || skillInstallBusy) return;
    setSkillInstallBusy(true);
    setSkillInstallError(null);
    setSkillInstallNotice(null);
    const result = await previewSkillInstall(conn, source);
    setSkillInstallBusy(false);
    if (result.data) {
      setSkillInstallPreview(result.data);
    } else {
      setSkillInstallPreview(null);
      if (result.error) setSkillInstallError(result.error);
    }
  };

  // F4：用户确认后才真正安装（POST /api/skills/install/confirm）。
  const handleConfirmSkillInstall = async () => {
    if (!skillInstallPreview || skillInstallBusy) return;
    setSkillInstallBusy(true);
    setSkillInstallError(null);
    const result = await confirmSkillInstall(conn, skillInstallPreview.token);
    setSkillInstallBusy(false);
    if (result.data?.ok) {
      setSkillInstallPreview(null);
      setSkillInstallSource("");
      setSkillInstallNotice(`已安装技能 ${result.data.name}`);
      const refreshed = await fetchTools(conn);
      if (refreshed.data) {
        setTools(refreshed.data);
        setToolsError(null);
      } else if (refreshed.error) {
        setToolsError(refreshed.error);
      }
    } else if (result.error) {
      setSkillInstallError(result.error);
    }
  };

  // F4：移除用户目录下已安装的技能（POST /api/skills/remove）。
  const handleRemoveSkill = async (name: string) => {
    if (skillRemoving) return;
    setSkillRemoving(name);
    setSkillInstallError(null);
    setSkillInstallNotice(null);
    const result = await removeSkill(conn, name);
    setSkillRemoving(null);
    if (result.data?.ok) {
      setSkillInstallNotice(`已移除技能 ${result.data.name}`);
      const refreshed = await fetchTools(conn);
      if (refreshed.data) {
        setTools(refreshed.data);
        setToolsError(null);
      } else if (refreshed.error) {
        setToolsError(refreshed.error);
      }
    } else if (result.error) {
      setSkillInstallError(result.error);
    }
  };

  // F5：保存一条待确认规则（POST /api/rule-proposals/{id}/save）。
  const handleSaveRuleProposal = async (proposal: RuleProposal) => {
    if (ruleProposalBusyId) return;
    setRuleProposalBusyId(proposal.id);
    setRuleProposalsError(null);
    const result = await saveRuleProposal(conn, proposal.id);
    setRuleProposalBusyId(null);
    if (result.data?.ok) {
      setRuleProposals((prev) => (prev ? prev.filter((item) => item.id !== proposal.id) : prev));
    } else if (result.error) {
      setRuleProposalsError(result.error);
    }
  };

  // F5：忽略一条待确认规则（POST /api/rule-proposals/{id}/dismiss）。
  const handleDismissRuleProposal = async (proposal: RuleProposal) => {
    if (ruleProposalBusyId) return;
    setRuleProposalBusyId(proposal.id);
    setRuleProposalsError(null);
    const result = await dismissRuleProposal(conn, proposal.id);
    setRuleProposalBusyId(null);
    if (result.data?.ok) {
      setRuleProposals((prev) => (prev ? prev.filter((item) => item.id !== proposal.id) : prev));
    } else if (result.error) {
      setRuleProposalsError(result.error);
    }
  };

  // F3：按关键词搜索记忆（GET /api/memory?q=），命中结果替代事实列表展示。
  const runMemorySearch = async () => {
    const q = memoryQuery.trim();
    if (!q) {
      setMemorySearch(null);
      return;
    }
    setMemorySearching(true);
    setMemoryError(null);
    const result = await fetchMemory(conn, undefined, q);
    setMemorySearching(false);
    if (result.data) {
      setMemorySearch({ query: q, facts: result.data.facts });
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // F3：「忘掉…」第一步：只列出命中的全部事实，等待二次确认。
  const handleFindForgetMatches = async () => {
    const q = forgetQuery.trim();
    if (!q || forgetting) return;
    setMemoryError(null);
    setForgetNotice(null);
    const result = await fetchMemory(conn, undefined, q);
    if (result.data) {
      setForgetMatches({ query: q, facts: result.data.facts });
    } else if (result.error) {
      setForgetMatches(null);
      setMemoryError(result.error);
    }
  };

  // F3：「忘掉…」第二步：确认后逐条 DELETE，再按同一关键词检索确认为空。
  const handleConfirmForget = async () => {
    if (!forgetMatches || forgetting) return;
    const { query, facts: hits } = forgetMatches;
    if (hits.length === 0) return;
    setForgetting(true);
    setMemoryError(null);
    const deletedIds: string[] = [];
    for (const fact of hits) {
      const result = await deleteMemoryFact(conn, fact.id);
      if (result.data) deletedIds.push(fact.id);
      else if (result.error) setMemoryError(result.error);
    }
    if (deletedIds.length > 0) {
      setMemory((prev) =>
        prev
          ? { ...prev, facts: prev.facts.filter((item) => !deletedIds.includes(item.id)) }
          : prev,
      );
      setMemorySearch((prev) =>
        prev
          ? { ...prev, facts: prev.facts.filter((item) => !deletedIds.includes(item.id)) }
          : prev,
      );
    }
    const recheck = await fetchMemory(conn, undefined, query);
    setForgetting(false);
    if (recheck.data) {
      setForgetMatches({ query, facts: recheck.data.facts });
      if (recheck.data.facts.length === 0) {
        setForgetNotice(`已忘掉 ${deletedIds.length} 条事实，再检索为空。`);
      } else if (deletedIds.length > 0) {
        setForgetNotice(
          `已忘掉 ${deletedIds.length} 条，仍有 ${recheck.data.facts.length} 条命中。`,
        );
      }
    } else if (recheck.error) {
      setMemoryError(recheck.error);
    }
  };

  const handleSavePreferences = async () => {
    if (prefSaving) return;
    const snapshot = prefDraft;
    prefSavingRef.current = true;
    setPrefSaving(true);
    setPrefSaved(false);
    setPrefError(null);
    const result = await savePreferences(conn, buildPreferencesPatch(snapshot));
    prefSavingRef.current = false;
    setPrefSaving(false);
    if (result.data) {
      const saved = result.data;
      setMemory((prev) => (prev ? { ...prev, preferences: { ...prev.preferences, ...saved } } : prev));
      setPrefDraft((prev) => {
        const next = { ...prev };
        for (const key of PREFERENCE_FIELDS) {
          if (prev[key] !== snapshot[key]) continue;
          const value = saved[key];
          if (typeof value === "string") next[key] = value;
        }
        return next;
      });
      setPrefSaved(true);
    } else if (result.error) {
      setPrefError(result.error);
    }
  };

  const handleCreateCheckpoint = async () => {
    const label = checkpointLabel.trim();
    if (!label || checkpointCreating || !sessionId) return;
    setCheckpointCreating(true);
    setCheckpointsError(null);
    setCheckpointNotice(null);
    const result = await createCheckpoint(conn, sessionId, label);
    setCheckpointCreating(false);
    const created = result.data;
    if (created) {
      setCheckpoints((prev) => (prev ? [...prev, created] : [created]));
      setCheckpointLabel("");
      setCheckpointNotice("检查点已创建");
    } else if (result.error) {
      setCheckpointsError(result.error);
    }
  };

  // 恢复后由 daemon 截断事件日志；整页刷新才能据此重建对话与状态。
  const handleRestoreCheckpoint = async (checkpoint: Checkpoint) => {
    if (!sessionId || checkpointRestoring) return;
    const label = checkpoint.label || checkpoint.id;
    if (!window.confirm(`恢复到检查点「${label}」？当前对话将从该检查点重建。`)) return;
    setCheckpointRestoring(checkpoint.id);
    setCheckpointsError(null);
    setCheckpointNotice(null);
    const result = await restoreCheckpoint(conn, sessionId, checkpoint.id);
    if (result.error) {
      setCheckpointRestoring(null);
      setCheckpointsError(result.error);
      return;
    }
    setCheckpointRestoring(null);
    setCheckpointNotice(`已恢复到检查点「${label}」，正在刷新…`);
    (reloadPage ?? (() => window.location.reload()))();
  };

  const handleReload = async () => {
    if (reloading) return;
    setReloading(true);
    const result = await reloadMcp(conn);
    setReloading(false);
    if (result.data) {
      setMcp(result.data);
      setMcpError(null);
    } else if (result.error) {
      setMcpError(result.error);
    }
  };

  const handleCreateMcpServer = async () => {
    if (mcpFormSaving) return;
    const name = mcpFormName.trim();
    if (!name) {
      setMcpFormError("请填写 server 名称");
      return;
    }
    const stdio = mcpFormTransport === "stdio";
    if (stdio && !mcpFormCommand.trim()) {
      setMcpFormError("请填写 stdio 命令");
      return;
    }
    if (!stdio && !mcpFormUrl.trim()) {
      setMcpFormError("请填写 http URL");
      return;
    }
    setMcpFormSaving(true);
    setMcpFormError(null);
    const result = await createMcpServer(
      conn,
      stdio
        ? {
            name,
            transport: "stdio",
            command: mcpFormCommand.trim(),
            args: mcpFormArgs.split(/\s+/).filter(Boolean),
          }
        : { name, transport: "http", url: mcpFormUrl.trim() },
    );
    setMcpFormSaving(false);
    if (result.data) {
      setMcpFormName("");
      setMcpFormCommand("");
      setMcpFormArgs("");
      setMcpFormUrl("");
      await loadMcpServers();
    } else if (result.error) {
      setMcpFormError(result.error);
    }
  };

  const handleDeleteMcpServer = async (name: string) => {
    const result = await deleteMcpServer(conn, name);
    if (result.data) {
      setMcpTestResults((prev) => {
        const next = { ...prev };
        delete next[name];
        return next;
      });
      await loadMcpServers();
      await loadMcp();
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  };

  const handleTestMcpServer = async (name: string) => {
    if (mcpTesting !== null) return;
    setMcpTesting(name);
    setMcpServersError(null);
    const result = await testMcpServer(conn, name);
    setMcpTesting(null);
    if (result.data) {
      setMcpTestResults((prev) => ({ ...prev, [name]: result.data! }));
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  };

  const loadLogs = useCallback(
    async (name: LogName) => {
      logAbortRef.current?.abort();
      const controller = new AbortController();
      logAbortRef.current = controller;
      setLogsLoading(true);
      const result = await fetchLogs(conn, name, controller.signal);
      if (controller.signal.aborted) return;
      setLogsLoading(false);
      if (result.data) {
        setLogs(result.data);
        setLogsError(null);
      } else if (result.error) {
        setLogsError(result.error);
      }
    },
    [conn],
  );

  // 日志页签：切换类型或切入页签时拉取；离开页签中止在途请求。
  useEffect(() => {
    if (tab === "logs") void loadLogs(logName);
    else logAbortRef.current?.abort();
  }, [tab, logName, loadLogs]);

  const loadDiagnostics = useCallback(async () => {
    diagnosticsAbortRef.current?.abort();
    const controller = new AbortController();
    diagnosticsAbortRef.current = controller;
    setDiagnosticsLoading(true);
    const result = await fetchDiagnostics(conn, controller.signal);
    if (controller.signal.aborted) return;
    setDiagnosticsLoading(false);
    if (result.data) {
      setDiagnostics(result.data);
      setDiagnosticsError(null);
    } else if (result.error) {
      setDiagnosticsError(result.error);
    }
  }, [conn]);

  // 诊断页签：切入时拉取一次，只在用户点「刷新」时重取；离开时中止。
  useEffect(() => {
    if (tab === "diagnostics") void loadDiagnostics();
    else diagnosticsAbortRef.current?.abort();
  }, [tab, loadDiagnostics]);

  // 卸载 / 关闭：中止在途请求（任务轮询由上面的清理负责）。
  useEffect(
    () => () => {
      mcpAbortRef.current?.abort();
      logAbortRef.current?.abort();
      toolsAbortRef.current?.abort();
      rulesAbortRef.current?.abort();
      memoryAbortRef.current?.abort();
      checkpointAbortRef.current?.abort();
      diagnosticsAbortRef.current?.abort();
      schedulesAbortRef.current?.abort();
      todayAbortRef.current?.abort();
      inboxAbortRef.current?.abort();
      mailAbortRef.current?.abort();
      calendarAbortRef.current?.abort();
      watchesAbortRef.current?.abort();
    },
    [],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const changeLogName = (name: LogName) => {
    setLogs(null);
    setLogsError(null);
    setLogName(name);
  };

  const toggleRunTools = (id: string) => {
    setExpandedRunTools((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <div className="ops-overlay" onMouseDown={onClose}>
      <section
        className="ops-drawer"
        role="dialog"
        aria-label="运维面板"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <header className="ops-head">
          <h2>运维面板</h2>
          <button type="button" className="ops-close" onClick={onClose} aria-label="关闭运维面板">
            ×
          </button>
        </header>

        <nav className="ops-tabs" role="tablist">
          {TABS.map((item) => (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={tab === item.id}
              className={tab === item.id ? "active" : ""}
              onClick={() => setTab(item.id)}
            >
              {item.label}
            </button>
          ))}
        </nav>

        <div className="ops-body">
          {tab === "tasks" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {tasks ? `${tasks.tasks.length} 条 · ${tasks.active} 个进行中` : "加载中…"}
                </span>
                <span className="ops-meta dim">每 2 秒刷新</span>
              </div>
              {tasksError && (
                <div className="ops-error" role="alert">
                  {tasksError}
                </div>
              )}
              {tasks && tasks.tasks.length === 0 && <div className="ops-empty">暂无后台任务。</div>}
              <ul className="task-list">
                {tasks?.tasks.map((t) => (
                  <li key={t.id} className="task-item" data-status={t.status}>
                    <div className="task-head">
                      <span className="task-id" title={t.id}>
                        {t.id}
                      </span>
                      <span className="task-status">{TASK_STATUS_LABELS[t.status] ?? t.status}</span>
                      <span className="task-duration">{formatSeconds(t.durationS)}</span>
                      {t.exitCode != null && <span className="task-exit">exit {t.exitCode}</span>}
                    </div>
                    <div className="task-command" title={t.command}>
                      {redactSecrets(t.command)}
                    </div>
                    {t.error && <div className="task-error">{redactSecrets(t.error)}</div>}
                    {t.output && <pre className="task-output">{redactSecrets(t.output)}</pre>}
                  </li>
                ))}
              </ul>

              {sessionId && (
                <section className="ops-group">
                  <h3 className="ops-group-title">最近运行</h3>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      {runs ? `${runs.runs.length} 条（最新在前）` : "加载中…"}
                    </span>
                    <span className="ops-meta dim">turns 持久化</span>
                  </div>
                  {runsError && (
                    <div className="ops-error" role="alert">
                      {runsError}
                    </div>
                  )}
                  {runs && runs.runs.length === 0 && (
                    <div className="ops-empty">暂无运行记录。</div>
                  )}
                  <ul className="task-list">
                    {runs?.runs.map((run) => {
                      const outcome = classifyRunOutcome(run);
                      const expanded = expandedRunTools.has(run.id);
                      const visibleTools = expanded
                        ? run.tools
                        : run.tools.slice(0, RUN_TOOL_PILL_LIMIT);
                      const hiddenTools = Math.max(
                        0,
                        run.tools.length - RUN_TOOL_PILL_LIMIT,
                      );
                      const startedAt =
                        run.startedAt != null && run.startedAt > 0
                          ? run.startedAt
                          : null;
                      const duration =
                        run.finishedAt != null && run.startedAt != null
                          ? run.finishedAt - run.startedAt
                          : null;
                      return (
                        <li
                          key={run.id}
                          className="task-item run-item"
                          data-status={run.status}
                          data-run-id={run.id}
                        >
                          <div className="task-head">
                            <span className="task-id" title={run.id}>
                              {run.id}
                            </span>
                            {!run.fingerprintKnown && (
                              <span
                                className="task-exit"
                                title="该回合没有请求指纹，无法核对请求内容；同一 requestId 的重发按幂等返回旧回合"
                              >
                                旧记录（无法核对请求内容）
                              </span>
                            )}
                            <span className="task-status">
                              {RUN_STATUS_LABELS[run.status] ?? run.status}
                            </span>
                            <span
                              className="task-duration"
                              title={`开始时间 ${formatClock(startedAt)}（本地时区）`}
                            >
                              {formatClock(startedAt)} · {formatSeconds(duration)}
                            </span>
                            <span
                              className="task-exit"
                              data-outcome={outcome}
                              title="运行结果分类"
                            >
                              {outcome}
                            </span>
                            <span className="task-exit">
                              工具 {run.budget.used}
                              {run.budget.limit != null ? `/${run.budget.limit}` : ""}
                            </span>
                          </div>
                          <div className="task-command" title={run.prompt}>
                            {redactSecrets(run.prompt)}
                          </div>
                          <div
                            className="run-tools"
                            data-run-tools={run.id}
                            style={RUN_TOOLS_ROW_STYLE}
                            title={
                              run.tools.length > 0
                                ? `工具序列：${run.tools.join(" → ")}`
                                : "无工具调用"
                            }
                          >
                            {run.tools.length === 0 ? (
                              <span className="ops-meta dim">无工具</span>
                            ) : (
                              <>
                                {visibleTools.map((name, index) => (
                                  <span
                                    key={`${name}-${index}`}
                                    className="run-tool-pill"
                                    style={RUN_TOOL_PILL_STYLE}
                                    title={name}
                                  >
                                    {redactSecrets(name)}
                                  </span>
                                ))}
                                {hiddenTools > 0 && (
                                  <button
                                    type="button"
                                    className="ops-btn"
                                    style={RUN_TOOL_MORE_STYLE}
                                    onClick={() => toggleRunTools(run.id)}
                                    title={
                                      expanded
                                        ? "收起工具序列"
                                        : `展开其余 ${hiddenTools} 个工具`
                                    }
                                  >
                                    {expanded ? "收起" : `+${hiddenTools}`}
                                  </button>
                                )}
                              </>
                            )}
                          </div>
                          {run.error && (
                            <div className="task-error">{redactSecrets(run.error)}</div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              )}
            </div>
          )}

          {tab === "schedules" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {schedules
                    ? `${schedules.schedules.length} 个定时任务`
                    : schedulesLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadSchedules()}
                  disabled={schedulesLoading}
                >
                  {schedulesLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {schedulesError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(schedulesError)}
                </div>
              )}
              {schedules && schedules.schedules.length === 0 && (
                <div className="ops-empty">暂无定时任务。</div>
              )}
              <ul className="task-list">
                {schedules?.schedules.map((item) => {
                  const label = item.name.trim() || item.prompt.trim() || item.id;
                  const result = item.lastResult ? redactSecrets(item.lastResult) : "暂无结果";
                  return (
                    <li
                      key={item.id}
                      className="task-item schedule-item"
                      data-schedule-id={item.id}
                      data-enabled={item.enabled ? "true" : "false"}
                    >
                      <div className="task-head">
                        <span className="task-command" title={item.prompt}>
                          {redactSecrets(label)}
                        </span>
                        {item.createdBy === "agent" && (
                          <span
                            className="task-badge schedule-agent-badge"
                            data-created-by="agent"
                          >
                            由助手创建
                          </span>
                        )}
                        <span className="task-status">{item.enabled ? "已启用" : "已停用"}</span>
                        <button
                          type="button"
                          className="ops-btn"
                          aria-label={`删除定时任务 ${label}`}
                          disabled={scheduleDeleting === item.id}
                          onClick={() => void handleDeleteSchedule(item)}
                        >
                          {scheduleDeleting === item.id ? "删除中…" : "删除"}
                        </button>
                      </div>
                      <div className="ops-meta">Cron：{item.cron}</div>
                      <div className="ops-meta">下次运行：{formatDateTime(item.nextRunAt)}</div>
                      <div className="ops-meta">
                        最近结果：{result}
                        {item.lastResultAt != null
                          ? `（${formatDateTime(item.lastResultAt)}）`
                          : ""}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          {tab === "actions" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {actions
                    ? `${actions.actions.length} 条操作记录 · 保留 90 天`
                    : actionsLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadActions()}
                  disabled={actionsLoading}
                >
                  {actionsLoading ? "刷新中…" : "刷新"}
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleClearActions()}
                  disabled={actionsClearing}
                >
                  {actionsClearing ? "清空中…" : "清空操作记录"}
                </button>
              </div>
              <div className="action-filters" role="group" aria-label="按类型筛选">
                {ACTION_FILTERS.map((filter) => (
                  <button
                    key={filter.id}
                    type="button"
                    className={`ops-btn${actionFilter === filter.id ? " active" : ""}`}
                    data-capability={filter.id}
                    aria-pressed={actionFilter === filter.id}
                    onClick={() => setActionFilter(filter.id)}
                  >
                    {filter.label}
                  </button>
                ))}
              </div>
              {actionsError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(actionsError)}
                </div>
              )}
              {actions && actions.actions.length === 0 && (
                <div className="ops-empty">暂无操作记录。</div>
              )}
              {actions && actions.actions.length > 0 && visibleActionGroups.length === 0 && (
                <div className="ops-empty">该类型下暂无操作记录。</div>
              )}
              {visibleActionGroups.map((group) => (
                <section className="action-day" data-day={group.day} key={group.day}>
                  <h3 className="ops-group-title">
                    {group.day}（{group.items.length} 条）
                  </h3>
                  <ul className="task-list">
                    {group.items.map((item: ActionItem) => {
                      const caps = Array.from(
                        new Set(
                          item.capabilities.map((cap) => ACTION_CAPABILITY_LABELS[cap] ?? cap),
                        ),
                      );
                      return (
                        <li
                          key={item.id}
                          className="task-item action-item"
                          data-action-id={item.id}
                          data-result={item.result}
                        >
                          <div className="task-head">
                            <span className="task-duration">{formatClock(item.ts)}</span>
                            <span className="task-status">{item.tool}</span>
                            {caps.length > 0 && (
                              <span className="task-exit">{caps.join("/")}</span>
                            )}
                            <span className="task-status">
                              {ACTION_RESULT_LABELS[item.result] ?? "失败"}
                            </span>
                            {item.approvedBy === "user" && (
                              <span className="task-exit">已批准</span>
                            )}
                            {item.queueId && (
                              <button
                                type="button"
                                className="ops-btn action-withdraw"
                                disabled={actionWithdrawing === item.queueId}
                                onClick={() => void handleWithdrawAction(item)}
                              >
                                {actionWithdrawing === item.queueId ? "撤回中…" : "撤回"}
                              </button>
                            )}
                            {item.sessionId && onSelectSession && (
                              <button
                                type="button"
                                className="ops-btn action-jump"
                                onClick={() => onSelectSession(item.sessionId as string)}
                              >
                                跳到会话
                              </button>
                            )}
                          </div>
                          <div className="task-command">{redactSecrets(item.summary)}</div>
                          {item.target && (
                            <div className="ops-meta">目标：{redactSecrets(item.target)}</div>
                          )}
                          {item.sessionId && (
                            <div className="ops-meta dim">会话：{item.sessionId}</div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ))}
            </div>
          )}

          {tab === "today" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {today
                    ? `${today.date} · 待办 ${today.counts.todos} · 日程 ${today.counts.events} · 未读 ${today.counts.unread}`
                    : todayLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadToday()}
                  disabled={todayLoading}
                >
                  {todayLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {todayError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(todayError)}
                </div>
              )}
              {today && today.topActions.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">今天最该做</h3>
                  <ul className="task-list" data-today-actions>
                    {today.topActions.map((action, index) => (
                      <li key={`${index}-${action}`} className="task-item">
                        {redactSecrets(action)}
                      </li>
                    ))}
                  </ul>
                </section>
              )}
              {today && (
                <pre className="readonly-text" data-today-text>
                  {redactSecrets(today.narrative || today.text || "暂无今日摘要。")}
                </pre>
              )}
            </div>
          )}

          {tab === "inbox" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {inbox
                    ? `${inbox.account || "邮箱"} · ${inbox.folder} · ${inbox.messages.length} 封`
                    : inboxLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadInbox()}
                  disabled={inboxLoading}
                >
                  {inboxLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {inboxError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(inboxError)}
                </div>
              )}
              {inbox && inbox.messages.length === 0 && (
                <div className="ops-empty">收件箱为空。</div>
              )}
              <ul className="task-list">
                {inbox?.messages.map((message) => (
                  <li key={message.uid} className="task-item" data-uid={message.uid}>
                    <div className="task-head">
                      <span className="task-command">
                        {redactSecrets(message.subject || "（无主题）")}
                      </span>
                      <span className="task-status">{message.seen ? "已读" : "未读"}</span>
                      <button
                        type="button"
                        className="ops-btn"
                        disabled={mailLoadingUid === message.uid}
                        onClick={() =>
                          void loadMail(message.uid, inbox.folder, inbox.account)
                        }
                      >
                        {mailLoadingUid === message.uid ? "读取中…" : "读信"}
                      </button>
                    </div>
                    <div className="ops-meta">
                      发件人：{redactSecrets(message.from)} · {message.date}
                    </div>
                  </li>
                ))}
              </ul>
              {mailError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailError)}
                </div>
              )}
              {mailMessage && (
                <section className="ops-group" data-mail-read>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      邮件 uid={mailMessage.uid} · 只读
                    </span>
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => onDraftReply?.(buildDraftReplyPrompt(mailMessage))}
                    >
                      让 agent 起草回复
                    </button>
                  </div>
                  <div className="task-head">
                    <span className="task-command">
                      {redactSecrets(mailMessage.subject || "（无主题）")}
                    </span>
                  </div>
                  <div className="ops-meta">
                    发件人：{redactSecrets(mailMessage.from)}
                    {mailMessage.to ? ` · 收件人：${redactSecrets(mailMessage.to)}` : ""}
                  </div>
                  <div className="ops-meta">日期：{redactSecrets(mailMessage.date)}</div>
                  <pre className="readonly-text">
                    {redactSecrets(mailMessage.text || "（无正文）")}
                  </pre>
                  {mailMessage.truncated && (
                    <div className="ops-meta dim">正文过长，已截断。</div>
                  )}
                </section>
              )}
            </div>
          )}

          {tab === "mail" && (
            <div className="ops-section" data-mail-wizard>
              <div className="ops-toolbar">
                <span className="ops-meta">
                  添加邮箱账号：授权码只存入系统凭据库，配置里只保存 secret:// 引用。
                </span>
              </div>
              <div className="ops-hint" data-mail-delay-hint>
                发信撤回窗口：环境变量 MAIL_SEND_DELAY_SECONDS（桌面端推荐 30 秒，默认 0 = 立即发送）；
                大于 0 时可在通知和操作记录中撤回待发邮件。
              </div>
              {mailPresetsError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailPresetsError)}
                </div>
              )}
              <div className="ops-group">
                <label className="ops-meta">
                  账号名称
                  <input
                    name="name"
                    className="ops-search"
                    value={mailName}
                    placeholder="例如 163 工作邮箱"
                    onChange={(e) => setMailName(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  服务商
                  <select
                    name="provider"
                    className="ops-search"
                    value={mailProvider}
                    onChange={(e) => handleMailProviderChange(e.target.value)}
                  >
                    <option value="">{mailPresetsLoading ? "加载中…" : "请选择服务商"}</option>
                    {Object.keys(mailPresets ?? {}).map((key) => (
                      <option key={key} value={key}>
                        {MAIL_PROVIDER_LABELS[key] ?? key}
                      </option>
                    ))}
                    <option value="other">其他</option>
                  </select>
                </label>
                {mailProvider && (
                  <div className="ops-hint" data-mail-hint>
                    {mailProvider === "other"
                      ? "填写 IMAP / SMTP 服务器与端口（常用 993 / 465，STARTTLS 用 587）"
                      : mailPresets?.[mailProvider]?.hint ?? ""}
                  </div>
                )}
                <label className="ops-meta">
                  邮箱地址
                  <input
                    name="user"
                    className="ops-search"
                    value={mailUser}
                    placeholder="name@example.com"
                    onChange={(e) => setMailUser(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  授权码
                  <input
                    name="pass"
                    className="ops-search"
                    type="password"
                    value={mailPass}
                    autoComplete="off"
                    onChange={(e) => setMailPass(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  IMAP 服务器
                  <input
                    name="imap_host"
                    className="ops-search"
                    value={mailImapHost}
                    onChange={(e) => setMailImapHost(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  IMAP 端口
                  <input
                    name="imap_port"
                    className="ops-search"
                    value={mailImapPort}
                    onChange={(e) => setMailImapPort(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  SMTP 服务器
                  <input
                    name="smtp_host"
                    className="ops-search"
                    value={mailSmtpHost}
                    onChange={(e) => setMailSmtpHost(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  SMTP 端口
                  <input
                    name="smtp_port"
                    className="ops-search"
                    value={mailSmtpPort}
                    onChange={(e) => setMailSmtpPort(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  <input
                    name="ssl"
                    type="checkbox"
                    checked={mailSsl}
                    onChange={(e) => setMailSsl(e.target.checked)}
                  />
                  使用 SSL/TLS
                </label>
              </div>
              <div className="ops-toolbar">
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleTestMail()}
                  disabled={mailTesting}
                >
                  {mailTesting ? "测试中…" : "测试连接"}
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleSaveMail()}
                  disabled={mailSaving}
                >
                  {mailSaving ? "保存中…" : "保存"}
                </button>
              </div>
              {mailFormError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailFormError)}
                </div>
              )}
              {mailNotice && (
                <div className="ops-meta" data-mail-notice>
                  {redactSecrets(mailNotice)}
                </div>
              )}
            </div>
          )}

          {tab === "mobile" && (
            <div className="ops-section" data-mobile-pair>
              <div className="ops-toolbar">
                <span className="ops-meta">
                  手机端是局域网只读页面：需设置 MOBILE_ENABLED=1 并确保手机与电脑在同一 Tailscale 网络。
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadMobilePair()}
                  disabled={mobileLoading}
                >
                  {mobileLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {mobileError && (
                <div className="ops-error" role="alert" data-mobile-error>
                  {redactSecrets(mobileError)}
                </div>
              )}
              {mobileLoading && !mobilePair && !mobileError && (
                <div className="ops-empty">加载中…</div>
              )}
              {mobilePair && mobileQr && (
                <div className="ops-group">
                  <div className="ops-meta" data-mobile-address>
                    {mobilePair.isTailscale ? "Tailscale 地址" : "访问地址"}：
                    {mobilePair.address}
                  </div>
                  <div className="mobile-qr" data-mobile-qr>
                    <svg
                      role="img"
                      aria-label="手机端配对二维码"
                      data-qr-url={mobilePair.url}
                      viewBox={mobileQr.viewBox}
                      width={220}
                      height={220}
                      shapeRendering="crispEdges"
                    >
                      <rect width="100%" height="100%" fill="#ffffff" />
                      <path d={mobileQr.path} fill="#000000" />
                    </svg>
                  </div>
                  <div className="ops-hint">
                    用手机扫描二维码打开只读手机端（审批仍在手机上操作，敏感信息只在配对链接内）。
                  </div>
                </div>
              )}
            </div>
          )}

          {tab === "calendar" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {calendarWeek.label}
                  {calendar
                    ? ` · ${calendar.events.length} 条日程`
                    : calendarLoading
                      ? " · 加载中…"
                      : ""}
                </span>
                <span className="ops-btn-row">
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset((offset) => offset - 1)}
                  >
                    上一周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset(0)}
                  >
                    本周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset((offset) => offset + 1)}
                  >
                    下一周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void loadCalendar()}
                    disabled={calendarLoading}
                  >
                    {calendarLoading ? "刷新中…" : "刷新"}
                  </button>
                </span>
              </div>
              {calendarError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(calendarError)}
                </div>
              )}
              <div className="week-grid">
                {calendarWeek.days.map((day) => {
                  const dayEvents = (calendar?.events ?? []).filter(
                    (event) => calendarEventDate(event.start) === day.key,
                  );
                  return (
                    <section
                      key={day.key}
                      className="week-day"
                      data-calendar-date={day.key}
                    >
                      <h3 className="week-day-title">
                        {day.monthDay} {day.weekday}
                      </h3>
                      {dayEvents.length === 0 ? (
                        <div className="ops-meta dim">无日程</div>
                      ) : (
                        <ul className="task-list">
                          {dayEvents.map((event, index) => (
                            <li
                              key={`${day.key}-${event.id || index}`}
                              className="task-item"
                              data-event-id={event.id}
                            >
                              <div className="task-head">
                                <span className="task-command">
                                  {redactSecrets(event.title || "（无标题）")}
                                </span>
                                <span className="task-status">
                                  {calendarEventTime(event) || "时间未知"}
                                </span>
                              </div>
                              {event.location && (
                                <div className="ops-meta">
                                  {redactSecrets(event.location)}
                                </div>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </section>
                  );
                })}
              </div>
            </div>
          )}

          {tab === "watches" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {watches
                    ? `${watches.watches.length} 个监控项`
                    : watchesLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadWatches()}
                  disabled={watchesLoading}
                >
                  {watchesLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {watchesError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(watchesError)}
                </div>
              )}
              {watches && watches.watches.length === 0 && (
                <div className="ops-empty">暂无监控项。</div>
              )}
              <ul className="task-list">
                {watches?.watches.map((item) => (
                  <li key={item.id} className="task-item" data-watch-id={item.id}>
                    <div className="task-head">
                      <span className="task-command">{redactSecrets(item.kind)}</span>
                      <span className="task-status">{item.enabled ? "已启用" : "已停用"}</span>
                    </div>
                    <div className="ops-meta">目标：{redactSecrets(item.target)}</div>
                    {item.note && (
                      <div className="ops-meta">备注：{redactSecrets(item.note)}</div>
                    )}
                    <div className="ops-meta">
                      最近状态：{redactSecrets(item.lastState || "—")}
                      {item.lastChanged ? `（${redactSecrets(item.lastChanged)}）` : ""}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {tab === "mcp" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {mcp
                    ? mcp.enabled
                      ? `已启用 · ${mcp.servers.length} 个 server · ${mcp.toolCount} 个工具 · ${mcp.promptCount} 个 prompt`
                      : "未配置 MCP server"
                    : mcpLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button type="button" className="ops-btn" onClick={() => void handleReload()} disabled={reloading}>
                  {reloading ? "重载中…" : "重新加载"}
                </button>
              </div>
              {mcpError && (
                <div className="ops-error" role="alert">
                  {mcpError}
                </div>
              )}
              {mcp && mcp.errors.length > 0 && (
                <ul className="mcp-errors">
                  {mcp.errors.map((line) => (
                    <li key={line}>{redactSecrets(line)}</li>
                  ))}
                </ul>
              )}
              {mcp && mcp.servers.length === 0 && <div className="ops-empty">没有已配置的 MCP server。</div>}
              <ul className="mcp-list">
                {mcp?.servers.map((s) => (
                  <li key={s.name} className="mcp-item" data-status={s.status}>
                    <div className="mcp-head">
                      <span className="mcp-name">{s.name}</span>
                      <span className="mcp-status">{MCP_STATUS_LABELS[s.status] ?? s.status}</span>
                    </div>
                    <div className="mcp-meta">
                      工具 {s.tools.length} · Prompts {s.promptCount}
                    </div>
                    {s.tools.length > 0 && <div className="mcp-tools">工具：{s.tools.join("、")}</div>}
                    {s.prompts.length > 0 && <div className="mcp-tools">prompts：{s.prompts.join("、")}</div>}
                    {s.error && <div className="task-error">{redactSecrets(s.error)}</div>}
                  </li>
                ))}
              </ul>

              <section className="ops-group">
                <h3 className="ops-group-title">Server 配置（mcp.json）</h3>
                {mcpServersError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(mcpServersError)}
                  </div>
                )}
                {mcpServersLoading && !mcpServers && <div className="ops-meta">加载中…</div>}
                {mcpServers && mcpServers.servers.length === 0 && (
                  <div className="ops-empty">还没有配置 server。</div>
                )}
                <ul className="mcp-list">
                  {mcpServers?.servers.map((server) => {
                    const live = mcp?.servers.find((item) => item.name === server.name);
                    const tested = mcpTestResults[server.name];
                    const status = live?.status ?? tested?.status ?? "";
                    const toolCount = live ? live.tools.length : (tested?.toolCount ?? 0);
                    return (
                      <li
                        key={server.name}
                        className="mcp-item"
                        data-status={status}
                        data-server={server.name}
                      >
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(server.name)}</span>
                          <span className="mcp-meta">{server.transport}</span>
                          <span className="mcp-status">
                            {MCP_STATUS_LABELS[status] ?? (status || "未加载")}
                          </span>
                        </div>
                        <div className="mcp-meta">
                          工具 {toolCount}
                          {server.transport === "http" && server.url
                            ? ` · ${redactSecrets(server.url)}`
                            : server.command
                              ? ` · ${redactSecrets(server.command)}`
                              : ""}
                        </div>
                        <div className="checkpoint-form">
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`测试连接 ${server.name}`}
                            onClick={() => void handleTestMcpServer(server.name)}
                            disabled={mcpTesting !== null}
                          >
                            {mcpTesting === server.name ? "测试中…" : "测试连接"}
                          </button>
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`删除 ${server.name}`}
                            onClick={() => void handleDeleteMcpServer(server.name)}
                          >
                            删除
                          </button>
                        </div>
                        {tested && (
                          <div
                            className={tested.status === "online" ? "pref-status" : "task-error"}
                            role="status"
                          >
                            {tested.status === "online"
                              ? `online · ${tested.toolCount} 个工具${
                                  tested.tools.length ? `：${tested.tools.join("、")}` : ""
                                }`
                              : `degraded · ${tested.error || "连接失败"}`}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={mcpFormName}
                    onChange={(event) => setMcpFormName(event.target.value)}
                    placeholder="server 名称"
                    aria-label="MCP server 名称"
                  />
                  <select
                    value={mcpFormTransport}
                    onChange={(event) =>
                      setMcpFormTransport(event.target.value === "http" ? "http" : "stdio")
                    }
                    aria-label="MCP transport"
                  >
                    <option value="stdio">stdio</option>
                    <option value="http">http</option>
                  </select>
                  {mcpFormTransport === "stdio" ? (
                    <>
                      <input
                        type="text"
                        value={mcpFormCommand}
                        onChange={(event) => setMcpFormCommand(event.target.value)}
                        placeholder="命令（如 npx）"
                        aria-label="MCP 命令"
                      />
                      <input
                        type="text"
                        value={mcpFormArgs}
                        onChange={(event) => setMcpFormArgs(event.target.value)}
                        placeholder="参数（空格分隔）"
                        aria-label="MCP 参数"
                      />
                    </>
                  ) : (
                    <input
                      type="text"
                      value={mcpFormUrl}
                      onChange={(event) => setMcpFormUrl(event.target.value)}
                      placeholder="https://example.com/mcp"
                      aria-label="MCP URL"
                    />
                  )}
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleCreateMcpServer()}
                    disabled={mcpFormSaving}
                  >
                    {mcpFormSaving ? "添加中…" : "添加"}
                  </button>
                </div>
                {mcpFormError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(mcpFormError)}
                  </div>
                )}
                <div className="ops-meta">
                  保存后点「重新加载」使新配置生效；删除/新增不会自动重连。
                </div>
              </section>
            </div>
          )}

          {tab === "tools" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <input
                  type="search"
                  className="ops-search"
                  value={toolsQuery}
                  onChange={(e) => setToolsQuery(e.target.value)}
                  placeholder="搜索工具 / skills / prompts"
                  aria-label="搜索工具"
                />
                <span className="ops-meta">
                  {visibleTools
                    ? `${visibleTools.tools.length} 个工具 · ${visibleTools.skills.length} 个 skill · ${visibleTools.prompts.length} 个 prompt`
                    : toolsLoading
                      ? "加载中…"
                      : ""}
                </span>
              </div>
              {toolsError && (
                <div className="ops-error" role="alert">
                  {toolsError}
                </div>
              )}
              {tools && tools.warnings.length > 0 && (
                <ul className="mcp-errors">
                  {tools.warnings.map((line) => (
                    <li key={line}>{redactSecrets(line)}</li>
                  ))}
                </ul>
              )}
              {visibleTools &&
                visibleTools.tools.length + visibleTools.skills.length + visibleTools.prompts.length === 0 && (
                  <div className="ops-empty">
                    {hasAnyTools ? "没有匹配的工具、skills 或 prompts。" : "暂无可用的工具、skills 或 prompts。"}
                  </div>
                )}

              {visibleTools && visibleTools.tools.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">工具</h3>
                  <ul className="task-list">
                    {visibleTools.tools.map((tool) => (
                      <li key={tool.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(tool.name)}</span>
                        </div>
                        {tool.description && (
                          <div className="mcp-tools">{redactSecrets(tool.description)}</div>
                        )}
                        {tool.parameters != null && (
                          <details className="ops-params">
                            <summary>参数 schema</summary>
                            <pre className="ops-rule-body">
                              {redactSecrets(JSON.stringify(tool.parameters, null, 2) ?? "")}
                            </pre>
                          </details>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              <section className="ops-group">
                <h3 className="ops-group-title">Skills</h3>
                <div className="ops-toolbar">
                  <input
                    type="text"
                    className="ops-search"
                    aria-label="技能安装来源"
                    value={skillInstallSource}
                    onChange={(e) => setSkillInstallSource(e.target.value)}
                    placeholder="本地技能文件夹或 https://github.com/owner/repo[/tree/ref/path]"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handlePreviewSkillInstall()}
                    disabled={skillInstallBusy || !skillInstallSource.trim()}
                  >
                    {skillInstallBusy && !skillInstallPreview ? "预览中…" : "预览安装"}
                  </button>
                </div>
                {skillInstallError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(skillInstallError)}
                  </div>
                )}
                {skillInstallNotice && (
                  <div className="ops-meta">{redactSecrets(skillInstallNotice)}</div>
                )}
                {skillInstallPreview && (
                  <div className="ops-skill-preview">
                    <div className="ops-meta">
                      技能名：{redactSecrets(skillInstallPreview.name)}
                      {skillInstallPreview.description
                        ? ` · 描述：${redactSecrets(skillInstallPreview.description)}`
                        : ""}
                    </div>
                    <div className="ops-meta dim">
                      来源：{redactSecrets(skillInstallPreview.source)}
                      {skillInstallPreview.ref ? ` @ ${skillInstallPreview.ref}` : ""}
                      {` · 共 ${skillInstallPreview.totalSize} 字节`}
                    </div>
                    <ul className="mcp-tools">
                      {skillInstallPreview.files.map((file) => (
                        <li key={file.path}>
                          {redactSecrets(file.path)}（{file.size} 字节）
                        </li>
                      ))}
                    </ul>
                    {skillInstallPreview.overwrite && skillInstallPreview.diff && (
                      <pre className="ops-rule-body">{redactSecrets(skillInstallPreview.diff)}</pre>
                    )}
                    <details className="ops-params" open>
                      <summary>SKILL.md 全文</summary>
                      <pre className="ops-rule-body">{redactSecrets(skillInstallPreview.skillMd)}</pre>
                    </details>
                    <div className="ops-toolbar">
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleConfirmSkillInstall()}
                        disabled={skillInstallBusy}
                      >
                        {skillInstallBusy
                          ? "安装中…"
                          : skillInstallPreview.overwrite
                            ? "确认覆盖安装"
                            : "确认安装"}
                      </button>
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => setSkillInstallPreview(null)}
                        disabled={skillInstallBusy}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
                {visibleTools && visibleTools.skills.length > 0 && (
                  <ul className="task-list">
                    {visibleTools.skills.map((skill) => (
                      <li key={skill.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(skill.name)}</span>
                          {skill.source && (
                            <span className="ops-source">来源：{redactSecrets(skill.source)}</span>
                          )}
                          {skill.origin && (
                            <span className="ops-meta dim">
                              安装来源：{redactSecrets(skill.origin)}
                              {skill.ref ? ` @ ${skill.ref}` : ""}
                            </span>
                          )}
                          {skill.source === "user" && (
                            <button
                              type="button"
                              className="ops-btn"
                              onClick={() => void handleRemoveSkill(skill.name)}
                              disabled={skillRemoving === skill.name}
                            >
                              {skillRemoving === skill.name ? "移除中…" : "移除"}
                            </button>
                          )}
                        </div>
                        {skill.description && (
                          <div className="mcp-tools">{redactSecrets(skill.description)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {visibleTools && visibleTools.prompts.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">Prompts</h3>
                  <ul className="task-list">
                    {visibleTools.prompts.map((prompt) => (
                      <li key={prompt.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(prompt.name)}</span>
                          {prompt.source && (
                            <span className="ops-source">来源：{redactSecrets(prompt.source)}</span>
                          )}
                        </div>
                        {prompt.description && (
                          <div className="mcp-tools">{redactSecrets(prompt.description)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              <section className="ops-group">
                <details className="ops-rules">
                  <summary>项目规则{rules ? `（${rules.files.length}）` : ""}</summary>
                  {rulesError && (
                    <div className="ops-error" role="alert">
                      {rulesError}
                    </div>
                  )}
                  {rulesLoading && !rules && <div className="ops-meta">加载中…</div>}
                  {rules && rules.warnings.length > 0 && (
                    <ul className="mcp-errors">
                      {rules.warnings.map((line) => (
                        <li key={line}>{redactSecrets(line)}</li>
                      ))}
                    </ul>
                  )}
                  {rules && rules.files.length === 0 && (
                    <div className="ops-empty">未发现项目规则文件。</div>
                  )}
                  {rules?.files.map((file) => (
                    <article key={file.path || file.name} className="ops-rule">
                      <div className="ops-rule-head">
                        <span className="mcp-name">{redactSecrets(file.name)}</span>
                        {file.path && (
                          <span className="ops-path" title={file.path}>
                            {redactSecrets(file.path)}
                          </span>
                        )}
                      </div>
                      <pre className="ops-rule-body">
                        {file.content ? redactSecrets(file.content) : "（空文件）"}
                      </pre>
                    </article>
                  ))}
                </details>
              </section>
            </div>
          )}

          {tab === "memory" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {memory
                    ? `${memory.facts.length} 条事实 · ${preferenceCount} 项偏好`
                    : memoryLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  aria-pressed={memoryFilter === "all"}
                  onClick={() => setMemoryFilter("all")}
                >
                  全部
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  aria-pressed={memoryFilter === "pending"}
                  onClick={() => setMemoryFilter("pending")}
                >
                  待确认
                </button>
              </div>
              {memoryError && (
                <div className="ops-error" role="alert">
                  {memoryError}
                </div>
              )}
              {memory && memoryEmpty && <div className="ops-empty">暂无记忆数据。</div>}
              <section className="ops-group rule-proposals-section">
                <h3 className="ops-group-title">待确认规则</h3>
                {ruleProposalsError && (
                  <div className="ops-error" role="alert">
                    {ruleProposalsError}
                  </div>
                )}
                {ruleProposals && ruleProposals.length === 0 && (
                  <div className="ops-meta">暂无待确认规则。</div>
                )}
                {ruleProposals && ruleProposals.length > 0 && (
                  <ul className="task-list">
                    {ruleProposals.map((proposal) => (
                      <li
                        key={proposal.id}
                        className="mcp-item"
                        data-rule-proposal-id={proposal.id}
                      >
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(proposal.id)}</span>
                          <span className="ops-source">
                            {proposal.scope === "user" ? "用户规则" : "项目规则"}
                          </span>
                        </div>
                        <div className="memory-fact-text">{redactSecrets(proposal.rule)}</div>
                        <div className="ops-toolbar">
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`保存规则 ${proposal.id}`}
                            onClick={() => void handleSaveRuleProposal(proposal)}
                            disabled={ruleProposalBusyId !== null}
                          >
                            保存为规则
                          </button>
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`忽略规则 ${proposal.id}`}
                            onClick={() => void handleDismissRuleProposal(proposal)}
                            disabled={ruleProposalBusyId !== null}
                          >
                            忽略
                          </button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
              <section className="ops-group memory-search-section">
                <h3 className="ops-group-title">搜索记忆</h3>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={memoryQuery}
                    onChange={(e) => setMemoryQuery(e.target.value)}
                    placeholder="输入关键词搜索记忆事实"
                    aria-label="搜索记忆"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void runMemorySearch()}
                    disabled={memorySearching}
                  >
                    {memorySearching ? "搜索中…" : "搜索"}
                  </button>
                  {memorySearch && (
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => {
                        setMemorySearch(null);
                        setMemoryQuery("");
                      }}
                    >
                      清除搜索
                    </button>
                  )}
                </div>
                {memorySearch && (
                  <div className="ops-meta" role="status">
                    {memorySearch.facts.length === 0
                      ? `未找到匹配“${memorySearch.query}”的事实。`
                      : `命中 ${memorySearch.facts.length} 条事实`}
                  </div>
                )}
              </section>
              <section className="ops-group memory-forget-section">
                <h3 className="ops-group-title">忘掉…</h3>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={forgetQuery}
                    onChange={(e) => setForgetQuery(e.target.value)}
                    placeholder="输入关键词，先列出命中的事实"
                    aria-label="忘掉关键词"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleFindForgetMatches()}
                    disabled={forgetting || !forgetQuery.trim()}
                  >
                    忘掉…
                  </button>
                </div>
                {forgetMatches && forgetMatches.facts.length > 0 && (
                  <div className="forget-confirm" role="group" aria-label="确认忘掉">
                    <div className="ops-meta">
                      命中 {forgetMatches.facts.length} 条事实，确认后将全部删除：
                    </div>
                    <ul className="task-list">
                      {forgetMatches.facts.map((fact) => (
                        <li key={fact.id} className="mcp-item">
                          <div className="mcp-head">
                            <span className="mcp-name">{redactSecrets(fact.id)}</span>
                          </div>
                          <div className="memory-fact-text">
                            {fact.text ? redactSecrets(fact.text) : "（空）"}
                          </div>
                        </li>
                      ))}
                    </ul>
                    <div className="ops-toolbar">
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleConfirmForget()}
                        disabled={forgetting}
                      >
                        {forgetting ? "删除中…" : "确认忘掉"}
                      </button>
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => {
                          setForgetMatches(null);
                          setForgetNotice(null);
                        }}
                        disabled={forgetting}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
                {forgetMatches && forgetMatches.facts.length === 0 && !forgetNotice && (
                  <div className="ops-meta">未找到匹配“{forgetMatches.query}”的事实。</div>
                )}
                {forgetNotice && (
                  <div className="pref-status" role="status">
                    {forgetNotice}
                  </div>
                )}
              </section>
              <section className="ops-group checkpoint-section">
                <h3 className="ops-group-title">检查点</h3>
                {!sessionId ? (
                  <div className="ops-empty">未选择会话；检查点需要真实会话。</div>
                ) : (
                  <>
                    <div className="checkpoint-form">
                      <input
                        type="text"
                        value={checkpointLabel}
                        onChange={(e) => setCheckpointLabel(e.target.value)}
                        placeholder="检查点标签"
                        aria-label="检查点标签"
                      />
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleCreateCheckpoint()}
                        disabled={checkpointCreating || !checkpointLabel.trim()}
                      >
                        {checkpointCreating ? "创建中…" : "创建检查点"}
                      </button>
                    </div>
                    {checkpointNotice && (
                      <div className="pref-status" role="status">
                        {checkpointNotice}
                      </div>
                    )}
                    {checkpointsError && (
                      <div className="ops-error" role="alert">
                        {checkpointsError}
                      </div>
                    )}
                    {checkpointsLoading && !checkpoints && <div className="ops-meta">加载中…</div>}
                    {checkpoints && checkpoints.length === 0 && (
                      <div className="ops-empty">暂无检查点。</div>
                    )}
                    {checkpoints && checkpoints.length > 0 && (
                      <ul className="task-list">
                        {checkpoints.map((checkpoint) => (
                          <li key={checkpoint.id} className="mcp-item">
                            <div className="mcp-head">
                              <span className="mcp-name" title={checkpoint.id}>
                                {redactSecrets(checkpoint.label || checkpoint.id)}
                              </span>
                              <span className="mcp-meta">
                                seq {checkpoint.lastSeq ?? "—"} ·{" "}
                                {checkpoint.createdAt ? redactSecrets(checkpoint.createdAt) : "—"}
                              </span>
                              <button
                                type="button"
                                className="ops-btn checkpoint-restore"
                                onClick={() => void handleRestoreCheckpoint(checkpoint)}
                                disabled={checkpointRestoring !== null}
                              >
                                {checkpointRestoring === checkpoint.id ? "恢复中…" : "恢复"}
                              </button>
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                  </>
                )}
              </section>
              {memory && (memorySearch !== null || memory.facts.length > 0) && (
                <section className="ops-group">
                  <h3 className="ops-group-title">记忆事实</h3>
                  {(() => {
                    const baseFacts = memorySearch ? memorySearch.facts : memory.facts;
                    const visibleFacts =
                      memoryFilter === "pending"
                        ? baseFacts.filter((fact) => fact.inferred === true)
                        : baseFacts;
                    if (visibleFacts.length === 0) {
                      if (memorySearch) {
                        return <div className="ops-empty">未找到匹配的事实。</div>;
                      }
                      return <div className="ops-empty">暂无待确认的推断事实。</div>;
                    }
                    return (
                      <ul className="task-list">
                        {visibleFacts.map((fact) => (
                          <li key={fact.id} className="mcp-item" data-inferred={fact.inferred === true}>
                            <div className="mcp-head">
                              <span className="mcp-name">{redactSecrets(fact.id)}</span>
                              {fact.inferred && (
                                <span className="ops-source">（推断，未确认）</span>
                              )}
                              <span className="mcp-meta">
                                {fact.created_at ? redactSecrets(fact.created_at) : "—"}
                              </span>
                              {fact.inferred && (
                                <button
                                  type="button"
                                  className="ops-btn"
                                  aria-label={`确认 ${fact.id}`}
                                  onClick={() => void handleConfirmFact(fact)}
                                  disabled={memoryBusyId !== null}
                                >
                                  确认
                                </button>
                              )}
                              <button
                                type="button"
                                className="ops-btn"
                                aria-label={`删除 ${fact.id}`}
                                onClick={() => void handleDeleteFact(fact)}
                                disabled={memoryBusyId !== null}
                              >
                                删除
                              </button>
                            </div>
                            <div className="memory-fact-text">
                              {fact.text ? redactSecrets(fact.text) : "（空）"}
                            </div>
                          </li>
                        ))}
                      </ul>
                    );
                  })()}
                </section>
              )}
              {memory && !memoryEmpty && (
                <section className="ops-group">
                  <h3 className="ops-group-title">偏好</h3>
                  <table className="context-table memory-prefs">
                    <tbody>
                      {PREFERENCE_ROWS.map(({ key, label }) => {
                        const value = memory.preferences[key];
                        return (
                          <tr key={key}>
                            <th>{label}</th>
                            <td>{value ? redactSecrets(value) : "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </section>
              )}
              {memory && (
                <section className="ops-group">
                  <h3 className="ops-group-title">修改偏好</h3>
                  <div className="pref-form">
                    <label className="pref-field">
                      <span>名称</span>
                      <input
                        type="text"
                        value={prefDraft.name}
                        onChange={(e) => changePreference("name", e.target.value)}
                        aria-label="偏好名称"
                      />
                    </label>
                    <label className="pref-field">
                      <span>语气</span>
                      <input
                        type="text"
                        value={prefDraft.tone}
                        onChange={(e) => changePreference("tone", e.target.value)}
                        aria-label="偏好语气"
                      />
                    </label>
                    <label className="pref-field">
                      <span>人设</span>
                      <select
                        value={prefDraft.persona}
                        onChange={(e) => changePreference("persona", e.target.value)}
                        aria-label="偏好人设"
                      >
                        {withCurrentOption(PERSONA_OPTIONS, prefDraft.persona).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="pref-field">
                      <span>回复长度</span>
                      <select
                        value={prefDraft.reply_length}
                        onChange={(e) => changePreference("reply_length", e.target.value)}
                        aria-label="偏好回复长度"
                      >
                        {withCurrentOption(REPLY_LENGTH_OPTIONS, prefDraft.reply_length).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="pref-field">
                      <span>结构</span>
                      <select
                        value={prefDraft.structure}
                        onChange={(e) => changePreference("structure", e.target.value)}
                        aria-label="偏好结构"
                      >
                        {withCurrentOption(STRUCTURE_OPTIONS, prefDraft.structure).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>
                  <div className="pref-actions">
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => void handleSavePreferences()}
                      disabled={prefSaving}
                    >
                      {prefSaving ? "保存中…" : "保存偏好"}
                    </button>
                    {prefSaved && (
                      <span className="pref-status" role="status">
                        偏好已保存
                      </span>
                    )}
                  </div>
                  {prefError && (
                    <div className="ops-error" role="alert">
                      {prefError}
                    </div>
                  )}
                </section>
              )}
            </div>
          )}

          {tab === "context" && (
            <div className="ops-section">
              {!context ? (
                <div className="ops-empty">暂无上下文数据；发送一轮消息后显示估算分类。</div>
              ) : (
                <>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      估算总量 {context.totalEstimated} tokens · {context.messageCount} 条消息 ·{" "}
                      {context.toolCount} 个工具 schema
                    </span>
                    {context.estimated && <span className="ops-meta dim">字符估算，非精确 tokenizer</span>}
                  </div>
                  <table className="context-table">
                    <tbody>
                      {[
                        ["system prompt", context.categories.system],
                        ["消息历史", context.categories.messages],
                        ["工具 schema", context.categories.tools],
                        ["skills（并入 system）", context.categories.skills],
                        ["空闲窗口", context.categories.free],
                      ].map(([label, value]) => (
                        <tr key={String(label)}>
                          <th>{label}</th>
                          <td>{value == null ? "未知" : `${value} tokens`}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="ops-hint">
                    分类为字符数 / 4 的估算；skills 当前拼在 system prompt 内，无法独立计量。
                    {context.contextWindow == null && " 模型窗口未知，空闲窗口不计算。"}
                  </p>
                </>
              )}
            </div>
          )}

          {tab === "logs" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <select
                  value={logName}
                  onChange={(e) => changeLogName(e.target.value === "shell" ? "shell" : "agent")}
                  aria-label="日志类型"
                >
                  {LOG_NAMES.map((name) => (
                    <option key={name} value={name}>
                      {LOG_LABELS[name]}
                    </option>
                  ))}
                </select>
                <select
                  value={logLevel}
                  onChange={(e) => {
                    const next = LOG_LEVELS.find((item) => item.id === e.target.value);
                    setLogLevel(next ? next.id : "all");
                  }}
                  aria-label="日志级别"
                >
                  {LOG_LEVELS.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </select>
                <button type="button" className="ops-btn" onClick={() => void loadLogs(logName)} disabled={logsLoading}>
                  {logsLoading ? "刷新中…" : "刷新"}
                </button>
                {logs?.path && (
                  <span className="ops-path" title={logs.path}>
                    {logs.path}
                  </span>
                )}
              </div>
              {logsError && (
                <div className="ops-error" role="alert">
                  {logsError}
                </div>
              )}
              {logs && logEntries.length > 0 ? (
                visibleLogEntries.length > 0 ? (
                  <div className="ops-log" role="log">
                    {visibleLogEntries.map((entry, index) => (
                      <div
                        key={`${index}:${entry.raw}`}
                        className="ops-log-row"
                        data-level={entry.level || "raw"}
                      >
                        {entry.level ? (
                          <>
                            <span className="ops-log-time">{entry.at}</span>{" "}
                            <span className="ops-log-level" data-level={entry.level}>
                              {entry.level}
                            </span>{" "}
                            <span className="ops-log-logger">{entry.logger}</span>{" "}
                            <span className="ops-log-message">{redactSecrets(entry.message)}</span>
                          </>
                        ) : (
                          <span className="ops-log-message">{redactSecrets(entry.message)}</span>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="ops-log">当前级别暂无日志。</div>
                )
              ) : (
                <pre className="ops-log">
                  {logs
                    ? logs.lines.length > 0
                      ? redactSecrets(logs.lines.join("\n"))
                      : "（日志为空）"
                    : logsLoading
                      ? "加载中…"
                      : `最近 ${LOG_LINES} 行`}
                </pre>
              )}
            </div>
          )}

          {tab === "diagnostics" && (
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {diagnostics
                    ? `${diagnostics.checks.length} 项检查`
                    : diagnosticsLoading
                      ? "加载中…"
                      : ""}
                </span>
                {diagnostics?.generatedAt && (
                  <span className="ops-meta dim">生成于 {redactSecrets(diagnostics.generatedAt)}</span>
                )}
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadDiagnostics()}
                  disabled={diagnosticsLoading}
                >
                  {diagnosticsLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {diagnosticsError && (
                <div className="ops-error" role="alert">
                  {diagnosticsError}
                </div>
              )}
              {diagnosticsStatus && (
                <div className="diag-overall" data-status={diagnosticsStatus}>
                  <span className="ops-meta">整体状态</span>
                  <span className="diag-status" data-status={diagnosticsStatus}>
                    {DIAGNOSTIC_STATUS_LABELS[diagnosticsStatus]}
                  </span>
                </div>
              )}
              {diagnostics && diagnostics.checks.length === 0 && (
                <div className="ops-empty">暂无诊断项。</div>
              )}
              <ul className="diag-list">
                {diagnostics?.checks.map((check) => (
                  <li key={check.id} className="diag-item" data-status={check.status}>
                    <div className="diag-head">
                      <span className="diag-id" title={redactSecrets(check.id)}>
                        {redactSecrets(check.id)}
                      </span>
                      <span className="diag-status" data-status={check.status}>
                        {DIAGNOSTIC_STATUS_LABELS[check.status]}
                      </span>
                    </div>
                    <div className="diag-summary">{redactSecrets(check.summary)}</div>
                    {check.detail && <pre className="diag-detail">{redactSecrets(check.detail)}</pre>}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {tab === "settings" && (
            <div className="ops-section">
              <section className="ops-group notification-settings">
                <h3 className="ops-group-title">系统通知</h3>
                <label className="notif-toggle">
                  <input
                    type="checkbox"
                    aria-label="系统通知"
                    checked={notifPrefs.enabled}
                    onChange={(event) => updateNotifPrefs({ enabled: event.target.checked })}
                  />
                  <span>启用 Windows 系统通知（默认开）</span>
                </label>
                <div className="notif-quiet">
                  <label>
                    免打扰开始{" "}
                    <input
                      type="time"
                      aria-label="免打扰开始"
                      value={notifPrefs.quietStart}
                      onChange={(event) => updateNotifPrefs({ quietStart: event.target.value })}
                    />
                  </label>
                  <label>
                    免打扰结束{" "}
                    <input
                      type="time"
                      aria-label="免打扰结束"
                      value={notifPrefs.quietEnd}
                      onChange={(event) => updateNotifPrefs({ quietEnd: event.target.value })}
                    />
                  </label>
                </div>
                <div className="ops-meta dim">
                  免打扰时段内不弹系统通知（默认 23:00–08:00）；窗口在前台时也不会弹出。
                </div>
                {notifSaved && (
                  <div className="pref-status" role="status">
                    通知设置已保存
                  </div>
                )}
              </section>
              <section className="ops-group briefing-preset-settings">
                <h3 className="ops-group-title">每日早报</h3>
                <label className="notif-toggle">
                  <input
                    type="checkbox"
                    aria-label="每日早报"
                    checked={briefingPreset.enabled}
                    onChange={(event) =>
                      updateBriefingPreset({ enabled: event.target.checked })
                    }
                  />
                  <span>每天定时生成早报（默认 08:00）</span>
                </label>
                <div className="notif-quiet">
                  <label>
                    早报时间{" "}
                    <input
                      type="time"
                      aria-label="每日早报时间"
                      value={briefingPreset.time}
                      onChange={(event) =>
                        updateBriefingPreset({ time: event.target.value })
                      }
                    />
                  </label>
                </div>
                <div className="ops-meta dim">
                  开启后由后台每天调用 daily_briefing 并按「有事才说」推送；今日无事时只记入通知中心，不弹系统通知。关闭即删除该定时任务。
                </div>
                {briefingError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(briefingError)}
                  </div>
                )}
                {briefingSaved && (
                  <div className="pref-status" role="status">
                    每日早报设置已保存
                  </div>
                )}
              </section>
              <section className="ops-group browser-profile-settings">
                <h3 className="ops-group-title">浏览器持久资料</h3>
                <div className="ops-meta dim">
                  {browserProfile?.persistent
                    ? "已开启 BROWSER_PERSISTENT_PROFILE：使用 DATA_DIR/browser-profile/ 保留登录态（仅当前用户可读）。"
                    : "未开启 BROWSER_PERSISTENT_PROFILE：每次使用临时 profile，退出即删除。"}
                </div>
                {browserProfile?.profileDir && (
                  <div className="ops-meta dim" data-browser-profile-dir>
                    {redactSecrets(browserProfile.profileDir)}
                  </div>
                )}
                <button
                  type="button"
                  onClick={handleClearBrowserProfile}
                  aria-label="清除浏览器持久资料"
                >
                  清除浏览器持久资料
                </button>
                {browserProfileError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(browserProfileError)}
                  </div>
                )}
                {browserProfileCleared && (
                  <div className="pref-status" role="status">
                    浏览器持久资料已清除
                  </div>
                )}
              </section>
              <section className="ops-group usage-settings">
                <h3 className="ops-group-title">用量</h3>
                {usageError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(usageError)}
                  </div>
                )}
                {usage ? (
                  <>
                    {(
                      [
                        {
                          key: "daily",
                          label: "今日",
                          used: usage.dailyUsed,
                          limit: usage.dailyLimit,
                          ratio: usage.dailyRatio,
                        },
                        {
                          key: "monthly",
                          label: "本月",
                          used: usage.monthlyUsed,
                          limit: usage.monthlyLimit,
                          ratio: usage.monthlyRatio,
                        },
                      ] as const
                    ).map((row) => {
                      const pct =
                        row.limit != null
                          ? Math.round((row.used / row.limit) * 100)
                          : row.ratio != null
                            ? Math.round(row.ratio * 100)
                            : null;
                      const width = pct != null ? Math.max(0, Math.min(100, pct)) : 0;
                      return (
                        <div
                          className="usage-row"
                          data-usage-bar={row.key}
                          key={row.key}
                        >
                          <div className="usage-head">
                            <span>{row.label}</span>
                            <span className="usage-numbers">
                              {row.used} / {row.limit != null ? row.limit : "未设置上限"}
                              {pct != null ? `（${pct}%）` : ""}
                            </span>
                          </div>
                          <div
                            className="usage-progress"
                            role="progressbar"
                            aria-label={`${row.label}用量`}
                            aria-valuenow={pct ?? 0}
                            aria-valuemin={0}
                            aria-valuemax={100}
                          >
                            <div
                              className="usage-progress-fill"
                              style={{ width: `${width}%` }}
                              data-level={pct != null && pct >= 80 ? "warn" : "ok"}
                            />
                          </div>
                        </div>
                      );
                    })}
                    <div className="usage-models">
                      {usage.models.length === 0 ? (
                        <div className="ops-meta dim">暂无按模型用量记录。</div>
                      ) : (
                        <table className="usage-model-table">
                          <thead>
                            <tr>
                              <th>模型</th>
                              <th>今日</th>
                              <th>本月</th>
                            </tr>
                          </thead>
                          <tbody>
                            {usage.models.map((row) => (
                              <tr key={row.model}>
                                <td>{redactSecrets(row.model)}</td>
                                <td>{row.dailyUsed}</td>
                                <td>{row.monthlyUsed}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      )}
                    </div>
                    <div className="ops-meta dim">
                      上限通过 .env 的 USAGE_DAILY_LIMIT / USAGE_MONTHLY_LIMIT 配置；达到 80% 时发送一次通知（每天最多一次）。
                    </div>
                  </>
                ) : usageLoading ? (
                  <div className="ops-meta">加载中…</div>
                ) : null}
              </section>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
