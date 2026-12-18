// 三栏桌面布局：会话侧栏 / 转录区 / 编辑器。中文文案。

import { memo, useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  hasLiveTurn,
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
  httpOrigin,
  newRequestId,
  type ApprovalPreview,
  type ApprovalRespondMessage,
  type PermissionMode,
  type SessionConfigPatch,
} from "./protocol";
import { redactSecrets, renderMarkdown, setRedactionSecrets } from "./markdown";
import { clearCursor } from "./cursorStore";
import { catalogFromFetch, initialCatalog, modelLabel, withSelectedModel, type ModelCatalog } from "./models";
import { configFromSummary, isPermissionMode } from "./sessionConfig";
import { appendHistory, idleNavigation, recallDown, recallUp, type HistoryNavigation } from "./inputHistory";
import { editFileDiff, type DiffRow } from "./diff";
import { parseDownloadResult, parseSearchResult } from "./toolResult";
import OpsDrawer from "./OpsDrawer";
import { fetchSessionEvents, useWsClient } from "./ws";
import { fetchCommands, runCommand, type CommandInfo } from "./ops";
import {
  NOTIFICATIONS_POLL_MS,
  dismissRuleProposal,
  fetchNotifications,
  fetchRuleProposals,
  markAllNotificationsRead,
  markNotificationRead,
  saveRuleProposal,
  withdrawQueuedMail,
  type NotificationItem,
  type RuleProposal,
} from "./ops";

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

/** 断线时点下的审批决定：等重连成功后补发。 */
interface QueuedApprovalResponse {
  sessionId: string;
  decision: ApprovalRespondMessage["decision"];
}

/** 语音输入四态：空闲 / 录音 / 转写 / 错误（错误后点麦克风可重试）。 */
type DictationState = "idle" | "recording" | "transcribing" | "error";

