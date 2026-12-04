// 三栏桌面布局：会话侧栏 / 转录区 / 编辑器。中文文案。

import { useEffect, useMemo, useReducer, useRef, useState } from "react";
import { marked } from "marked";
import { initialState, reducer, toolLabel, type AppState, type Block, type SessionState, type ToolCard } from "./state";
import { newRequestId } from "./protocol";
import { useWsClient } from "./ws";

// marked 同步模式，避免流式渲染闪烁。
marked.setOptions({ async: false, gfm: true, breaks: true });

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

function renderMarkdown(text: string): string {
  return marked.parse(text, { async: false }) as string;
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
              <pre>{paramsText}</pre>
            </>
          )}
          {tool.result != null && (
            <>
              <div className="label">结果</div>
              <pre>{tool.result}</pre>
            </>
          )}
          {tool.error != null && (
            <>
              <div className="label">错误</div>
              <pre>{tool.error}</pre>
            </>
          )}
        </div>
      )}
    </div>
  );
}

function BlockView({ block }: { block: Block }) {
  if (block.kind === "user") {
    return <div className="msg user">{block.text}</div>;
  }
  const html = renderMarkdown(block.text);
  return (
    <div className="msg assistant">
      {block.reasoning.length > 0 && (
        <details className="reasoning">
          <summary>思考过程</summary>
          <pre>{block.reasoning}</pre>
        </details>
      )}
      {block.tools.map((t) => (
        <ToolCardView key={t.key} tool={t} />
      ))}
      {(block.text.length > 0 || block.streaming) && (
        <div
          className="md"
          dangerouslySetInnerHTML={{ __html: html }}
        />
      )}
      {block.streaming && <span className="cursor" aria-hidden="true" />}
      {block.turnError && <div className="turn-error">{block.turnError}</div>}
      {block.usage && block.usage.totalTokens != null && (
        <div className="usage">用量：{block.usage.totalTokens} tokens</div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// 主组件
// ---------------------------------------------------------------------------

export default function App() {
  const [state, dispatch] = useReducer(reducer, undefined, initialState);
  const ws = useWsClient(dispatch);

  const [draft, setDraft] = useState("");
  const [model, setModel] = useState(MODEL_OPTIONS[0]);
  const [permission, setPermission] = useState<"readonly" | "ask" | "auto">("ask");
  const [planMode, setPlanMode] = useState(false);
  const [pendingRequestId, setPendingRequestId] = useState<string | null>(null);

  const transcriptRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const active = state.sessions.find((s) => s.info.id === state.activeId) ?? null;

  // 会话切换时同步路由兜底。
  useEffect(() => {
    if (state.activeId) ws.setActiveSession(state.activeId);
  }, [state.activeId, ws]);

  // 自动滚动到底部。
  useEffect(() => {
    const el = transcriptRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [active]);

  const send = () => {
    const text = draft.trim();
    if (!text || !ws.ready) return;
    const sessionId = state.activeId ?? newSessionId();
    const requestId = newRequestId();
    dispatch({ type: "local-user", sessionId, text });
    ws.sendPrompt(requestId, sessionId, text, planMode ? "plan" : "normal", permission, model);
    setPendingRequestId(requestId);
    setDraft("");
  };

  const stop = () => {
    if (!active || !pendingRequestId) return;
    ws.sendAbort(pendingRequestId, active.info.id);
    setPendingRequestId(null);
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
          {state.sessions.length === 0 && <div className="session-empty">暂无会话，点击右上角新建。</div>}
          {state.sessions.map((s) => (
            <SessionItem
              key={s.info.id}
              session={s}
              active={s.info.id === state.activeId}
              onClick={() => dispatch({ type: "switch", sessionId: s.info.id })}
            />
          ))}
        </div>
      </aside>

      <main className="main">
        <div className="transcript" ref={transcriptRef}>
          {!active && (
            <div className="empty-state">
              <div>还没有对话</div>
              <div>新建会话并输入第一条消息开始。</div>
            </div>
          )}
          {active &&
            active.blocks.map((b, i) => <BlockView key={`${b.kind}-${i}`} block={b} />)}
        </div>

        {state.lastError && <div className="error-banner">{state.lastError}</div>}

        {active &&
          active.pendingApprovals.map((a) => (
            <div className="approval-bar" key={a.id}>
              <span>
                请求批准执行 <span className="tool-name">{toolLabel(a.tool)}</span>
              </span>
              <span className="params">{JSON.stringify(a.params)}</span>
              <span className="actions">
                {([
                  ["allow_once", "允许一次", "allow"],
                  ["allow_always", "始终允许", "always"],
                  ["deny", "拒绝", "deny"],
                ] as const).map(([decision, label, cls]) => (
                  <button
                    key={decision}
                    className={cls}
                    disabled={a.status !== "pending"}
                    onClick={() => {
                      ws.sendApproval(a.id, decision);
                      dispatch({
                        type: "approval-decided",
                        sessionId: active.info.id,
                        id: a.id,
                        decision,
                      });
                    }}
                  >
                    {a.status === "resolving" && a.decision === decision ? "已发送…" : label}
                  </button>
                ))}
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
              <input
                type="checkbox"
                checked={planMode}
                onChange={(e) => setPlanMode(e.target.checked)}
              />
              计划模式
            </label>
            <span className="spacer" />
            {active?.isStreaming && pendingRequestId ? (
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
            {!ws.ready ? `正在连接 ${ws.conn.wsUrl} …` : `已就绪 · 权限：${PERMISSION_LABELS[permission]} · ${model}`}
          </div>
        </footer>
      </main>
    </div>
  );
}

// 侧栏条目：标题优先，其次首条用户消息摘要。
function SessionItem({
  session,
  active,
  onClick,
}: {
  session: SessionState;
  active: boolean;
  onClick: () => void;
}) {
  const firstUser = session.blocks.find((b) => b.kind === "user" && b.text.length > 0);
  const title =
    session.info.title ??
    (firstUser && firstUser.kind === "user" ? firstUser.text.slice(0, 18) : "新会话");
  return (
    <button className={`session-item${active ? " active" : ""}`} onClick={onClick}>
      <div className="title">{title}</div>
      <div className="meta">
        {session.info.model ?? ""}
        {session.isStreaming ? " · 生成中" : ""}
        {session.pendingApprovals.length > 0 ? " · 待批准" : ""}
      </div>
    </button>
  );
}

function newSessionId(): string {
  return newRequestId();
}
