// 三栏桌面布局：会话侧栏 / 转录区 / 编辑器。中文文案。

import { memo, useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  initialState,
  isArchived,
  reducer,
  retrySideEffectRisk,
  sessionTitle,
  toolLabel,
  type AppState,
  type Block,
  type SessionState,
  type ToolCard,
  type UsageInfo,
} from "./state";
import {
  APPROVAL_UI_DECISIONS,
  newRequestId,
  type ApprovalPreview,
  type PermissionMode,
  type SessionConfigPatch,
} from "./protocol";
import { redactSecrets, renderMarkdown, setRedactionSecrets } from "./markdown";
import { catalogFromFetch, initialCatalog, modelLabel, withSelectedModel, type ModelCatalog } from "./models";
import { configFromSummary, isPermissionMode } from "./sessionConfig";
import { appendHistory, idleNavigation, recallDown, recallUp, type HistoryNavigation } from "./inputHistory";
import { editFileDiff, type DiffRow } from "./diff";
import { parseDownloadResult, parseSearchResult } from "./toolResult";
import OpsDrawer from "./OpsDrawer";
import { useWsClient } from "./ws";

const PERMISSION_LABELS: Record<PermissionMode, string> = {
  readonly: "只读",
  ask: "询问",
  auto: "自动",
};

const CONN_LABELS: Record<AppState["conn"], string> = {
  connecting: "连接中",
  open: "已连接",
  reconnecting: "重连中",
  closed: "已断开",
  error: "连接错误",
  unconfigured: "未配置连接",
};

const DECISION_LABELS: Record<string, string> = {
  allow_once: "允许一次",
  allow_always: "始终允许",
  deny: "拒绝",
};

/** 会话 id 需匹配 daemon 的 ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$。 */
function newSessionId(): string {
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** 人类可读字节数；下载卡用它把 bytes 显示得更紧凑。 */
function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "-";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 10 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}

/** 哈希只展示前 12 位，完整值放 title。 */
function shortHash(value: string): string {
  return value.length > 16 ? `${value.slice(0, 12)}…` : value;
}

