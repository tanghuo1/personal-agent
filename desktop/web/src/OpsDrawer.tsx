// 运维抽屉：任务 / MCP / 工具 / 记忆 / 上下文 / 日志 / 诊断页签。关闭即卸载，轮询随 effect 清理停止。
// 所有请求带 X-PA-Token；失败只在面板内提示，不阻塞对话与审批。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { redactSecrets } from "./markdown";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";
import {
  createCheckpoint,
  diagnosticsOverallStatus,
  fetchCheckpoints,
  fetchDiagnostics,
  fetchLogs,
  fetchMcp,
  fetchMemory,
  fetchRules,
  fetchRuns,
  fetchTasks,
  fetchTools,
  filterLogEntries,
  parseLogLines,
  reloadMcp,
  restoreCheckpoint,
  savePreferences,
  LOG_LABELS,
  LOG_LINES,
  LOG_NAMES,
  TASKS_POLL_MS,
  type Checkpoint,
  type DiagnosticStatus,
  type DiagnosticsPayload,
  type LogLevelFilter,
  type LogName,
  type LogsPayload,
  type McpStatus,
  type MemoryPayload,
  type MemoryPreferences,
  type PreferencesPatch,
  type RulesPayload,
  type RunsPayload,
  type TasksPayload,
  type ToolsPayload,
} from "./ops";

export type OpsTab = "tasks" | "mcp" | "tools" | "memory" | "context" | "logs" | "diagnostics";

const TABS: { id: OpsTab; label: string }[] = [
  { id: "tasks", label: "任务" },
  { id: "mcp", label: "MCP" },
  { id: "tools", label: "工具" },
  { id: "memory", label: "记忆" },
  { id: "context", label: "上下文" },
  { id: "logs", label: "日志" },
  { id: "diagnostics", label: "诊断" },
];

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

const RUN_STATUS_LABELS: Record<string, string> = {
  running: "运行中",
  done: "完成",
  paused_budget: "预算暂停",
  outcome_unknown: "结果未知",
  aborted: "已取消",
  error: "失败",
};

const MCP_STATUS_LABELS: Record<string, string> = {
  online: "在线",
  offline: "离线",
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

export default function OpsDrawer({
  conn,
  onClose,
  context,
  sessionId,
  reloadPage,
}: {
  conn: ConnectionInfo;
  onClose: () => void;
  context?: ContextSnapshot;
  sessionId?: string | null;
  /** 恢复检查点后重建页面；测试注入桩函数，避免触发真实 reload。 */
  reloadPage?: () => void;
}) {
  const [tab, setTab] = useState<OpsTab>("tasks");

  const [tasks, setTasks] = useState<TasksPayload | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunsPayload | null>(null);
  const [runsError, setRunsError] = useState<string | null>(null);

  const [mcp, setMcp] = useState<McpStatus | null>(null);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [mcpLoading, setMcpLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const mcpAbortRef = useRef<AbortController | null>(null);

  const [tools, setTools] = useState<ToolsPayload | null>(null);
  const [toolsError, setToolsError] = useState<string | null>(null);
  const [toolsLoading, setToolsLoading] = useState(false);
  const [toolsQuery, setToolsQuery] = useState("");
  const toolsAbortRef = useRef<AbortController | null>(null);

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

  // MCP 页签：每次切入拉一次状态。
  useEffect(() => {
    if (tab === "mcp") void loadMcp();
    else mcpAbortRef.current?.abort();
  }, [tab, loadMcp]);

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
                  <h3 className="ops-group-title">运行记录</h3>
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
                    {runs?.runs.map((run) => (
                      <li key={run.id} className="task-item" data-status={run.status}>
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
                          <span className="task-duration">
                            {formatSeconds(
                              run.finishedAt != null && run.startedAt != null
                                ? run.finishedAt - run.startedAt
                                : null,
                            )}
                          </span>
                          <span className="task-exit">
                            工具 {run.budget.used}
                            {run.budget.limit != null ? `/${run.budget.limit}` : ""}
                          </span>
                        </div>
                        <div className="task-command" title={run.prompt}>
                          {redactSecrets(run.prompt)}
                        </div>
                        {run.error && (
                          <div className="task-error">{redactSecrets(run.error)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}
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

              {visibleTools && visibleTools.skills.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">Skills</h3>
                  <ul className="task-list">
                    {visibleTools.skills.map((skill) => (
                      <li key={skill.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(skill.name)}</span>
                          {skill.source && (
                            <span className="ops-source">来源：{redactSecrets(skill.source)}</span>
                          )}
                        </div>
                        {skill.description && (
                          <div className="mcp-tools">{redactSecrets(skill.description)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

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
              </div>
              {memoryError && (
                <div className="ops-error" role="alert">
                  {memoryError}
                </div>
              )}
              {memory && memoryEmpty && <div className="ops-empty">暂无记忆数据。</div>}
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
              {memory && memory.facts.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">记忆事实</h3>
                  <ul className="task-list">
                    {memory.facts.map((fact) => (
                      <li key={fact.id} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(fact.id)}</span>
                          <span className="mcp-meta">
                            {fact.created_at ? redactSecrets(fact.created_at) : "—"}
                          </span>
                        </div>
                        <div className="memory-fact-text">
                          {fact.text ? redactSecrets(fact.text) : "（空）"}
                        </div>
                      </li>
                    ))}
                  </ul>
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
        </div>
      </section>
    </div>
  );
}