/** 录音计时显示为 m:ss。 */
function formatRecordTime(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, "0")}`;
}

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

/** 单行化并按字符数截断；失败轮摘要与错误原因共用。 */
function clipOneLine(text: string, limit: number): string {
  const oneLine = text.replace(/\s+/g, " ").trim();
  return oneLine.length > limit ? `${oneLine.slice(0, limit)}…` : oneLine;
}

/** 运行中徽标的紧迫度：>60s 黄，>300s 红。 */
function activeUrgency(elapsedSec: number): "normal" | "warning" | "danger" {
  if (elapsedSec > 300) return "danger";
  if (elapsedSec > 60) return "warning";
  return "normal";
}

/** 无依赖的转圈指示器（SVG SMIL，不引入 CSS/依赖）。 */
function Spinner({ size = 12 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 12 12"
      aria-hidden="true"
      focusable="false"
      style={{ flex: "0 0 auto" }}
    >
      <circle
        cx="6"
        cy="6"
        r="4.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeDasharray="7 5"
      />
      <animateTransform
        attributeName="transform"
        type="rotate"
        from="0 6 6"
        to="360 6 6"
        dur="1s"
        repeatCount="indefinite"
      />
    </svg>
  );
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

/** apply_patch / browser_act 的规范化审批预览；raw params 只在没有 preview 时兜底。 */
function ApprovalPreviewView({ preview }: { preview: ApprovalPreview }) {
  if (preview.kind === "browser_act") {
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">
          浏览器操作审批预览（未执行）：{preview.tool ?? ""}
        </div>
        <div className="approval-preview-url">页面 URL：{redactSecrets(preview.url ?? "")}</div>
        {preview.selector ? (
          <div className="approval-preview-selector">目标选择器：{redactSecrets(preview.selector)}</div>
        ) : null}
        <div className="approval-preview-element">
          目标元素文本：{redactSecrets(preview.elementText ?? "")}
        </div>
        {preview.value !== undefined ? (
          <div className="approval-preview-value">要填的值：{redactSecrets(preview.value)}</div>
        ) : null}
      </div>
    );
  }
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
  if (a.kind === "command" && b.kind === "command") {
    return (
      a.id === b.id &&
      a.command === b.command &&
      a.text === b.text &&
      a.pending === b.pending &&
      a.error === b.error
    );
  }
  if (a.kind === "user" || b.kind === "user") return false;
  if (a.kind === "command" || b.kind === "command") return false;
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
  if (block.kind === "command") {
    const html = block.text.length > 0 ? renderMarkdown(block.text) : "";
    return (
      <div
        className={`msg assistant command${block.error ? " command-error" : ""}`}
        data-command={block.command}
      >
        <span className="cmd-badge">命令</span>
        <span className="cmd-text">{redactSecrets(block.command)}</span>
        {block.pending ? (
          <div className="cmd-pending">执行中…</div>
        ) : (
          html && <div className="md" dangerouslySetInnerHTML={{ __html: html }} />
        )}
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
  /** 斜杠命令补全：从 GET /api/commands 拉取，本地过滤。 */
  const [commands, setCommands] = useState<CommandInfo[]>([]);
  const [commandIndex, setCommandIndex] = useState(0);
  const [completionDismissed, setCompletionDismissed] = useState(false);
  const commandSeqRef = useRef(0);
  /** 中文输入法正在组合（Safari/旧 Chromium 的 isComposing 不可靠，需自记状态）。 */
  const composingRef = useRef(false);
  /** 语音输入：MediaRecorder 录音 → /api/transcribe → 插入光标处。 */
  const [dictationState, setDictationState] = useState<DictationState>("idle");
  const [dictationError, setDictationError] = useState<string | null>(null);
  const [recordSeconds, setRecordSeconds] = useState(0);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const recordChunksRef = useRef<Blob[]>([]);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const recordTimerRef = useRef<number | undefined>(undefined);
  const recordStartedRef = useRef(0);
  const dictationMountedRef = useRef(true);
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
  /** 断线时点过、尚未发出去的审批决定；重连后自动补发。 */
  const queuedApprovalsRef = useRef(new Map<string, QueuedApprovalResponse>());
  const [approvalNotice, setApprovalNotice] = useState<string | null>(null);
  /** 队列变化时触发重发 effect（socket 仍开着但 send 失败的竞态也能重试）。 */
  const [approvalQueueVersion, setApprovalQueueVersion] = useState(0);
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
  /** R12 通知中心：铃铛未读数、列表与展开状态。 */
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const notificationsSeqRef = useRef(0);
  /** F5：待确认规则卡片（会话末尾）；保存/忽略后才写规则文件。 */
  const [ruleProposals, setRuleProposals] = useState<RuleProposal[]>([]);
  const [ruleProposalNotice, setRuleProposalNotice] = useState<string | null>(null);
  const [ruleProposalBusyId, setRuleProposalBusyId] = useState<string | null>(null);
  const ruleProposalsSeqRef = useRef(0);

  const refreshNotifications = useCallback(async () => {
    if (!ws.conn.configured) return;
    const seq = ++notificationsSeqRef.current;
    const result = await fetchNotifications(ws.conn);
    if (seq !== notificationsSeqRef.current) return;
    if (result.data) {
      setNotifications(result.data.notifications);
      setUnreadCount(result.data.unreadCount);
    }
  }, [ws.conn.configured, ws.conn.wsUrl, ws.conn.token]);

  // 连接就绪、收到会改变通知的 WS 事件（turn.end / schedule.fired）时刷新。
  useEffect(() => {
    if (!ws.ready) return;
    void refreshNotifications();
  }, [ws.ready, ws.notificationEventVersion, refreshNotifications]);

  const refreshRuleProposals = useCallback(async () => {
    if (!ws.conn.configured) return;
    const seq = ++ruleProposalsSeqRef.current;
    const result = await fetchRuleProposals(ws.conn);
    if (seq !== ruleProposalsSeqRef.current) return;
    if (result.data) setRuleProposals(result.data.proposals);
  }, [ws.conn.configured, ws.conn.wsUrl, ws.conn.token]);

  // 连接就绪与每轮结束（turn.end）后拉取待确认规则；另延迟一次兜底，
  // 覆盖后台事实提炼线程在 turn.end 之后才写入提议的场景。
  useEffect(() => {
    if (!ws.ready) return;
    void refreshRuleProposals();
    const timer = window.setTimeout(() => void refreshRuleProposals(), 1200);
    return () => window.clearTimeout(timer);
  }, [ws.ready, ws.notificationEventVersion, refreshRuleProposals]);

  const handleSaveRuleProposal = useCallback(
    async (proposal: RuleProposal) => {
      if (ruleProposalBusyId) return;
      setRuleProposalBusyId(proposal.id);
      setRuleProposalNotice(null);
      const result = await saveRuleProposal(ws.conn, proposal.id);
      setRuleProposalBusyId(null);
      if (result.data?.ok) {
        setRuleProposals((prev) => prev.filter((item) => item.id !== proposal.id));
        setRuleProposalNotice("规则已保存，下一轮生效。");
      } else if (result.error) {
        setRuleProposalNotice(result.error);
      }
    },
    [ruleProposalBusyId, ws.conn],
  );

  const handleDismissRuleProposal = useCallback(
    async (proposal: RuleProposal) => {
      if (ruleProposalBusyId) return;
      setRuleProposalBusyId(proposal.id);
      setRuleProposalNotice(null);
      const result = await dismissRuleProposal(ws.conn, proposal.id);
      setRuleProposalBusyId(null);
      if (result.data?.ok) {
        setRuleProposals((prev) => prev.filter((item) => item.id !== proposal.id));
      } else if (result.error) {
        setRuleProposalNotice(result.error);
      }
    },
    [ruleProposalBusyId, ws.conn],
  );

  // 每 30 秒低频刷新，兜底后台定时任务等无 WS 事件的场景。
  useEffect(() => {
    if (!ws.ready) return;
    const timer = window.setInterval(() => {
      void refreshNotifications();
    }, NOTIFICATIONS_POLL_MS);
    return () => window.clearInterval(timer);
  }, [ws.ready, refreshNotifications]);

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
  /** F8：懒加载更早消息时记录滚动位置，载入后保持视口不跳。 */
  const prependAnchorRef = useRef<{ scrollHeight: number; scrollTop: number } | null>(null);
  const loadingEarlierRef = useRef(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [earlierError, setEarlierError] = useState<string | null>(null);

  const active = state.sessions.find((s) => s.info.id === state.activeId) ?? null;
  const loadEarlierHistory = useCallback(
    async (session: SessionState) => {
      if (loadingEarlierRef.current) return;
      const beforeSeq = session.historyTruncatedBefore;
      if (beforeSeq == null || beforeSeq <= 1) return;
      loadingEarlierRef.current = true;
      setLoadingEarlier(true);
      setEarlierError(null);
      const el = transcriptRef.current;
      const anchor = el ? { scrollHeight: el.scrollHeight, scrollTop: el.scrollTop } : null;
      const result = await fetchSessionEvents(ws.conn, session.info.id, {
        beforeSeq,
        limit: 50,
      });
      loadingEarlierRef.current = false;
      setLoadingEarlier(false);
      if (result.error) {
        setEarlierError(result.error);
        return;
      }
      if (anchor) prependAnchorRef.current = anchor;
      const nextTruncated =
        result.hasMore && result.oldestSeq != null ? result.oldestSeq : undefined;
      dispatch({
        type: "prepend-events",
        sessionId: session.info.id,
        events: result.events,
        nextTruncatedBefore: nextTruncated,
      });
    },
    [ws.conn],
  );
  const handleTranscriptScroll = () => {
    const el = transcriptRef.current;
    if (!el || !active) return;
    if (el.scrollTop > 8) return;
    if (active.historyTruncatedBefore == null) return;
    if (loadingEarlierRef.current) return;
    void loadEarlierHistory(active);
  };
  const canStop = hasLiveTurn(active);
  /** 侧栏/顶部并行任务计数：只算 /api/sessions 明确报告 active 的会话。 */
  const activeCount = useMemo(
    () => state.sessions.filter((session) => session.info.active).length,
    [state.sessions],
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

  // 斜杠命令元信息只读一次；失败时保留空列表，不影响普通输入。
  useEffect(() => {
    if (!ws.conn.configured) return;
    const controller = new AbortController();
    void fetchCommands(ws.conn, controller.signal).then((result) => {
      if (result.data) setCommands(result.data);
    });
    return () => controller.abort();
  }, [ws.conn.configured, ws.conn.wsUrl, ws.conn.token]);

  // 输入以 / 开头且尚未输入空格时，展示命令补全候选。
  const commandQuery =
    draft.startsWith("/") && !/\s/.test(draft) ? draft.slice(1).toLowerCase() : null;
  const filteredCommands = useMemo(() => {
    if (commandQuery === null) return [];
    return commands.filter((command) => command.name.toLowerCase().includes(commandQuery));
  }, [commands, commandQuery]);
  const showCommandMenu =
    commandQuery !== null && !completionDismissed && filteredCommands.length > 0;
  const activeCommandIndex =
    filteredCommands.length > 0 ? Math.min(commandIndex, filteredCommands.length - 1) : 0;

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

  // 审批若已在别处解决（超时/另一窗口），重连后不要再补发一个过期决定。
  useEffect(() => {
    let dropped = false;
    for (const id of Array.from(queuedApprovalsRef.current.keys())) {
      const alive = state.sessions.some((s) =>
        s.pendingApprovals.some((approval) => approval.id === id),
      );
      if (!alive) {
        queuedApprovalsRef.current.delete(id);
        dropped = true;
      }
    }
    if (dropped && queuedApprovalsRef.current.size === 0) setApprovalNotice(null);
  }, [state.sessions]);

  // 重连成功后补发断线期间点下的审批；卡片在此前保持未决态。
  useEffect(() => {
    if (!ws.ready || queuedApprovalsRef.current.size === 0) return;
    for (const [id, queued] of Array.from(queuedApprovalsRef.current)) {
      if (!ws.sendApproval(id, queued.decision)) continue;
      queuedApprovalsRef.current.delete(id);
      dispatch({
        type: "approval-decided",
        sessionId: queued.sessionId,
        id,
        decision: queued.decision,
      });
    }
    if (queuedApprovalsRef.current.size === 0) setApprovalNotice(null);
  }, [ws.ready, ws.sendApproval, approvalQueueVersion]);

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
      clearCursor(ws.conn.wsUrl, session.info.id);
      return true;
    }
    const result = await ws.deleteSession(session.info.id);
    if (result.error) {
      setOpError(result.error);
      return false;
    }
    setOpError(null);
    dispatch({ type: "delete-session", sessionId: session.info.id });
    // 该 id 若以后被复用，不能继承已删会话的事件游标。
    clearCursor(ws.conn.wsUrl, session.info.id);
    void ws.reloadSessions(showArchived);
    return true;
  };

  const toggleArchived = () => {
    const next = !showArchived;
    setShowArchived(next);
    void ws.reloadSessions(next);
  };

  const modelOptions = useMemo(() => withSelectedModel(catalog.models, model), [catalog.models, model]);

  // 自动滚动到底部；懒加载更早消息时改为保持当前视口位置。
  useEffect(() => {
    const el = transcriptRef.current;
    if (!el) return;
    const anchor = prependAnchorRef.current;
    if (anchor) {
      prependAnchorRef.current = null;
      el.scrollTop = el.scrollHeight - anchor.scrollHeight + anchor.scrollTop;
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [active, active?.blocks]);

  // 断线重连后要复活的会话：非草稿且本地状态不是 idle（生成中/已认领回合/待审批）。
  // 只订阅 active 会话会让其它会话永远停在断线前的「生成中」。
  const resumeIds = useMemo(
    () =>
      state.sessions
        .filter(
          (s) =>
            !s.local &&
            (s.isStreaming || Boolean(s.activeRequestId) || s.pendingApprovals.length > 0),
        )
        .map((s) => s.info.id)
        .sort()
        .join("|"),
    [state.sessions],
  );

  // 活动会话一变就订阅（幂等，只发一帧）。本地草稿等首次 prompt 后再订阅：
  // sendPrompt 会登记订阅，事件不丢，也不为草稿 id 提前建订阅。
  // 重连后除活动会话外，所有非 idle 会话也补一次 subscribe，靠 snapshot 对账。
  useEffect(() => {
    if (!ws.ready) return;
    if (state.activeId && !active?.local) ws.subscribe(state.activeId);
    for (const id of resumeIds.split("|")) {
      if (id) ws.subscribe(id);
    }
  }, [state.activeId, ws.ready, resumeIds, ws.subscribe]);

  // 并行任务进度来自 /api/sessions 的 active 字段；WS 只在 turn.end 等时刻
  // 刷新列表，长回合期间靠低频轮询让侧栏徽标/顶部计数保持新鲜。
  useEffect(() => {
    if (!ws.ready) return;
    const timer = window.setInterval(() => {
      void ws.reloadSessions();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [ws.ready, ws.reloadSessions]);

  const selectSession = (id: string) => {
    setRetryNotice(null);
    dispatch({ type: "switch", sessionId: id });
  };

  /** 点击通知：标已读，并跳转到对应会话。 */
  const openNotification = (item: NotificationItem) => {
    setNotificationsOpen(false);
    if (!item.read) {
      setNotifications((previous) =>
        previous.map((entry) => (entry.id === item.id ? { ...entry, read: true } : entry)),
      );
      setUnreadCount((count) => Math.max(0, count - 1));
      void markNotificationRead(ws.conn, item.id).then((result) => {
        if (result.error) void refreshNotifications();
      });
    }
    if (item.sessionId) {
      const target = item.sessionId;
      if (sessionsRef.current.some((session) => session.info.id === target)) {
        selectSession(target);
      } else {
        void ws.reloadSessions(true).then(() => selectSession(target));
      }
    }
  };

  /** R21：操作记录页「跳到会话」→ 关闭抽屉并切到对应会话。 */
  const openSessionFromOps = (target: string) => {
    setOpsOpen(false);
    if (sessionsRef.current.some((session) => session.info.id === target)) {
      selectSession(target);
    } else {
      void ws.reloadSessions(true).then(() => selectSession(target));
    }
  };

  // F1：点击 Windows 系统通知 → 主进程负责聚焦窗口，这里跳到对应会话。
  useEffect(() => {
    const bridge = window.personalAgent;
    if (typeof bridge?.onNotificationJump !== "function") return;
    const unsubscribe = bridge.onNotificationJump((payload) => {
      const target =
        payload && typeof payload.sessionId === "string" ? payload.sessionId.trim() : "";
      if (!target) return;
      setNotificationsOpen(false);
      setRetryNotice(null);
      if (sessionsRef.current.some((session) => session.info.id === target)) {
        dispatch({ type: "switch", sessionId: target });
      } else {
        void ws.reloadSessions(true).then(() =>
          dispatch({ type: "switch", sessionId: target }),
        );
      }
    });
    return typeof unsubscribe === "function" ? unsubscribe : undefined;
  }, [ws.reloadSessions]);

  /** F12：通知上的「撤回」操作（延迟发信窗口内）。 */
  const withdrawNotification = (item: NotificationItem) => {
    const queueId = item.actionRef;
    if (!queueId) return;
    setNotifications((previous) =>
      previous.map((entry) =>
        entry.id === item.id ? { ...entry, actionLabel: "", actionRef: null } : entry,
      ),
    );
    void withdrawQueuedMail(ws.conn, queueId).then(() => {
      void refreshNotifications();
    });
  };

  /** 全部标为已读（乐观更新，失败时回滚并重新拉取）。 */
  const markAllRead = () => {
    const previous = notifications;
    const previousUnread = unreadCount;
    setNotifications((entries) => entries.map((entry) => ({ ...entry, read: true })));
    setUnreadCount(0);
    void markAllNotificationsRead(ws.conn).then((result) => {
      if (result.error) {
        setNotifications(previous);
        setUnreadCount(previousUnread);
        void refreshNotifications();
      }
    });
  };

  /** 执行斜杠命令：不发送 prompt 帧，改走 POST /api/command。 */
  const executeCommand = (raw: string) => {
    const text = raw.trim();
    if (!text || !ws.conn.configured) return;
    setRetryNotice(null);
    const sessionId = state.activeId ?? newSessionId();
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    commandSeqRef.current += 1;
    const id = `command-${commandSeqRef.current}`;
    dispatch({ type: "local-command", sessionId, id, command: text });
    setRetryNotice(null);
    setDraft("");
    setCompletionDismissed(false);
    setCommandIndex(0);
    promptHistoryRef.current = idleNavigation(
      appendHistory(promptHistoryRef.current.entries, text),
    );
    void runCommand(ws.conn, text, sessionId).then((result) => {
      const failed = Boolean(result.error);
      dispatch({
        type: "command-result",
        sessionId,
        id,
        text: failed ? result.error ?? "命令执行失败" : result.data ?? "",
        error: failed,
      });
    });
  };

  /** F13：撤销某个会话最近一轮的文件改动。
   *  先调用 /undo 拿清单并让用户确认，确认后再调用 /undo confirm 真正恢复。 */
  const undoSessionFiles = (sessionId: string) => {
    if (!ws.conn.configured) return;
    const recordCommand = (command: string, text: string, error = false) => {
      commandSeqRef.current += 1;
      const id = `command-${commandSeqRef.current}`;
      dispatch({ type: "local-command", sessionId, id, command });
      dispatch({ type: "command-result", sessionId, id, text, error });
    };
    void runCommand(ws.conn, "/undo", sessionId).then((preview) => {
      if (preview.error) {
        recordCommand("/undo", preview.error, true);
        return;
      }
      const listing = preview.data ?? "";
      const confirmed =
        typeof window !== "undefined" && typeof window.confirm === "function"
          ? window.confirm(`${listing}\n\n确认撤销以上文件改动？`)
          : false;
      if (!confirmed) {
        recordCommand("/undo", `${listing}\n（已取消，未修改文件）`);
        return;
      }
      return runCommand(ws.conn, "/undo confirm", sessionId).then((result) => {
        recordCommand(
          "/undo confirm",
          result.error ? result.error : result.data ?? "",
          Boolean(result.error),
        );
      });
    });
  };

  const send = () => {
    const text = draft.trim();
    if (!text) return;
    if (text.startsWith("/")) {
      executeCommand(text);
      return;
    }
    if (!ws.ready) return;
    setRetryNotice(null);
    const sessionId = state.activeId ?? newSessionId();
    const requestId = newRequestId();
    // 新建会话先本地插入；首次 prompt 到达 daemon 时才在服务端落库。
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    const mode = planMode ? "plan" : "normal";
    dispatch({
      type: "local-user",
      sessionId,
      text,
      requestId,
      mode,
      permission,
      model,
    });
    // sendPrompt 内部登记订阅（daemon 在 prompt 路径自动订阅），无需额外帧。
    const sent = ws.sendPrompt(
      requestId,
      sessionId,
      text,
      mode,
      permission,
      model,
    );
    if (!sent) {
      // socket 在 ready 检查与 send 之间断掉：不能把这条消息留在「已发送」。
      dispatch({
        type: "receipt",
        msg: {
          type: "receipt",
          requestId,
          status: "rejected",
          sessionId,
          message: "连接已断，消息未发送；重连后再试。",
        },
      });
    }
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

  // -------------------------------------------------------------------------
  // P4-5 语音输入：MediaRecorder → /api/transcribe → 插入光标处
  // -------------------------------------------------------------------------
  const stopMediaTracks = () => {
    const stream = mediaStreamRef.current;
    mediaStreamRef.current = null;
    stream?.getTracks().forEach((track) => {
      try {
        track.stop();
      } catch {
        // 轨道已结束。
      }
    });
  };

  const insertDictation = (text: string) => {
    const el = textareaRef.current;
    const current = el?.value ?? draft;
    const start = el?.selectionStart ?? current.length;
    const end = el?.selectionEnd ?? current.length;
    setDraft(`${current.slice(0, start)}${text}${current.slice(end)}`);
    requestAnimationFrame(() => {
      const node = textareaRef.current;
      if (!node) return;
      const position = start + text.length;
      node.focus();
      try {
        node.setSelectionRange(position, position);
      } catch {
        // 某些环境不支持 selection API；文本已插入即可。
      }
    });
  };

  const uploadDictation = async (blob: Blob) => {
    try {
      const response = await fetch(
        `${httpOrigin(ws.conn.wsUrl)}/api/transcribe?language=zh`,
        {
          method: "POST",
          headers: {
            "X-PA-Token": ws.conn.token,
            "Content-Type": blob.type || "audio/webm",
          },
          body: blob,
        },
      );
      let body: unknown = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      const payload =
        typeof body === "object" && body !== null
          ? (body as Record<string, unknown>)
          : {};
      if (!response.ok) {
        const detail =
          typeof payload.error === "string" && payload.error
            ? payload.error
            : `HTTP ${response.status}`;
        throw new Error(
          detail.startsWith("语音转写") ? detail : `语音转写失败：${detail}`,
        );
      }
      const text = typeof payload.text === "string" ? payload.text.trim() : "";
      if (!text) throw new Error("语音转写失败：没有识别到语音内容");
      if (!dictationMountedRef.current) return;
      insertDictation(text);
      setDictationState("idle");
      setDictationError(null);
    } catch (error) {
      if (!dictationMountedRef.current) return;
      const detail =
        error instanceof TypeError
          ? "网络连接失败，请检查 daemon 是否在运行。"
          : error instanceof Error
            ? error.message
            : String(error);
      setDictationState("error");
      setDictationError(
        detail.startsWith("语音转写") ? detail : `语音转写失败：${detail}`,
      );
    }
  };

  const handleRecordingStop = (recorder: MediaRecorder) => {
    if (recordTimerRef.current !== undefined) {
      window.clearInterval(recordTimerRef.current);
      recordTimerRef.current = undefined;
    }
    stopMediaTracks();
    recorderRef.current = null;
    const blob = new Blob(recordChunksRef.current, {
      type: recorder.mimeType || "audio/webm",
    });
    recordChunksRef.current = [];
    if (!dictationMountedRef.current) return;
    if (blob.size === 0) {
      setDictationState("error");
      setDictationError("没有录到音频，请重试。");
      return;
    }
    setDictationState("transcribing");
    void uploadDictation(blob);
  };

  const startRecording = async () => {
    setDictationError(null);
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices?.getUserMedia ||
      typeof MediaRecorder === "undefined"
    ) {
      setDictationState("error");
      setDictationError(
        "当前浏览器不支持录音（需要 MediaRecorder / getUserMedia）。",
      );
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!dictationMountedRef.current) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      mediaStreamRef.current = stream;
      let recorder: MediaRecorder;
      try {
        const preferred = "audio/webm;codecs=opus";
        recorder = MediaRecorder.isTypeSupported?.(preferred)
          ? new MediaRecorder(stream, { mimeType: preferred })
          : new MediaRecorder(stream);
      } catch {
        recorder = new MediaRecorder(stream);
      }
      recordChunksRef.current = [];
      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          recordChunksRef.current.push(event.data);
        }
      };
      recorder.onstop = () => handleRecordingStop(recorder);
      recorder.onerror = () => {
        if (recordTimerRef.current !== undefined) {
          window.clearInterval(recordTimerRef.current);
          recordTimerRef.current = undefined;
        }
        stopMediaTracks();
        recorderRef.current = null;
        setDictationState("error");
        setDictationError("录音失败，请重试。");
      };
      recorderRef.current = recorder;
      recordStartedRef.current = Date.now();
      setRecordSeconds(0);
      setDictationState("recording");
      recorder.start();
      recordTimerRef.current = window.setInterval(() => {
        setRecordSeconds(
          Math.floor((Date.now() - recordStartedRef.current) / 1000),
        );
      }, 1000);
    } catch (error) {
      stopMediaTracks();
      const name = (error as { name?: string } | null)?.name;
      setDictationState("error");
      if (
        name === "NotAllowedError" ||
        name === "SecurityError" ||
        name === "PermissionDeniedError"
      ) {
        setDictationError(
          "麦克风权限被拒绝：请在系统/浏览器设置中允许后重试。",
        );
      } else {
        const detail = error instanceof Error ? error.message : String(error);
        setDictationError(`无法打开麦克风：${detail}`);
      }
    }
  };

  const stopRecording = () => {
    if (recordTimerRef.current !== undefined) {
      window.clearInterval(recordTimerRef.current);
      recordTimerRef.current = undefined;
    }
    const recorder = recorderRef.current;
    if (recorder && recorder.state !== "inactive") {
      try {
        recorder.stop();
      } catch {
        stopMediaTracks();
        recorderRef.current = null;
        setDictationState("error");
        setDictationError("停止录音失败，请重试。");
      }
    } else {
      stopMediaTracks();
      setDictationState("idle");
    }
  };

  const toggleDictation = () => {
    if (dictationState === "recording") {
      stopRecording();
      return;
    }
    if (dictationState === "transcribing") return;
    void startRecording();
  };

  useEffect(() => {
    dictationMountedRef.current = true;
    return () => {
      dictationMountedRef.current = false;
      if (recordTimerRef.current !== undefined) {
        window.clearInterval(recordTimerRef.current);
        recordTimerRef.current = undefined;
      }
      const recorder = recorderRef.current;
      if (recorder && recorder.state !== "inactive") {
        try {
          recorder.stop();
        } catch {
          // 组件卸载时录音器可能已失效。
        }
      }
      recorderRef.current = null;
      stopMediaTracks();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /** 重试失败横幅绑定的那一轮：原样重发该轮输入，并沿用该轮设置（可用时）。 */
  const retryFailedTurn = () => {
    const failed = active?.failedTurn;
    if (!active || !failed || !failed.text.trim()) return;
    if (hasLiveTurn(active) || !ws.ready) return;
    if (retryPendingRef.current.has(active.info.id)) return;
    // B07：失败轮如果已经有成功的副作用工具，重发会再执行一遍；超时/中断
    // 导致副作用状态未知时同样不能重放。两种情况只提示，不发送任何帧。
    const lastAssistant = active.blocks
      .slice()
      .reverse()
      .find((block) => block.kind === "assistant");
    const risk = lastAssistant ? retrySideEffectRisk(lastAssistant) : undefined;
    if (risk === "success") {
      setRetryNotice(
        "这一轮已成功执行会改变系统的工具，重试会重复副作用。已阻止重发；请确认结果后手动发送新请求。",
      );
      return;
    }
    if (risk === "unknown") {
      setRetryNotice(
        "这一轮有工具超时或中断，副作用状态未知（可能已写入或已执行）。已阻止重试；请先核对实际状态，再手动发送新请求。",
      );
      return;
    }
    setRetryNotice(null);

    const requestId = newRequestId();
    const sessionId = active.info.id;
    const mode = failed.mode ?? (planMode ? "plan" : "normal");
    const permissionForRetry = failed.permission === undefined ? permission : failed.permission;
    const modelForRetry = failed.model ?? model;

    // 立即清掉错误横幅：local-user 清 failedTurn/lastError，并把这一轮的
    // 原始输入作为新的乐观消息显示出来（不采用当前草稿或后来的输入）。
    dispatch({
      type: "local-user",
      sessionId,
      text: failed.text,
      requestId,
      mode,
      permission: permissionForRetry,
      model: modelForRetry,
    });

    const pending = { requestId };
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
      sessionId,
      failed.text,
      mode,
      permissionForRetry,
      modelForRetry,
    );
    if (!sent) {
      dispatch({
        type: "receipt",
        msg: {
          type: "receipt",
          requestId,
          status: "rejected",
          sessionId,
          message: "连接已断，重试未发送；请重连后再试。",
        },
      });
      clearRetryPending(sessionId, "连接已断，重试未发送；请重连后再试。");
    }
  };

  const newSession = () => {
    dispatch({ type: "new-session", sessionId: newSessionId() });
  };

  /** R14 收件箱「让 agent 起草回复」：新建会话并把带 untrusted 包裹的邮件作为首条消息发送。 */
  const startDraftReply = (prompt: string) => {
    const text = prompt.trim();
    if (!text) return;
    if (!ws.ready) {
      setRetryNotice("连接未就绪，起草回复未发送；请重新连接后再试。");
      return;
    }
    setOpsOpen(false);
    setRetryNotice(null);
    const sessionId = newSessionId();
    const requestId = newRequestId();
    dispatch({ type: "new-session", sessionId });
    const mode = planMode ? "plan" : "normal";
    dispatch({
      type: "local-user",
      sessionId,
      text,
      requestId,
      mode,
      permission,
      model,
    });
    const sent = ws.sendPrompt(requestId, sessionId, text, mode, permission, model);
    if (!sent) {
      dispatch({
        type: "receipt",
        msg: {
          type: "receipt",
          requestId,
          status: "rejected",
          sessionId,
          message: "连接已断，消息未发送；重连后再试。",
        },
      });
    }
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
    const composing = e.nativeEvent.isComposing || composingRef.current;
    if (showCommandMenu && !composing) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setCommandIndex((activeCommandIndex + 1) % filteredCommands.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setCommandIndex(
          (activeCommandIndex - 1 + filteredCommands.length) % filteredCommands.length,
        );
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        setDraft(`/${filteredCommands[activeCommandIndex].name}`);
        setCompletionDismissed(true);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setCompletionDismissed(true);
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      // 输入法组合期间的 Enter 是在选候选词，不能当发送；Safari/旧 Chromium
      // 的 isComposing 不可靠，composingRef 由 onCompositionStart/End 兜底。
      if (composing) return;
      e.preventDefault();
      if (showCommandMenu) {
        executeCommand(`/${filteredCommands[activeCommandIndex].name}`);
        return;
      }
      send();
      return;
    }
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    // 带修饰键、输入法组合中、有选区或光标不在开头时都不拦截方向键。
    if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.nativeEvent.isComposing || composingRef.current) return;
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
        {activeCount > 0 && (
          <span
            className="running-count"
            role="status"
            data-active-count={activeCount}
            title={state.sessions
              .filter((session) => session.info.active)
              .map(
                (session) =>
                  `${sessionTitle(session)}：${session.info.active?.currentTool ?? "运行中"}`,
              )
              .join("\n")}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 5,
              padding: "3px 9px",
              borderRadius: 999,
              border: "1px solid var(--warning)",
              color: "var(--warning)",
              fontSize: 12,
            }}
          >
            <Spinner size={11} />
            {activeCount} 个任务运行中
          </span>
        )}
        <span className="conn-pill" data-state={state.conn} title={state.connDetail ?? ""}>
          <span className="dot" />
          {CONN_LABELS[state.conn]}
        </span>
        <div className="notification-center">
          <button
            type="button"
            className="notif-bell"
            aria-label={unreadCount > 0 ? `通知（${unreadCount} 条未读）` : "通知"}
            aria-expanded={notificationsOpen}
            title="通知中心"
            onClick={() => setNotificationsOpen((open) => !open)}
          >
            <span aria-hidden="true">🔔</span>
            {unreadCount > 0 && (
              <span className="notif-badge" data-count={unreadCount}>
                {unreadCount > 99 ? "99+" : unreadCount}
              </span>
            )}
          </button>
          {notificationsOpen && (
            <div className="notif-panel" role="dialog" aria-label="通知列表">
              <div className="notif-head">
                <span className="notif-panel-title">通知</span>
                {unreadCount > 0 && (
                  <button type="button" className="notif-read-all" onClick={markAllRead}>
                    全部已读
                  </button>
                )}
              </div>
              {notifications.length === 0 ? (
                <div className="notif-empty">暂无通知</div>
              ) : (
                <ul className="notif-list">
                  {notifications.map((item) => (
                    <li key={item.id} style={{ display: "flex", alignItems: "stretch", gap: 4 }}>
                      <button
                        type="button"
                        className={`notif-item${item.read ? " read" : " unread"}`}
                        data-read={item.read ? "true" : "false"}
                        data-notification-id={item.id}
                        onClick={() => openNotification(item)}
                      >
                        <span className="notif-item-title">{redactSecrets(item.title)}</span>
                        <span className="notif-item-body">{redactSecrets(item.body)}</span>
                      </button>
                      {item.actionLabel && item.actionRef && (
                        <button
                          type="button"
                          className="ops-btn notif-action"
                          data-action-ref={item.actionRef}
                          aria-label={`${item.actionLabel} ${item.title}`}
                          onClick={() => withdrawNotification(item)}
                        >
                          {redactSecrets(item.actionLabel)}
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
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
              onUndo={() => undoSessionFiles(s.info.id)}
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
        <div className="transcript" ref={transcriptRef} onScroll={handleTranscriptScroll}>
          {active?.historyTruncatedBefore != null && (
            <div
              className="history-gap"
              role="status"
              title={`seq < ${active.historyTruncatedBefore} 的历史事件本次未补发`}
            >
              更早的历史未加载（缺口）
              {loadingEarlier ? (
                <span> 正在加载…</span>
              ) : (
                <button
                  type="button"
                  className="history-load-earlier"
                  onClick={() => void loadEarlierHistory(active)}
                  disabled={active.historyTruncatedBefore <= 1}
                >
                  加载更早消息
                </button>
              )}
              {earlierError && (
                <span className="history-error" role="alert">
                  {" "}
                  {earlierError}
                </span>
              )}
            </div>
          )}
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

        {active?.failedTurn ? (
          <div className="error-banner" role="alert">
            <span>
              这一轮失败：{redactSecrets(clipOneLine(active.failedTurn.text, 40) || "（原始输入不可用）")}
              （错误码：{active.failedTurn.code}）
              {active.failedTurn.message
                ? ` — ${redactSecrets(clipOneLine(active.failedTurn.message, 160))}`
                : ""}
            </span>
            <button
              type="button"
              onClick={retryFailedTurn}
              disabled={!ws.ready || hasLiveTurn(active) || !active.failedTurn.text.trim()}
              title="重新发送这一轮的原始输入（沿用该轮的模型/权限/模式）"
            >
              重试这一轮
            </button>
          </div>
        ) : state.lastError ? (
          <div className="error-banner" role="alert">
            <span>{redactSecrets(state.lastError)}</span>
            <button type="button" onClick={() => dispatch({ type: "dismiss-error" })}>
              知道了
            </button>
          </div>
        ) : null}

        {retryNotice && (
          <div className="retry-notice" role="status">
            <span>{retryNotice}</span>
            <button type="button" onClick={() => setRetryNotice(null)}>
              知道了
            </button>
          </div>
        )}

        {approvalNotice && (
          <div className="retry-notice" role="status">
            <span>{approvalNotice}</span>
            <button type="button" onClick={() => setApprovalNotice(null)}>
              知道了
            </button>
          </div>
        )}

        {dictationError && (
          <div className="error-banner" role="alert">
            <span>{dictationError}</span>
            <button
              type="button"
              onClick={() => {
                setDictationError(null);
                setDictationState("idle");
              }}
            >
              知道了
            </button>
          </div>
        )}

        {ruleProposals.length > 0 && (
          <div className="rule-proposal-card" role="region" aria-label="待确认规则">
            <div className="rule-proposal-title">要不要把这条记成规则？</div>
            <ul className="rule-proposal-list">
              {ruleProposals.map((proposal) => (
                <li key={proposal.id} data-rule-proposal-id={proposal.id}>
                  <span className="rule-proposal-scope">
                    {proposal.scope === "user" ? "用户规则" : "项目规则"}
                  </span>
                  <span className="rule-proposal-text">{redactSecrets(proposal.rule)}</span>
                  <button
                    type="button"
                    className="ops-btn"
                    aria-label={`保存规则 ${proposal.id}`}
                    disabled={ruleProposalBusyId !== null}
                    onClick={() => void handleSaveRuleProposal(proposal)}
                  >
                    保存为规则
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    aria-label={`忽略规则 ${proposal.id}`}
                    disabled={ruleProposalBusyId !== null}
                    onClick={() => void handleDismissRuleProposal(proposal)}
                  >
                    忽略
                  </button>
                </li>
              ))}
            </ul>
            {ruleProposalNotice && (
              <div className="rule-proposal-notice" role="status">
                {ruleProposalNotice}
              </div>
            )}
          </div>
        )}

        {active &&
          active.pendingApprovals.map((a) => {
            const diff = a.tool === "edit_file" ? editFileDiff(a.params) : null;
            const preview =
              a.tool === "apply_patch" || a.tool === "browser_click" || a.tool === "browser_fill"
                ? a.preview
                : undefined;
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
                          const sent = ws.sendApproval(a.id, decision);
                          if (!sent) {
                            // 保持未决态并把决定排队；重连后由 effect 补发。
                            queuedApprovalsRef.current.set(a.id, {
                              sessionId: active.info.id,
                              decision,
                            });
                            setApprovalNotice("连接已断，审批将在重连后自动重发。");
                            setApprovalQueueVersion((version) => version + 1);
                            return;
                          }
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
          <div className="composer-input">
            <button
              type="button"
              className="mic-btn"
              data-state={dictationState}
              onClick={toggleDictation}
              disabled={!ws.ready || dictationState === "transcribing"}
              aria-label={
                dictationState === "recording"
                  ? "停止录音"
                  : dictationState === "transcribing"
                    ? "正在转写"
                    : dictationState === "error"
                      ? "语音输入（点击重试）"
                      : "开始语音输入"
              }
              title={
                dictationState === "recording"
                  ? "停止录音"
                  : dictationState === "transcribing"
                    ? "正在转写…"
                    : dictationState === "error"
                      ? "语音输入（点击重试）"
                      : "语音输入"
              }
            >
              {dictationState === "recording" ? (
                <>
                  <span className="mic-dot" aria-hidden="true">
                    ●
                  </span>
                  <span className="mic-time">{formatRecordTime(recordSeconds)}</span>
                </>
              ) : dictationState === "transcribing" ? (
                <>
                  <Spinner size={12} />
                  <span className="mic-label">转写中</span>
                </>
              ) : (
                <span aria-hidden="true">🎤</span>
              )}
            </button>
            {showCommandMenu && (
              <div className="command-menu" role="listbox" aria-label="斜杠命令补全">
                {filteredCommands.map((command, index) => (
                  <div
                    key={command.name}
                    role="option"
                    aria-selected={index === activeCommandIndex}
                    className={`command-option${index === activeCommandIndex ? " active" : ""}`}
                    onMouseDown={(event) => {
                      event.preventDefault();
                      setDraft(`/${command.name}`);
                      setCompletionDismissed(true);
                    }}
                  >
                    <span className="command-name">/{command.name}</span>
                    <span className="command-desc">{command.description}</span>
                  </div>
                ))}
              </div>
            )}
            <textarea
              ref={textareaRef}
              value={draft}
              placeholder="输入消息，Enter 发送，Shift+Enter 换行；/ 执行命令"
              onChange={(e) => {
                setDraft(e.target.value);
                setCommandIndex(0);
                setCompletionDismissed(false);
              }}
              onKeyDown={onKeyDown}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onBlur={() => {
                // 兜底：某些浏览器在失焦时只结束组合、不触发 compositionend。
                composingRef.current = false;
              }}
              disabled={!ws.ready}
            />
          </div>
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
          <div className="permission-note" role="note">
            auto 下读过外部内容后，任何写、执行、外发、建定时仍需确认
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
          onDraftReply={startDraftReply}
          onSelectSession={openSessionFromOps}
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
  onUndo,
}: {
  session: SessionState;
  active: boolean;
  onClick: () => void;
  onRename: (title: string) => Promise<boolean>;
  onArchive: () => void;
  onDelete: () => Promise<boolean>;
  onUndo: () => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [, setActiveTick] = useState(0);

  const activeRun = session.info.active ?? null;
  useEffect(() => {
    if (!activeRun?.turnId) return;
    // 只负责让“已运行秒数”每秒刷新；active 数据本身由 /api/sessions 轮询更新。
    const timer = window.setInterval(() => setActiveTick((tick) => tick + 1), 1000);
    return () => window.clearInterval(timer);
  }, [activeRun?.turnId]);

  const startedMs =
    activeRun?.startedAt != null ? activeRun.startedAt * 1000 : null;
  const elapsedMs = activeRun
    ? Math.max(
        Number(activeRun.elapsedMs) || 0,
        startedMs != null ? Date.now() - startedMs : 0,
      )
    : 0;
  const elapsedSec = Math.max(0, Math.floor(elapsedMs / 1000));
  const urgency = activeUrgency(elapsedSec);
  const urgencyColor =
    urgency === "danger"
      ? "var(--error)"
      : urgency === "warning"
        ? "var(--warning)"
        : "var(--success)";

  const metaParts: string[] = [];
  if (session.info.model) metaParts.push(session.info.model);
  const time = formatTime(session.info.updatedAt);
  if (time) metaParts.push(time);
  if (isArchived(session)) metaParts.push("已归档");
  if (!activeRun && hasLiveTurn(session)) metaParts.push("生成中");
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
      data-session-id={session.info.id}
    >
      <div className="session-row">
        <button type="button" className="session-main" onClick={onClick} title={session.info.id}>
          <span className="title">{sessionTitle(session)}</span>
          <span className="meta">{metaParts.join(" · ")}</span>
          {activeRun && (
            <span
              className="session-active"
              data-urgency={urgency}
              data-elapsed={elapsedSec}
              title={`回合 ${activeRun.turnId} · ${activeRun.toolCount} 次工具调用`}
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
                marginTop: 2,
                fontSize: 11,
                color: urgencyColor,
              }}
            >
              <Spinner size={10} />
              <span>{redactSecrets(activeRun.currentTool ?? "运行中")}</span>
              <span>{elapsedSec}s</span>
            </span>
          )}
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
          <button
            type="button"
            onClick={() => {
              setMenuOpen(false);
              onUndo();
            }}
          >
            撤销本轮文件改动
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