function formatTime(seconds?: number): string {
  if (!seconds) return "";
  const d = new Date(seconds * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return `${d.getMonth() + 1}/${d.getDate()} ${d.getHours().toString().padStart(2, "0")}:${d
    .getMinutes()
    .toString()
    .padStart(2, "0")}`;
}

// ---------------------------------------------------------------------------
// 小组件
// ---------------------------------------------------------------------------

/** 根据 old/new 参数渲染的行级预览；文本仍过 redactSecrets。 */
function DiffPreview({ rows }: { rows: DiffRow[] }) {
  return (
    <div className="diff-preview" title="根据参数中的 old/new 本地生成的预览，不是后端补丁">
      {rows.map((row, i) => (
        <div className="diff-row" data-kind={row.kind} key={i}>
          <span className="diff-sign">{row.kind === "add" ? "+" : row.kind === "remove" ? "-" : " "}</span>
          <span className="diff-text">{redactSecrets(row.text)}</span>
        </div>
      ))}
    </div>
  );
}

/** apply_patch 的规范化审批预览；raw params 只在没有 preview 时兜底。 */
function ApprovalPreviewView({ preview }: { preview: ApprovalPreview }) {
  const files = preview.files;
  return (
    <div className="approval-preview" data-kind={preview.kind}>
      <div className="approval-preview-summary">
        补丁预览（未写入）：{preview.fileCount ?? files.length} 个文件，+{preview.additions ?? 0} -
        {preview.deletions ?? 0}
      </div>
      <ul className="approval-preview-files">
        {files.map((file) => (
          <li key={file.path} data-path={file.path}>
            <span className="tool-name">{redactSecrets(file.path)}</span>{" "}
            <span className="counts">
              +{file.additions} -{file.deletions}
            </span>{" "}
            <span className="hash" title={`${file.beforeSha256} → ${file.afterSha256}`}>
              {shortHash(file.beforeSha256)} → {shortHash(file.afterSha256)}
            </span>
          </li>
        ))}
      </ul>
      {preview.diff.length > 0 && (
        <pre className="approval-preview-diff">{redactSecrets(preview.diff)}</pre>
      )}
      {preview.diffTruncated && <div className="approval-preview-truncated">diff 已截断</div>}
    </div>
  );
}

const ERROR_FIELD_LABELS: ReadonlyArray<[string, string]> = [
  ["exit_code", "退出码"],
  ["timed_out", "超时"],
  ["error_code", "错误码"],
  ["retryable", "可重试"],
  ["side_effect_state", "副作用"],
  ["bytes_downloaded", "已下载字节"],
  ["max_bytes", "大小上限"],
  ["cwd", "工作目录"],
];

const SIDE_EFFECT_LABELS: Record<string, string> = {
  none: "无",
  created: "已创建",
  overwritten: "已覆盖",
  unknown: "未知",
};

function formatErrorValue(key: string, value: unknown): string {
  if (key === "timed_out" || key === "retryable") return value === true ? "是" : "否";
  if (key === "side_effect_state" && typeof value === "string") {
    return SIDE_EFFECT_LABELS[value] ?? value;
  }
  if (value === "" || value == null) return "无";
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** 只展示失败证据里的关键字段，不把整个 data 当原始 JSON 倒出来。 */
function errorFieldRows(data: Record<string, unknown> | undefined): Array<{ label: string; value: string }> {
  if (!data) return [];
  return ERROR_FIELD_LABELS.filter(([key]) => data[key] !== undefined).map(([key, label]) => ({
    label,
    value: formatErrorValue(key, data[key]),
  }));
}

function ToolCardView({ tool }: { tool: ToolCard }) {
  const [open, setOpen] = useState(tool.status === "error" || tool.name === "download_url");
  useEffect(() => {
    // download_url 的产物卡默认展开，避免成功后被折叠在头部下面。
    if (tool.name === "download_url" && tool.status === "success") setOpen(true);
  }, [tool.name, tool.status]);
  const icon =
    tool.status === "success" ? "✓" : tool.status === "error" ? "✗" : tool.status === "pending" ? "…" : "▸";
  const statusLabel =
    tool.status === "success" ? "完成" : tool.status === "error" ? "失败" : tool.status === "pending" ? "待执行" : "运行中";
  const paramsText = useMemo(() => {
    const entries = Object.entries(tool.params);
    if (entries.length === 0) return "";
    return entries.map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n");
  }, [tool.params]);
  const diff = useMemo(
    () => (tool.name === "edit_file" ? editFileDiff(tool.params) : null),
    [tool.name, tool.params],
  );
  const search = useMemo(
    () => (tool.name === "web_search" && tool.status === "success" ? parseSearchResult(tool.result) : null),
    [tool.name, tool.status, tool.result],
  );
  const download = useMemo(
    () => (tool.name === "download_url" && tool.status === "success" ? parseDownloadResult(tool.result) : null),
    [tool.name, tool.status, tool.result],
  );
  const errorRows = errorFieldRows(tool.errorData);

  return (
    <div className="tool-card" data-status={tool.status}>
      <div className="head" onClick={() => setOpen(!open)}>
        <span className="icon">{icon}</span>
        <span className="name">{toolLabel(tool.name)}</span>
        <span className="status">{statusLabel}</span>
      </div>
      {open && (
        <div className="body">
          {diff && diff.length > 0 && (
            <>
              <div className="label">修改预览</div>
              <DiffPreview rows={diff} />
            </>
          )}
          {paramsText && (
            <>
              <div className="label">参数</div>
              <pre>{redactSecrets(paramsText)}</pre>
            </>
          )}
          {search && search.results.length > 0 && (
            <>
              <div className="label">搜索结果{search.provider ? `（${search.provider}）` : ""}</div>
              <ol className="search-results">
                {search.results.map((hit) => (
                  <li key={hit.url}>
                    <a href={hit.url} target="_blank" rel="noopener noreferrer">
                      {redactSecrets(hit.title)}
                    </a>
                    {hit.published && <span className="search-published">{hit.published}</span>}
                    {hit.snippet && <div className="search-snippet">{redactSecrets(hit.snippet)}</div>}
                  </li>
                ))}
              </ol>
            </>
          )}
          {search && search.results.length === 0 && (
            <div className="search-empty">搜索没有返回结果；请换关键词，或检查搜索 Key / 配额。</div>
          )}
          {download && (
            <div className="artifact-card">
              <div className="artifact-head">
                <span className="artifact-file" title={redactSecrets(download.path || download.filename)}>
                  {redactSecrets(download.filename)}
                </span>
                <span className="artifact-size">
                  {formatBytes(download.bytes)}（{download.bytes} 字节）
                </span>
              </div>
              <div className="artifact-row">
                <span className="artifact-key">SHA-256</span>
                {download.sha256 ? (
                  <code title={download.sha256}>{shortHash(download.sha256)}</code>
                ) : (
                  <span className="artifact-muted">无</span>
                )}
              </div>
              <div className="artifact-row">
                <span className="artifact-key">来源</span>
                {download.url ? (
                  <a href={download.url} target="_blank" rel="noopener noreferrer">
                    {redactSecrets(download.url)}
                  </a>
                ) : (
                  <span className="artifact-muted">无</span>
                )}
              </div>
              {download.finalUrl && download.finalUrl !== download.url && (
                <div className="artifact-row">
                  <span className="artifact-key">最终地址</span>
                  <a href={download.finalUrl} target="_blank" rel="noopener noreferrer">
                    {redactSecrets(download.finalUrl)}
                  </a>
                </div>
              )}
              {download.path && (
                <div className="artifact-row">
                  <span className="artifact-key">保存位置</span>
                  <code title={redactSecrets(download.path)}>{redactSecrets(download.path)}</code>
                </div>
              )}
              {download.contentType && (
                <div className="artifact-row">
                  <span className="artifact-key">类型</span>
                  <span className="artifact-muted">{download.contentType}</span>
                </div>
              )}
            </div>
          )}
          {tool.result != null && !search && !download && (
            <>
              <div className="label">结果</div>
              <pre>{redactSecrets(tool.result)}</pre>
            </>
          )}
          {tool.error != null && (
            <>
              <div className="label">错误原因</div>
              <pre className="tool-error">{redactSecrets(tool.error)}</pre>
            </>
          )}
          {errorRows.length > 0 && (
            <>
              <div className="label">错误详情</div>
              <dl className="tool-error-data">
                {errorRows.map((row) => (
                  <div className="row" key={row.label}>
                    <dt>{row.label}</dt>
                    <dd>{redactSecrets(row.value)}</dd>
                  </div>
                ))}
              </dl>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/** 把一次 usage 事件渲染成紧凑的一行；缺失字段不编造。 */
function usageText(usage: UsageInfo): string {
  const parts: string[] = [];
  if (usage.totalTokens != null) {
    parts.push(`${usage.totalTokens} tokens`);
    if (usage.inputTokens != null || usage.outputTokens != null) {
      parts.push(`输入 ${usage.inputTokens ?? "?"} / 输出 ${usage.outputTokens ?? "?"}`);
    }
  } else {
    if (usage.inputTokens != null) parts.push(`输入 ${usage.inputTokens} tokens`);
    if (usage.outputTokens != null) parts.push(`输出 ${usage.outputTokens} tokens`);
  }
  if (usage.cacheRead != null) parts.push(`缓存读 ${usage.cacheRead}`);
  if (usage.cacheWrite != null) parts.push(`缓存写 ${usage.cacheWrite}`);
  if (usage.requests != null) parts.push(`请求 ${usage.requests} 次`);
  if (usage.errors != null) parts.push(`错误 ${usage.errors}`);
  if (usage.cost != null) parts.push(`$${usage.cost}`);
  return parts.join(" · ");
}

function sameTool(a: ToolCard, b: ToolCard): boolean {
  return (
    a.key === b.key &&
    a.callId === b.callId &&
    a.name === b.name &&
    a.status === b.status &&
    a.params === b.params &&
    a.result === b.result &&
    a.error === b.error &&
    a.errorData === b.errorData
  );
}

function areBlocksEqual(prev: { block: Block }, next: { block: Block }): boolean {
  const a = prev.block;
  const b = next.block;
  if (a.kind !== b.kind) return false;
  if (a.kind === "user" && b.kind === "user") {
    return a.text === b.text && a.rejected === b.rejected;
  }
  if (a.kind === "user" || b.kind === "user") return false;
  if (a.text !== b.text || a.reasoning !== b.reasoning || a.streaming !== b.streaming) return false;
  if (a.turnError !== b.turnError || a.usage !== b.usage) return false;
  if (a.tools.length !== b.tools.length) return false;
  for (let i = 0; i < a.tools.length; i += 1) {
    if (!sameTool(a.tools[i], b.tools[i])) return false;
  }
  return true;
}

const BlockView = memo(function BlockView({ block }: { block: Block }) {
  if (block.kind === "user") {
    return (
      <div className={`msg user${block.rejected ? " rejected" : ""}`}>
        {redactSecrets(block.text)}
        {block.rejected && <span className="rejected-label">未发送（被拒）</span>}
      </div>
    );
  }
  const html = block.text.length > 0 ? renderMarkdown(block.text) : "";
  return (
    <div className="msg assistant">
      {block.reasoning.length > 0 && (
        <details className="reasoning">
          <summary>思考过程</summary>
          <pre>{redactSecrets(block.reasoning)}</pre>
        </details>
      )}
      {block.tools.map((t) => (
        <ToolCardView key={t.key} tool={t} />
      ))}
      {(block.text.length > 0 || block.streaming) && <div className="md" dangerouslySetInnerHTML={{ __html: html }} />}
      {block.streaming && <span className="cursor" aria-hidden="true" />}
      {block.turnError && <div className="turn-error">{redactSecrets(block.turnError)}</div>}
      {block.usage && usageText(block.usage) && <div className="usage">用量：{usageText(block.usage)}</div>}
    </div>
  );
}, areBlocksEqual);

// ---------------------------------------------------------------------------
// 主组件
// ---------------------------------------------------------------------------

export default function App() {
  const [state, dispatch] = useReducer(reducer, undefined, initialState);

  // WS 需要“当前活动会话”，用 ref 避开闭包陈旧值。
  const sessionsRef = useRef<SessionState[]>(state.sessions);
  sessionsRef.current = state.sessions;
  const activeIdRef = useRef<string | null>(state.activeId);
  activeIdRef.current = state.activeId;
  const getActiveId = useCallback(() => activeIdRef.current, []);
  const findSession = useCallback((id: string) => sessionsRef.current.find((s) => s.info.id === id), []);
  const ws = useWsClient(dispatch, getActiveId, findSession);

  // 令牌绝不进入渲染内容：登记后由 markdown 出口统一抹掉。
  useEffect(() => {
    setRedactionSecrets([ws.conn.token]);
  }, [ws.conn.token]);

  const [draft, setDraft] = useState("");
  const [catalog, setCatalog] = useState<ModelCatalog>(initialCatalog);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [model, setModel] = useState<string>(() => catalog.models[0]?.id ?? "");
  const [permission, setPermission] = useState<PermissionMode>("ask");
  const [planMode, setPlanMode] = useState(false);
  const [configWarning, setConfigWarning] = useState<string | null>(null);
  /** 侧栏搜索、归档可见性与操作错误（非阻塞横幅）。 */
  const [search, setSearch] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [opError, setOpError] = useState<string | null>(null);
  /** “重试上一条”被副作用保护拦下时的非阻塞提示。 */
  const [retryNotice, setRetryNotice] = useState<string | null>(null);
  /** 已发送但尚未确认的重试：每个 session 独立，避免跨会话互相阻塞。 */
  const retryPendingRef = useRef(new Map<string, { requestId: string }>());
  const retryTimersRef = useRef(new Map<string, number>());
  const clearRetryPending = useCallback((sessionId: string, notice?: string) => {
    retryPendingRef.current.delete(sessionId);
    const timer = retryTimersRef.current.get(sessionId);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      retryTimersRef.current.delete(sessionId);
    }
    if (notice) setRetryNotice(notice);
  }, []);
  /** 运维抽屉：关闭即卸载，任务轮询随组件清理停止。 */
  const [opsOpen, setOpsOpen] = useState(false);

  // Ctrl/Cmd+K 打开运维面板；Esc 关闭。输入框内仍生效，但只在组合键时拦截。
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setOpsOpen((open) => !open);
        return;
      }
      if (event.key === "Escape" && opsOpen) {
        setOpsOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [opsOpen]);
  /** 已按摘要初始化的会话：避免 session.updated 覆盖用户正在修改的控件。 */
  const appliedConfigRef = useRef<{ id: string; hadSummary: boolean } | null>(null);

  const transcriptRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  /** 已发送提示的历史；只存内存，刷新即清空。 */
  const promptHistoryRef = useRef<HistoryNavigation>(idleNavigation([]));

  const active = state.sessions.find((s) => s.info.id === state.activeId) ?? null;
  const canStop = Boolean(
    active?.isStreaming &&
      active.activeRequestId &&
      active.abortSentFor !== active.activeRequestId,
  );

  /** 侧栏：归档默认隐藏、搜索按标题/id、按 updatedAt 倒序。 */
  const visibleSessions = useMemo(() => {
    const query = search.trim().toLowerCase();
    return state.sessions
      .filter((s) => showArchived || !isArchived(s))
      .filter((s) => {
        if (!query) return true;
        return `${sessionTitle(s)} ${s.info.id}`.toLowerCase().includes(query);
      })
      .slice()
      .sort(
        (a, b) =>
          (b.info.updatedAt ?? b.info.createdAt ?? 0) - (a.info.updatedAt ?? a.info.createdAt ?? 0),
      );
  }, [state.sessions, search, showArchived]);

  const loadModels = useCallback(async () => {
    setModelsLoading(true);
    const result = await ws.fetchModels();
    if (result.aborted) return; // 已被更新的一次请求取代
    setCatalog(catalogFromFetch(result.models, result.error));
    setModelsLoading(false);
  }, [ws.fetchModels]);

  // welcome / 重连后刷新模型目录（daemon 可能换了网关或模型集）。
  const prevReady = useRef(false);
  useEffect(() => {
    if (ws.ready && !prevReady.current) void loadModels();
    prevReady.current = ws.ready;
  }, [ws.ready, loadModels]);

  // 切换会话时用摘要初始化控件；快照先于 /api/sessions 到达时，
  // 同一会话的摘要首次可用后再补一次。之后 session.updated 不再覆盖控件。
  useEffect(() => {
    const s = sessionsRef.current.find((x) => x.info.id === activeIdRef.current);
    if (!s) return;
    const hasSummary =
      s.info.model != null || s.info.permissionMode != null || s.info.mode != null;
    const previous = appliedConfigRef.current;
    if (previous && previous.id === s.info.id && (previous.hadSummary || !hasSummary)) return;
    const next = configFromSummary(s.info, {
      model,
      permission,
      mode: planMode ? "plan" : "normal",
    });
    setModel(next.model);
    setPermission(next.permission);
    setPlanMode(next.mode === "plan");
    setConfigWarning(null);
    appliedConfigRef.current = { id: s.info.id, hadSummary: hasSummary };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.activeId, active?.info.model, active?.info.permissionMode, active?.info.mode]);

  // 按 pending 所属会话确认：切到别的会话后，后台 turn.start/accepted 仍能解锁。
  useEffect(() => {
    for (const [sessionId, pending] of Array.from(retryPendingRef.current)) {
      const session = state.sessions.find((s) => s.info.id === sessionId);
      if (session?.activeRequestId === pending.requestId) {
        clearRetryPending(sessionId);
        continue;
      }
      const receipt = state.receipts[pending.requestId];
      if (receipt === "rejected") {
        clearRetryPending(sessionId, "重试请求未被服务端接受，请核对后再试。");
      }
    }
  }, [state.sessions, state.receipts, clearRetryPending]);

  useEffect(() => () => {
    for (const timer of retryTimersRef.current.values()) window.clearTimeout(timer);
    retryTimersRef.current.clear();
  }, []);

  /** 已落库的会话立即 PATCH；本地草稿等首次 prompt 建会话后再生效。 */
  const patchConfig = (patch: SessionConfigPatch) => {
    const target = active;
    if (!target || target.local) return;
    void ws.updateSessionConfig(target.info.id, patch).then((result) => {
      if (result.error) {
        setConfigWarning(result.error);
        return;
      }
      setConfigWarning(null);
      if (result.session) {
        dispatch({ type: "session-summary", sessionId: target.info.id, summary: result.session });
      }
    });
  };

  /** 本地草稿先显示标题；等会话落库（turn.start）后再 PATCH 持久化。 */
  useEffect(() => {
    for (const s of state.sessions) {
      if (s.local || !s.pendingTitle) continue;
      const title = s.pendingTitle;
      dispatch({ type: "title-sync-start", sessionId: s.info.id });
      void ws.updateSessionConfig(s.info.id, { title }).then((result) => {
        if (result.error) {
          setOpError(result.error);
          return;
        }
        if (result.session) {
          dispatch({ type: "session-summary", sessionId: s.info.id, summary: result.session });
        }
      });
    }
  }, [state.sessions, ws.updateSessionConfig]);

  const renameSession = async (session: SessionState, raw: string): Promise<boolean> => {
    const title = raw.trim();
    if (title.length > 80) {
      setOpError("标题最长 80 个字符");
      return false;
    }
    if (session.local) {
      dispatch({ type: "title-local", sessionId: session.info.id, title });
      setOpError(null);
      return true;
    }
    const result = await ws.updateSessionConfig(session.info.id, { title });
    if (result.error) {
      setOpError(result.error);
      return false;
    }
    setOpError(null);
    dispatch({
      type: "session-summary",
      sessionId: session.info.id,
      summary: result.session ?? { id: session.info.id, title: title || null },
    });
    return true;
  };

  const archiveSession = async (session: SessionState, archived: boolean) => {
    if (session.local) return;
    const result = await ws.updateSessionConfig(session.info.id, { archived });
    if (result.error) {
      setOpError(result.error);
      return;
    }
    setOpError(null);
    dispatch({
      type: "session-summary",
      sessionId: session.info.id,
      summary: result.session ?? { id: session.info.id, archived },
    });
    // 默认视图不显示归档项；刷新一次让侧栏与 daemon 的 includeArchived 规则一致。
    void ws.reloadSessions(showArchived);
  };

  const deleteSession = async (session: SessionState): Promise<boolean> => {
    if (session.local) {
      dispatch({ type: "delete-session", sessionId: session.info.id });
      return true;
    }
    const result = await ws.deleteSession(session.info.id);
    if (result.error) {
      setOpError(result.error);
      return false;
    }
    setOpError(null);
    dispatch({ type: "delete-session", sessionId: session.info.id });
    void ws.reloadSessions(showArchived);
    return true;
  };

  const toggleArchived = () => {
    const next = !showArchived;
    setShowArchived(next);
    void ws.reloadSessions(next);
  };

  const modelOptions = useMemo(() => withSelectedModel(catalog.models, model), [catalog.models, model]);

  // 自动滚动到底部。
  useEffect(() => {
    const el = transcriptRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [active, active?.blocks]);

  // 活动会话一变就订阅（幂等，只发一帧）。本地草稿等首次 prompt 后再订阅：
  // sendPrompt 会登记订阅，事件不丢，也不为草稿 id 提前建订阅。
  useEffect(() => {
    if (state.activeId && !active?.local) ws.subscribe(state.activeId);
  }, [state.activeId, ws.ready]);

  const selectSession = (id: string) => {
    setRetryNotice(null);
    dispatch({ type: "switch", sessionId: id });
  };

  const send = () => {
    const text = draft.trim();
    if (!text || !ws.ready) return;
    setRetryNotice(null);
    const sessionId = state.activeId ?? newSessionId();
    const requestId = newRequestId();
    // 新建会话先本地插入；首次 prompt 到达 daemon 时才在服务端落库。
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    dispatch({ type: "local-user", sessionId, text, requestId });
    // sendPrompt 内部登记订阅（daemon 在 prompt 路径自动订阅），无需额外帧。
    ws.sendPrompt(requestId, sessionId, text, planMode ? "plan" : "normal", permission, model);
    promptHistoryRef.current = idleNavigation(appendHistory(promptHistoryRef.current.entries, text));
    setDraft("");
  };

  const stop = () => {
    if (!active?.activeRequestId) return;
    if (active.abortSentFor === active.activeRequestId) return;
    const requestId = active.activeRequestId;
    ws.sendAbort(requestId, active.info.id);
    dispatch({ type: "abort-intent", sessionId: active.info.id });
  };

  /** 错误横幅的重试：重发当前会话最后一条用户消息，不伪造工具调用结果。 */
  const retryLastTurn = () => {
    if (!active || active.isStreaming || !ws.ready) return;
    if (retryPendingRef.current.has(active.info.id)) return;
    const lastUser = active.blocks
      .slice()
      .reverse()
      .find((block) => block.kind === "user" && block.text.trim().length > 0);
    if (!lastUser || lastUser.kind !== "user") return;
    // B07：如果最后一个助手块里已经有成功的副作用工具，重发原 prompt
    // 会让模型把 run_shell / write_file / add_todo / MCP 等再执行一遍。
    // 超时/中断导致 side_effect_state="unknown" 时同样不能重放：工具可能
    // 已经执行了一部分。两种情况都只提示，不发送任何帧。
    const lastAssistant = active.blocks
      .slice()
      .reverse()
      .find((block) => block.kind === "assistant");
    const risk = lastAssistant ? retrySideEffectRisk(lastAssistant) : undefined;
    if (risk === "success") {
      setRetryNotice(
        "上一轮已成功执行会改变系统的工具，重试会重复副作用。已阻止重发；请确认结果后手动发送新请求。",
      );
      return;
    }
    if (risk === "unknown") {
      setRetryNotice(
        "上一轮有工具超时或中断，副作用状态未知（可能已写入或已执行）。已阻止重试；请先核对实际状态，再手动发送新请求。",
      );
      return;
    }
    setRetryNotice(null);
    const requestId = newRequestId();
    const pending = { requestId };
    const sessionId = active.info.id;
    retryPendingRef.current.set(sessionId, pending);
    const previousTimer = retryTimersRef.current.get(sessionId);
    if (previousTimer !== undefined) window.clearTimeout(previousTimer);
    const timer = window.setTimeout(() => {
      if (retryPendingRef.current.get(sessionId) === pending) {
        clearRetryPending(sessionId, "重试请求尚未确认；请核对会话状态后再试。");
      }
    }, 30_000);
    retryTimersRef.current.set(sessionId, timer);
    const sent = ws.sendPrompt(
      requestId,
      active.info.id,
      lastUser.text,
      planMode ? "plan" : "normal",
      permission,
      model,
    );
    if (!sent) {
      // Socket can close between the ready check and sendPrompt. Do not leave
      // the retry lock stuck when no frame was enqueued.
      clearRetryPending(sessionId);
    }
  };

  const newSession = () => {
    dispatch({ type: "new-session", sessionId: newSessionId() });
  };

  const changeModel = (id: string) => {
    setModel(id);
    patchConfig({ model: id });
  };

  const changePermission = (value: string) => {
    if (!isPermissionMode(value)) return;
    setPermission(value);
    patchConfig({ permissionMode: value });
  };

  const changePlan = (checked: boolean) => {
    setPlanMode(checked);
    patchConfig({ mode: checked ? "plan" : "normal" });
  };

  /** 替换文本后把光标放回起点，方便连续按 ArrowUp/ArrowDown 浏览。 */
  const moveCaret = (position: "start" | "end") => {
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (!el) return;
      const offset = position === "start" ? 0 : el.value.length;
      el.setSelectionRange(offset, offset);
    });
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
      return;
    }
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    // 带修饰键、输入法组合中、有选区或光标不在开头时都不拦截方向键。
    if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.nativeEvent.isComposing) return;
    const el = e.currentTarget;
    if (el.selectionStart !== 0 || el.selectionEnd !== 0) return;

    const nav = promptHistoryRef.current;
    if (e.key === "ArrowUp" && nav.entries.length === 0) return;
    if (e.key === "ArrowDown" && nav.index >= nav.entries.length) return;

    const result = e.key === "ArrowUp" ? recallUp(nav, draft) : recallDown(nav, draft);
    promptHistoryRef.current = result.navigation;
    e.preventDefault();
    setDraft(result.text);
    // 越过末尾恢复草稿时把光标放到末尾，其余情况回到起点以支持连续浏览。
    moveCaret(result.navigation.index >= result.navigation.entries.length ? "end" : "start");
  };

  if (!ws.conn.configured) {
    return (
      <div className="app unconfigured">
        <div className="unconfigured-panel" role="alert">
          <h1>未配置连接</h1>
          <p>请从桌面壳启动，或用 <code>window.__PA_CONNECTION__</code> 注入连接信息。</p>
          <p className="unconfigured-hint">
            出于令牌安全，生产构建不会从页面存储读取 daemon 令牌。
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="app">
      <header className="topbar">
        <h1>个人助理</h1>
        <span className="runtime">{state.runtimeId ? `运行实例 ${state.runtimeId}` : ws.conn.wsUrl}</span>
        <button
          type="button"
          className="ops-open"
          onClick={() => setOpsOpen(true)}
          aria-expanded={opsOpen}
          aria-keyshortcuts="Control+K Meta+K"
          title="查看后台任务、MCP、工具、记忆与日志（Ctrl/Cmd+K）"
        >
          运维
        </button>
        <span className="conn-pill" data-state={state.conn} title={state.connDetail ?? ""}>
          <span className="dot" />
          {CONN_LABELS[state.conn]}
        </span>
      </header>

      <aside className="sidebar">
        <button className="new-btn" onClick={newSession}>
          ＋ 新建会话
        </button>
        <div className="sidebar-filters">
          <input
            className="session-search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索会话"
            aria-label="搜索会话"
          />
          <button
            type="button"
            className={`archive-toggle${showArchived ? " on" : ""}`}
            onClick={toggleArchived}
            title={showArchived ? "隐藏已归档会话" : "显示已归档会话"}
          >
            {showArchived ? "隐藏归档" : "显示归档"}
          </button>
        </div>
        <div className="session-list">
          {visibleSessions.length === 0 && (
            <div className="session-empty">
              {state.sessions.length === 0 ? "暂无会话，点击上方新建。" : "没有匹配的会话。"}
            </div>
          )}
          {visibleSessions.map((s) => (
            <SessionItem
              key={s.info.id}
              session={s}
              active={s.info.id === state.activeId}
              onClick={() => selectSession(s.info.id)}
              onRename={(title) => renameSession(s, title)}
              onArchive={() => void archiveSession(s, !isArchived(s))}
              onDelete={() => deleteSession(s)}
            />
          ))}
        </div>
        {(opError || state.sessionsError) && (
          <div className="sidebar-error" role="alert" title={opError ?? state.sessionsError}>
            <span>{opError ?? state.sessionsError}</span>
            {opError && (
              <button type="button" className="dismiss" onClick={() => setOpError(null)} aria-label="关闭">
                ×
              </button>
            )}
          </div>
        )}
      </aside>

      <main className="main">
        <div className="transcript" ref={transcriptRef}>
          {!active && (
            <div className="empty-state">
              <div>还没有对话</div>
              <div>新建会话并输入第一条消息开始。</div>
            </div>
          )}
          {active && active.blocks.map((b, i) => <BlockView key={`${b.kind}-${i}`} block={b} />)}
        </div>

        {active && active.approvalHistory.length > 0 && (
          <details className="approval-history">
            <summary>审批历史（{active.approvalHistory.length}）</summary>
            <div className="approval-history-list">
              {active.approvalHistory
                .slice()
                .reverse()
                .map((a) => (
                  <div className="approval-history-item" key={a.id}>
                    <span className="tool-name">{toolLabel(a.tool)}</span>
                    <span className="decision" data-decision={a.decision}>
                      {DECISION_LABELS[a.decision] ?? a.decision}
                    </span>
                    {Object.keys(a.params).length > 0 && (
                      <span className="params">{redactSecrets(JSON.stringify(a.params))}</span>
                    )}
                  </div>
                ))}
            </div>
          </details>
        )}

        {state.lastError && (
          <div className="error-banner" role="alert">
            <span>{state.lastError}</span>
            <button type="button" onClick={retryLastTurn} disabled={!active || active.isStreaming || !ws.ready}>
              重试上一条
            </button>
          </div>
        )}

        {retryNotice && (
          <div className="retry-notice" role="status">
            <span>{retryNotice}</span>
            <button type="button" onClick={() => setRetryNotice(null)}>
              知道了
            </button>
          </div>
        )}

        {active &&
          active.pendingApprovals.map((a) => {
            const diff = a.tool === "edit_file" ? editFileDiff(a.params) : null;
            const preview = a.tool === "apply_patch" ? a.preview : undefined;
            return (
              <div className="approval-bar" key={a.id}>
                <span>
                  请求批准执行 <span className="tool-name">{toolLabel(a.tool)}</span>
                </span>
                {preview ? (
                  <ApprovalPreviewView preview={preview} />
                ) : (
                  <span className="params">{redactSecrets(JSON.stringify(a.params))}</span>
                )}
                {diff && diff.length > 0 && <DiffPreview rows={diff} />}
                <span className="actions">
                  {APPROVAL_UI_DECISIONS.map((decision) => {
                    const label = DECISION_LABELS[decision] ?? decision;
                    const cls = decision === "allow_once" ? "allow" : "deny";
                    return (
                      <button
                        key={decision}
                        className={cls}
                        disabled={a.status !== "pending"}
                        onClick={() => {
                          ws.sendApproval(a.id, decision);
                          dispatch({ type: "approval-decided", sessionId: active.info.id, id: a.id, decision });
                        }}
                      >
                        {a.status === "resolving" && a.decision === decision ? "已发送…" : label}
                      </button>
                    );
                  })}
                </span>
              </div>
            );
          })}

        <footer className="composer">
          <textarea
            ref={textareaRef}
            value={draft}
            placeholder="输入消息，Enter 发送，Shift+Enter 换行"
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
            disabled={!ws.ready}
          />
          <div className="controls">
            <select
              value={model}
              onChange={(e) => changeModel(e.target.value)}
              title={catalog.warning ?? "模型"}
              disabled={!ws.ready || modelsLoading}
            >
              {modelOptions.map((m) => (
                <option key={m.id} value={m.id}>
                  {modelLabel(m)}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="reload-models"
              onClick={() => void loadModels()}
              disabled={!ws.ready || modelsLoading}
              title="刷新模型列表"
            >
              {modelsLoading ? "…" : "↻"}
            </button>
            <select value={permission} onChange={(e) => changePermission(e.target.value)} title="权限模式">
              {(Object.keys(PERMISSION_LABELS) as PermissionMode[]).map((v) => (
                <option key={v} value={v}>
                  权限：{PERMISSION_LABELS[v]}
                </option>
              ))}
            </select>
            <label className="plan-toggle">
              <input type="checkbox" checked={planMode} onChange={(e) => changePlan(e.target.checked)} />
              计划模式
            </label>
            <span className="spacer" />
            {canStop ? (
              <button className="stop" onClick={stop}>
                停止
              </button>
            ) : (
              <button className="send" onClick={send} disabled={!ws.ready || draft.trim().length === 0}>
                发送
              </button>
            )}
          </div>
          {(catalog.warning || configWarning) && (
            <div className="composer-warnings">
              {catalog.warning && (
                <span className="models-warning" title={catalog.warning}>
                  {catalog.warning}
                </span>
              )}
              {configWarning && (
                <span className="config-warning" title={configWarning}>
                  {configWarning}
                </span>
              )}
            </div>
          )}
          <div className="hint">
            {!ws.ready
              ? `正在连接 ${ws.conn.wsUrl} …`
              : `已就绪 · 权限：${PERMISSION_LABELS[permission]} · ${model}`}
          </div>
        </footer>
      </main>

      {opsOpen && (
        <OpsDrawer
          conn={ws.conn}
          onClose={() => setOpsOpen(false)}
          context={state.context}
          sessionId={state.activeId}
        />
      )}
    </div>
  );
}

// 侧栏条目：点击切换、⋯ 菜单内联重命名/归档/删除；daemon 元数据 ＋ 本地状态标记。
function SessionItem({
  session,
  active,
  onClick,
  onRename,
  onArchive,
  onDelete,
}: {
  session: SessionState;
  active: boolean;
  onClick: () => void;
  onRename: (title: string) => Promise<boolean>;
  onArchive: () => void;
  onDelete: () => Promise<boolean>;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [busy, setBusy] = useState(false);

  const metaParts: string[] = [];
  if (session.info.model) metaParts.push(session.info.model);
  const time = formatTime(session.info.updatedAt);
  if (time) metaParts.push(time);
  if (isArchived(session)) metaParts.push("已归档");
  if (session.isStreaming) metaParts.push("生成中");
  if (session.pendingApprovals.length > 0) metaParts.push("待批准");

  const startRename = () => {
    setMenuOpen(false);
    setConfirming(false);
    setTitleDraft(session.info.title ?? "");
    setRenaming(true);
  };

  const submitRename = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    const ok = await onRename(titleDraft);
    setBusy(false);
    if (ok) setRenaming(false);
  };

  const confirmDelete = async () => {
    if (busy) return;
    setBusy(true);
    const ok = await onDelete();
    setBusy(false);
    if (ok) setConfirming(false);
  };

  return (
    <div
      className={`session-item${active ? " active" : ""}`}
      data-archived={isArchived(session) ? "true" : undefined}
    >
      <div className="session-row">
        <button type="button" className="session-main" onClick={onClick} title={session.info.id}>
          <span className="title">{sessionTitle(session)}</span>
          <span className="meta">{metaParts.join(" · ")}</span>
        </button>
        <button
          type="button"
          className="session-menu-btn"
          aria-label="会话操作"
          onClick={() => {
            setMenuOpen(!menuOpen);
            setRenaming(false);
            setConfirming(false);
          }}
        >
          ⋯
        </button>
      </div>

      {menuOpen && (
        <div className="session-menu">
          <button type="button" onClick={startRename}>
            重命名
          </button>
          {!session.local && (
            <button
              type="button"
              onClick={() => {
                setMenuOpen(false);
                onArchive();
              }}
            >
              {isArchived(session) ? "取消归档" : "归档"}
            </button>
          )}
          <button
            type="button"
            className="danger"
            onClick={() => {
              setMenuOpen(false);
              setConfirming(true);
            }}
          >
            删除
          </button>
        </div>
      )}

      {renaming && (
        <form className="session-rename" onSubmit={(e) => void submitRename(e)}>
          <input
            autoFocus
            maxLength={80}
            value={titleDraft}
            placeholder="会话标题"
            onChange={(e) => setTitleDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") setRenaming(false);
            }}
          />
          <button type="submit" disabled={busy}>
            保存
          </button>
          <button type="button" onClick={() => setRenaming(false)}>
            取消
          </button>
        </form>
      )}

      {confirming && (
        <div className="session-confirm">
          <span>删除该会话？</span>
          <button type="button" className="danger" disabled={busy} onClick={() => void confirmDelete()}>
            {busy ? "删除中…" : "确认删除"}
          </button>
          <button type="button" onClick={() => setConfirming(false)}>
            取消
          </button>
        </div>
      )}
    </div>
  );
}