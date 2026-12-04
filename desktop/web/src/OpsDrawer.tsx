// 运维抽屉：任务 / MCP / 日志三个页签。关闭即卸载，轮询随 effect 清理停止。
// 所有请求带 X-PA-Token；失败只在面板内提示，不阻塞对话与审批。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { redactSecrets } from "./markdown";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";
import {
  fetchLogs,
  fetchMcp,
  fetchTasks,
  filterLogEntries,
  parseLogLines,
  reloadMcp,
  LOG_LABELS,
  LOG_LINES,
  LOG_NAMES,
  TASKS_POLL_MS,
  type LogLevelFilter,
  type LogName,
  type LogsPayload,
  type McpStatus,
  type TasksPayload,
} from "./ops";

export type OpsTab = "tasks" | "mcp" | "context" | "logs";

const TABS: { id: OpsTab; label: string }[] = [
  { id: "tasks", label: "任务" },
  { id: "mcp", label: "MCP" },
  { id: "context", label: "上下文" },
  { id: "logs", label: "日志" },
];

const TASK_STATUS_LABELS: Record<string, string> = {
  queued: "排队",
  running: "运行中",
  ok: "完成",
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
}: {
  conn: ConnectionInfo;
  onClose: () => void;
  context?: ContextSnapshot;
}) {
  const [tab, setTab] = useState<OpsTab>("tasks");

  const [tasks, setTasks] = useState<TasksPayload | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);

  const [mcp, setMcp] = useState<McpStatus | null>(null);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [mcpLoading, setMcpLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const mcpAbortRef = useRef<AbortController | null>(null);

  const [logName, setLogName] = useState<LogName>("agent");
  const [logLevel, setLogLevel] = useState<LogLevelFilter>("all");
  const [logs, setLogs] = useState<LogsPayload | null>(null);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const logAbortRef = useRef<AbortController | null>(null);

  const logEntries = useMemo(() => (logs ? parseLogLines(logs.lines) : []), [logs]);
  const visibleLogEntries = useMemo(() => filterLogEntries(logEntries, logLevel), [logEntries, logLevel]);

  // 任务页签：打开即拉取，之后每 2 秒轮询；离开页签/关闭抽屉时中止在途请求。
  useEffect(() => {
    if (tab !== "tasks") return;
    const controller = new AbortController();
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      const result = await fetchTasks(conn, controller.signal);
      inFlight = false;
      if (controller.signal.aborted || result.aborted) return;
      if (result.data) {
        setTasks(result.data);
        setTasksError(null);
      } else if (result.error) {
        setTasksError(result.error);
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), TASKS_POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [tab, conn]);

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

  // 卸载 / 关闭：中止在途请求（任务轮询由上面的清理负责）。
  useEffect(
    () => () => {
      mcpAbortRef.current?.abort();
      logAbortRef.current?.abort();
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
        </div>
      </section>
    </div>
  );
}
