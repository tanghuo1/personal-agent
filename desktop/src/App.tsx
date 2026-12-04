// 三栏桌面布局：会话侧栏 / 转录区 / 编辑器。中文文案。

import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  initialState,
  reducer,
  sessionTitle,
  toolLabel,
  type AppState,
  type Block,
  type SessionState,
  type ToolCard,
} from "./state";
import { newRequestId } from "./protocol";
import { redactSecrets, renderMarkdown, setRedactionSecrets } from "./markdown";
import { useWsClient } from "./ws";

const MODEL_OPTIONS = [
  "workbuddy/deepseek-v4.1-flash",
  "pdd/deepseek-v4.1-flash-1017",
  "maas-qianwenaiapi/deepseek-v4.1-flash-1017",
  "minimax-code/MiniMax-M3",
  "jet-hub-officeace/deepseek-v4.1-flash",
  "group/never-stuck",
];
const PERMISSION_LABELS: Record<string, string> = {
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
};

/** 会话 id 需匹配 daemon 的 ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$。 */
function newSessionId(): string {
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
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

function ToolCardView({ tool }: { tool: ToolCard }) {
  const [open, setOpen] = useState(tool.status === "error");
  const icon =
    tool.status === "success" ? "✓" : tool.status === "error" ? "✗" : tool.status === "pending" ? "…" : "▸";
  const statusLabel =
    tool.status === "success" ? "完成" : tool.status === "error" ? "失败" : tool.status === "pending" ? "待执行" : "运行中";
  const paramsText = useMemo(() => {
    const entries = Object.entries(tool.params);
    if (entries.length === 0) return "";
    return entries.map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n");
  }, [tool.params]);

  return (
    <div className="tool-card" data-status={tool.status}>
      <div className="head" onClick={() => setOpen(!open)}>
        <span className="icon">{icon}</span>
        <span className="name">{toolLabel(tool.name)}</span>
        <span className="status">{statusLabel}</span>
      </div>
      {open && (
        <div className="body">
          {paramsText && (
            <>
              <div className="label">参数</div>
              <pre>{redactSecrets(paramsText)}</pre>
            </>
          )}
          {tool.result != null && (
            <>
              <div className="label">结果</div>
              <pre>{redactSecrets(tool.result)}</pre>
            </>
          )}
          {tool.error != null && (
            <>
              <div className="label">错误</div>
              <pre>{redactSecrets(tool.error)}</pre>
            </>
          )}
        </div>
      )}
    </div>
  );
}

function BlockView({ block }: { block: Block }) {
  if (block.kind === "user") {
    return <div className="msg user">{redactSecrets(block.text)}</div>;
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
      {block.usage?.totalTokens != null && <div className="usage">用量：{block.usage.totalTokens} tokens</div>}
    </div>
  );
}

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
  const [model, setModel] = useState(MODEL_OPTIONS[0]);
  const [permission, setPermission] = useState<"readonly" | "ask" | "auto">("ask");
  const [planMode, setPlanMode] = useState(false);

  const transcriptRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const active = state.sessions.find((s) => s.info.id === state.activeId) ?? null;
  const canStop = Boolean(active?.isStreaming && active.activeRequestId);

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
    dispatch({ type: "switch", sessionId: id });
  };

  const send = () => {
    const text = draft.trim();
    if (!text || !ws.ready) return;
    const sessionId = state.activeId ?? newSessionId();
    const requestId = newRequestId();
    // 新建会话先本地插入；首次 prompt 到达 daemon 时才在服务端落库。
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    dispatch({ type: "local-user", sessionId, text });
    // sendPrompt 内部登记订阅（daemon 在 prompt 路径自动订阅），无需额外帧。
    ws.sendPrompt(requestId, sessionId, text, planMode ? "plan" : "normal", permission, model);
    setDraft("");
  };

  const stop = () => {
    if (!active?.activeRequestId) return;
    const requestId = active.activeRequestId;
    ws.sendAbort(requestId, active.info.id);
    dispatch({ type: "abort-intent", sessionId: active.info.id });
  };

  const newSession = () => {
    dispatch({ type: "new-session", sessionId: newSessionId() });
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  };

  return (
    <div className="app">
      <header className="topbar">
        <h1>个人助理</h1>
        <span className="runtime">{state.runtimeId ? `运行实例 ${state.runtimeId}` : ws.conn.wsUrl}</span>
        <span className="conn-pill" data-state={state.conn} title={state.connDetail ?? ""}>
          <span className="dot" />
          {CONN_LABELS[state.conn]}
        </span>
      </header>

      <aside className="sidebar">
        <button className="new-btn" onClick={newSession}>
          ＋ 新建会话
        </button>
        <div className="session-list">
          {state.sessions.length === 0 && <div className="session-empty">暂无会话，点击上方新建。</div>}
          {state.sessions.map((s) => (
            <SessionItem
              key={s.info.id}
              session={s}
              active={s.info.id === state.activeId}
              onClick={() => selectSession(s.info.id)}
            />
          ))}
        </div>
        {state.sessionsError && (
          <div className="sidebar-error" title={state.sessionsError}>
            {state.sessionsError}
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

        {state.lastError && <div className="error-banner">{state.lastError}</div>}

        {active &&
          active.pendingApprovals.map((a) => (
            <div className="approval-bar" key={a.id}>
              <span>
                请求批准执行 <span className="tool-name">{toolLabel(a.tool)}</span>
              </span>
              <span className="params">{redactSecrets(JSON.stringify(a.params))}</span>
              <span className="actions">
                {(["allow_once", "allow_always", "deny"] as const).map((decision) => {
                  const label = decision === "allow_once" ? "允许一次" : decision === "allow_always" ? "始终允许" : "拒绝";
                  const cls = decision === "allow_once" ? "allow" : decision === "allow_always" ? "always" : "deny";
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
          ))}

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
            <select value={model} onChange={(e) => setModel(e.target.value)} title="模型">
              {MODEL_OPTIONS.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            <select
              value={permission}
              onChange={(e) => setPermission(e.target.value as "readonly" | "ask" | "auto")}
              title="权限模式"
            >
              {Object.entries(PERMISSION_LABELS).map(([v, label]) => (
                <option key={v} value={v}>
                  权限：{label}
                </option>
              ))}
            </select>
            <label className="plan-toggle">
              <input type="checkbox" checked={planMode} onChange={(e) => setPlanMode(e.target.checked)} />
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
          <div className="hint">
            {!ws.ready
              ? `正在连接 ${ws.conn.wsUrl} …`
              : `已就绪 · 权限：${PERMISSION_LABELS[permission]} · ${model}`}
          </div>
        </footer>
      </main>
    </div>
  );
}

// 侧栏条目：daemon 元数据（模型、更新时间）＋本地流式/待批准标记。
function SessionItem({
  session,
  active,
  onClick,
}: {
  session: SessionState;
  active: boolean;
  onClick: () => void;
}) {
  const metaParts: string[] = [];
  if (session.info.model) metaParts.push(session.info.model);
  const time = formatTime(session.info.updatedAt);
  if (time) metaParts.push(time);
  if (session.isStreaming) metaParts.push("生成中");
  if (session.pendingApprovals.length > 0) metaParts.push("待批准");
  return (
    <button className={`session-item${active ? " active" : ""}`} onClick={onClick} title={session.info.id}>
      <div className="title">{sessionTitle(session)}</div>
      <div className="meta">{metaParts.join(" · ")}</div>
    </button>
  );
}