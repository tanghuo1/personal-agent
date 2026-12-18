// WS 客户端：hello 握手、会话订阅、指数退避重连、重连续传与 (sessionId, seq) 去重。
//
// 契约（daemon/protocol.py + daemon/server.py）：
// - 首帧 hello；服务端回 welcome，随后自动订阅 hello.sessionId（默认 "default"）。
// - subscribe {sessionId, lastSeq} → 先回该会话快照，再补发 seq > lastSeq 的事件。
// - GET /api/sessions + X-PA-Token → {sessions:[…]}。
// - GET /api/models + X-PA-Token → {models:[…], source}（失败时前端回退静态列表）。
// - PATCH /api/sessions/{id} + X-PA-Token → {session: summary}（模型/权限/模式/标题/归档）。
// - DELETE /api/sessions/{id} + X-PA-Token → {deleted: id}；409 = 回合进行中。
// - GET /api/sessions?includeArchived=1 才会返回归档会话。
//
// 只有在主动请求过（hello.sessionId 或 subscribe）的会话才会被接纳：
// 服务端在没带 sessionId 时总会订阅 "default"，那个快照不能变成活动会话。

import { useCallback, useEffect, useRef, useState } from "react";
import type { Action } from "./state";
import { loadCursor, saveCursor } from "./cursorStore";
import {
  httpOrigin,
  isServerMessage,
  makeAbort,
  makeApprovalRespond,
  makeHello,
  makePrompt,
  makeSubscribe,
  resolveConnection,
  type ApprovalRespondMessage,
  type ConnectionInfo,
  type EventMessage,
  type ModelInfo,
  type ServerMessage,
  type SessionConfigPatch,
  type SessionSummary,
} from "./protocol";

const BASE_BACKOFF_MS = 800;
const MAX_BACKOFF_MS = 15_000;
/** turn.end / session.updated 之后合并刷新会话列表的防抖窗口。 */
const SESSION_REFRESH_MS = 400;
/** daemon 鉴权失败时的关闭码（server.py: close(code=1008)）；重连也不会成功。 */
const POLICY_VIOLATION = 1008;

export interface SessionListResult {
  sessions: SessionSummary[];
  /** 拉取失败时的简短中文说明；成功为 undefined。 */
  error?: string;
}

export interface ModelsResult {
  models: ModelInfo[];
  /** 网关来源（"magpie"）。 */
  source?: string;
  /** 拉取失败时的简短说明；成功为 undefined。 */
  error?: string;
  /** 被更新的请求取代而中止（调用方应忽略结果）。 */
  aborted?: boolean;
}

export interface SessionUpdateResult {
  session?: SessionSummary;
  error?: string;
}

export interface SessionDeleteResult {
  deleted?: string;
  error?: string;
}

/** GET /api/sessions/{id}?before_seq=&limit= 的懒加载结果。 */
export interface SessionEventsPage {
  events: EventMessage[];
  /** 本页最早事件的 seq；后续 before_seq 从它继续向前翻。 */
  oldestSeq?: number;
  hasMore: boolean;
  error?: string;
}

/**
 * F8：分页读取更早的历史事件（滚动到顶时的懒加载）。
 * ``before_seq`` 传当前已加载窗口的起始 seq；limit 按「回合」计数。
 */
export async function fetchSessionEvents(
  conn: ConnectionInfo,
  sessionId: string,
  options: { beforeSeq?: number; limit?: number } = { limit: 50 },
  signal?: AbortSignal,
): Promise<SessionEventsPage> {
  if (!conn.configured) return { events: [], hasMore: false, error: "未配置连接" };
  const params = new URLSearchParams();
  if (options.beforeSeq !== undefined) params.set("before_seq", String(options.beforeSeq));
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  const suffix = params.toString() ? `?${params.toString()}` : "";
  try {
    const response = await fetch(
      `${httpOrigin(conn.wsUrl)}/api/sessions/${encodeURIComponent(sessionId)}${suffix}`,
      {
        headers: { "X-PA-Token": conn.token },
        signal,
      },
    );
    if (!response.ok) {
      const hint =
        response.status === 401
          ? "令牌无效"
          : response.status === 404
            ? "会话不存在"
            : `HTTP ${response.status}`;
      return { events: [], hasMore: false, error: `加载更早消息失败（${hint}）` };
    }
    const body = (await response.json()) as {
      events?: unknown;
      oldestSeq?: unknown;
      hasMore?: unknown;
    };
    const events: EventMessage[] = [];
    if (Array.isArray(body.events)) {
      for (const raw of body.events) {
        if (!raw || typeof raw !== "object") continue;
        const item = raw as Partial<EventMessage>;
        if (
          typeof item.seq !== "number" ||
          typeof item.name !== "string" ||
          !item.data ||
          typeof item.data !== "object"
        ) {
          continue;
        }
        events.push({
          type: "event",
          seq: item.seq,
          turnId: typeof item.turnId === "string" ? item.turnId : "",
          sessionId: typeof item.sessionId === "string" ? item.sessionId : sessionId,
          name: item.name,
          ts: typeof item.ts === "number" ? item.ts : 0,
          data: item.data as Record<string, unknown>,
        });
      }
    }
    events.sort((a, b) => a.seq - b.seq);
    return {
      events,
      oldestSeq:
        typeof body.oldestSeq === "number"
          ? body.oldestSeq
          : events[0]?.seq,
      hasMore: body.hasMore === true,
    };
  } catch (err) {
    if (signal?.aborted) return { events: [], hasMore: false };
    const detail = err instanceof Error ? err.message : String(err);
    return { events: [], hasMore: false, error: `加载更早消息失败（${detail}）` };
  }
}

export interface WsClient {
  conn: ConnectionInfo;
  ready: boolean;
  /** 每收到一次可能改变通知的 WS 事件（turn.end / schedule.fired）自增。 */
  notificationEventVersion: number;
  sendPrompt: (
    requestId: string,
    sessionId: string,
    text: string,
    mode: "normal" | "plan",
    permission: "readonly" | "ask" | "auto" | null,
    model?: string,
  ) => boolean;
  sendAbort: (requestId: string, sessionId: string) => boolean;
  sendApproval: (id: string, decision: ApprovalRespondMessage["decision"]) => boolean;
  /** 拉取会话列表；includeArchived 省略时沿用上一次的选择。 */
  reloadSessions: (includeArchived?: boolean) => Promise<SessionListResult>;
  /** 拉取模型目录（welcome 后与手动刷新时调用；API 失败时返回 error 而不抛）。 */
  fetchModels: () => Promise<ModelsResult>;
  /** PATCH 会话设置/标题/归档；失败返回 error 而不抛。 */
  updateSessionConfig: (sessionId: string, patch: SessionConfigPatch) => Promise<SessionUpdateResult>;
  /** DELETE 会话；409 表示有回合在跑。 */
  deleteSession: (sessionId: string) => Promise<SessionDeleteResult>;
  /** 订阅会话（daemon 回快照 + 补发缺失事件）。已订阅则直接返回；未连接时静默失败。 */
  subscribe: (sessionId: string) => void;
}

/**
 * @param activeId 当前活动会话 id（可能是尚未落到 daemon 的本地新会话）。
 * @param findSession 客户端已知的会话行；`local` 表示 daemon 尚未落库。
 * 每个会话的已应用 seq 在客户端镜像里维护，用作 hello/subscribe 的游标。
 */
export function useWsClient(
  dispatch: (a: Action) => void,
  activeId: () => string | null,
  findSession: (sessionId: string) => { local?: boolean } | undefined,
): WsClient {
  const connRef = useRef<ConnectionInfo>(resolveConnection());
  const [ready, setReady] = useState(false);
  const [notificationEventVersion, setNotificationEventVersion] = useState(0);
  const wsRef = useRef<WebSocket | null>(null);
  const dispatchRef = useRef(dispatch);
  dispatchRef.current = dispatch;
  const activeRef = useRef(activeId);
  activeRef.current = activeId;
  const rowRef = useRef(findSession);
  rowRef.current = findSession;

  /** 本连接已订阅的会话 id（发 subscribe 时即登记，防重复帧）。 */
  const subscribedRef = useRef<Set<string>>(new Set());
  /** 每个会话已应用的最大 seq（客户端镜像，供续传与重置检测）。 */
  const seqRef = useRef<Map<string, number>>(new Map());

  /**
   * 会话游标：内存优先，其次 localStorage（同一 daemon 的 ws 地址 + 会话 id）。
   * 页面刷新后首次订阅/续传使用持久化值，避免每次从 0 重放。
   */
  const cursorFor = useCallback((sessionId: string): number => {
    const known = seqRef.current.get(sessionId);
    if (known !== undefined) return known;
    const stored = loadCursor(connRef.current.wsUrl, sessionId);
    if (stored !== undefined) {
      seqRef.current.set(sessionId, stored);
      return stored;
    }
    return 0;
  }, []);

  const rememberCursor = useCallback((sessionId: string, seq: number): void => {
    seqRef.current.set(sessionId, seq);
    saveCursor(connRef.current.wsUrl, sessionId, seq);
  }, []);
  const attemptRef = useRef(0);
  const closedRef = useRef(false);
  const fatalRef = useRef<string | null>(null);
  const sessionsReqRef = useRef<AbortController | null>(null);
  const modelsReqRef = useRef<AbortController | null>(null);
  /** 侧栏是否显示归档会话；自动刷新沿用用户最后一次选择。 */
  const includeArchivedRef = useRef(false);
  const refreshTimerRef = useRef<number | undefined>(undefined);
  /** StrictMode 会挂载两次；旧 effect 的 socket 事件必须被忽略。 */
  const genRef = useRef(0);

  const fetchSessions = useCallback(async (includeArchived: boolean): Promise<SessionListResult> => {
    if (!connRef.current.configured) return { sessions: [], error: "未配置连接" };
    sessionsReqRef.current?.abort();
    const controller = new AbortController();
    sessionsReqRef.current = controller;
    try {
      const query = includeArchived ? "?includeArchived=1" : "";
      const response = await fetch(
        `${httpOrigin(connRef.current.wsUrl)}/api/sessions${query}`,
        {
          headers: { "X-PA-Token": connRef.current.token },
          signal: controller.signal,
        },
      );
      if (!response.ok) {
        const hint = response.status === 401 ? "令牌无效" : `HTTP ${response.status}`;
        return { sessions: [], error: `会话列表获取失败（${hint}）` };
      }
      const body = (await response.json()) as { sessions?: SessionSummary[] };
      return { sessions: Array.isArray(body.sessions) ? body.sessions : [] };
    } catch (err) {
      if (controller.signal.aborted) return { sessions: [] };
      const detail = err instanceof Error ? err.message : String(err);
      return { sessions: [], error: `会话列表获取失败（${detail}）` };
    }
  }, []);

  const fetchModels = useCallback(async (): Promise<ModelsResult> => {
    if (!connRef.current.configured) return { models: [], error: "未配置连接" };
    // 新请求取代旧请求：旧请求的 aborted 结果由调用方忽略。
    modelsReqRef.current?.abort();
    const controller = new AbortController();
    modelsReqRef.current = controller;
    try {
      const response = await fetch(`${httpOrigin(connRef.current.wsUrl)}/api/models`, {
        headers: { "X-PA-Token": connRef.current.token },
        signal: controller.signal,
      });
      if (!response.ok) {
        const hint = response.status === 401 ? "令牌无效" : `HTTP ${response.status}`;
        return { models: [], error: hint };
      }
      const body = (await response.json()) as { models?: unknown; source?: unknown };
      if (!Array.isArray(body.models)) return { models: [], error: "响应缺少 models 数组" };
      return {
        models: body.models as ModelInfo[],
        source: typeof body.source === "string" ? body.source : undefined,
      };
    } catch (err) {
      if (controller.signal.aborted) return { models: [], aborted: true };
      const detail = err instanceof Error ? err.message : String(err);
      return { models: [], error: detail };
    }
  }, []);

  const updateSessionConfig = useCallback(
    async (sessionId: string, patch: SessionConfigPatch): Promise<SessionUpdateResult> => {
      if (!connRef.current.configured) return { error: "未配置连接" };
      try {
        const response = await fetch(
          `${httpOrigin(connRef.current.wsUrl)}/api/sessions/${encodeURIComponent(sessionId)}`,
          {
            method: "PATCH",
            headers: {
              "X-PA-Token": connRef.current.token,
              "Content-Type": "application/json",
            },
            body: JSON.stringify(patch),
          },
        );
        if (!response.ok) {
          let detail = `HTTP ${response.status}`;
          try {
            const body = (await response.json()) as { error?: unknown };
            if (typeof body.error === "string" && body.error) detail = body.error;
          } catch {
            // 非 JSON 错误体，保留状态码。
          }
          if (response.status === 404) detail = "会话不存在";
          return { error: `会话设置保存失败（${detail}）` };
        }
        const body = (await response.json()) as { session?: unknown };
        const session = body.session as SessionSummary | undefined;
        if (!session || typeof session.id !== "string") return { error: "会话设置响应无效" };
        return { session };
      } catch (err) {
        const detail = err instanceof Error ? err.message : String(err);
        return { error: `会话设置保存失败（${detail}）` };
      }
    },
    [],
  );

  /** DELETE /api/sessions/{id}：404 未知，409 有活跃回合。 */
  const deleteSession = useCallback(async (sessionId: string): Promise<SessionDeleteResult> => {
    if (!connRef.current.configured) return { error: "未配置连接" };
    try {
      const response = await fetch(
        `${httpOrigin(connRef.current.wsUrl)}/api/sessions/${encodeURIComponent(sessionId)}`,
        {
          method: "DELETE",
          headers: { "X-PA-Token": connRef.current.token },
        },
      );
      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const body = (await response.json()) as { error?: unknown };
          if (typeof body.error === "string" && body.error) detail = body.error;
        } catch {
          // 非 JSON 错误体，保留状态码。
        }
        if (response.status === 404) detail = "会话不存在";
        if (response.status === 409) detail = "回合进行中，无法删除";
        return { error: `删除会话失败（${detail}）` };
      }
      const body = (await response.json().catch(() => ({}))) as { deleted?: unknown };
      return { deleted: typeof body.deleted === "string" ? body.deleted : sessionId };
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      return { error: `删除会话失败（${detail}）` };
    }
  }, []);

  /** 直接发送订阅帧并登记；seq 由调用方决定（重置重建时用服务端游标）。 */
  const sendSubscribe = useCallback((sessionId: string, seq: number): boolean => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    subscribedRef.current.add(sessionId);
    ws.send(JSON.stringify(makeSubscribe(sessionId, seq)));
    return true;
  }, []);

  const subscribeNow = useCallback(
    (sessionId: string) => {
      if (subscribedRef.current.has(sessionId)) return;
      sendSubscribe(sessionId, cursorFor(sessionId));
    },
    [cursorFor, sendSubscribe],
  );

  const reloadSessions = useCallback(
    async (includeArchived?: boolean): Promise<SessionListResult> => {
      if (includeArchived !== undefined) includeArchivedRef.current = includeArchived;
      const result = await fetchSessions(includeArchivedRef.current);
      dispatchRef.current({ type: "sessions", sessions: result.sessions, error: result.error });
      if (result.sessions.length > 0) {
        const ids = new Set(result.sessions.map((s) => s.id));
        const current = activeRef.current();
        if (!current || (!ids.has(current) && !rowRef.current(current)?.local)) {
          // 活动会话不在 daemon（未带 sessionId 时回落的 "default"，或已被删除/归档隐藏）：
          // 改选列表第一条。本地新建但尚未发过消息的会话不受影响。
          const first = result.sessions[0].id;
          dispatchRef.current({ type: "switch", sessionId: first });
          subscribeNow(first);
        } else if (current) {
          subscribeNow(current);
        }
      }
      return result;
    },
    [fetchSessions, subscribeNow],
  );

  const reloadRef = useRef(reloadSessions);
  reloadRef.current = reloadSessions;

  /** turn.end / session.updated 触发的 400ms 防抖刷新（侧栏 updatedAt/排序）。 */
  const scheduleRefresh = useCallback(() => {
    if (refreshTimerRef.current !== undefined) window.clearTimeout(refreshTimerRef.current);
    refreshTimerRef.current = window.setTimeout(() => {
      refreshTimerRef.current = undefined;
      void reloadRef.current();
    }, SESSION_REFRESH_MS);
  }, []);

  useEffect(() => {
    closedRef.current = false;
    const gen = ++genRef.current;
    if (!connRef.current.configured) {
      // 没有任何注入（生产构建不读 localStorage）：不建连、不重连，UI 显示未配置面板。
      dispatchRef.current({ type: "conn", state: "unconfigured", detail: "未配置连接" });
      return () => {
        closedRef.current = true;
        genRef.current += 1;
      };
    }
    /** 旧 effect 的 socket 事件一律忽略（StrictMode 双挂载）。 */
    const live = () => gen === genRef.current && !closedRef.current;
    let timer: number | undefined;

    const handle = (msg: ServerMessage) => {
      switch (msg.type) {
        case "welcome":
          attemptRef.current = 0;
          setReady(true);
          dispatchRef.current({ type: "conn", state: "open" });
          dispatchRef.current({ type: "welcome", msg });
          void reloadRef.current();
          return;
        case "snapshot": {
          // 只接纳主动请求过的会话；hello 未带 sessionId 时服务端会多送 "default"。
          if (!subscribedRef.current.has(msg.sessionId)) return;
          const applied = cursorFor(msg.sessionId);
          // 服务端水位倒退说明事件被重置（例如恢复检查点/数据回滚）：本地
          // 持久化游标可能比服务端还高。重置到 0 并重新订阅，让 backlog 重建，
          // 否则会清空转录却只请求旧游标之后的事件，历史永远缺失。
          if (msg.lastSeq < applied) {
            rememberCursor(msg.sessionId, 0);
            dispatchRef.current({ type: "reset-cursor", sessionId: msg.sessionId });
            dispatchRef.current({ type: "snapshot", msg });
            sendSubscribe(msg.sessionId, 0);
            return;
          }
          const truncated = msg.truncatedBeforeSeq;
          if (
            typeof truncated === "number" &&
            Number.isInteger(truncated) &&
            truncated > applied + 1
          ) {
            // 补发窗口从 truncated 开始：把游标停在窗口前一条，后续 event
            // 才能逐条应用；缺口本身（<= truncated-1）以后也不再请求。
            rememberCursor(msg.sessionId, truncated - 1);
          }
          dispatchRef.current({ type: "snapshot", msg });
          return;
        }
        case "receipt":
          dispatchRef.current({ type: "receipt", msg });
          return;
        case "event": {
          if (!subscribedRef.current.has(msg.sessionId)) return;
          const applied = cursorFor(msg.sessionId);
          if (msg.seq > applied) rememberCursor(msg.sessionId, msg.seq);
          dispatchRef.current({ type: "event", sessionId: msg.sessionId, msg });
          if (msg.name === "turn.end" || msg.name === "session.updated") scheduleRefresh();
          if (msg.name === "turn.end" || msg.name === "schedule.fired") {
            setNotificationEventVersion((version) => version + 1);
          }
          return;
        }
        case "approval.request": {
          const sid = msg.sessionId ?? activeRef.current();
          if (!sid || !subscribedRef.current.has(sid)) return;
          dispatchRef.current({ type: "approval", sessionId: sid, payload: msg });
          return;
        }
        case "error":
          if (msg.code === "bad_token" || msg.code === "unsupported_protocol") {
            fatalRef.current = msg.message;
          }
          dispatchRef.current({ type: "error", code: msg.code, message: msg.message });
          return;
      }
    };

    const connect = () => {
      const conn = connRef.current;
      dispatchRef.current({
        type: "conn",
        state: attemptRef.current > 0 ? "reconnecting" : "connecting",
        detail: conn.wsUrl,
      });
      let ws: WebSocket;
      try {
        ws = new WebSocket(conn.wsUrl);
      } catch (err) {
        schedule(err instanceof Error ? err.message : String(err));
        return;
      }
      if (!live()) {
        ws.close();
        return;
      }
      wsRef.current = ws;

      ws.onopen = () => {
        if (!live()) return;
        // 第一帧必须是 hello。只在会话已落到 daemon 时带 sessionId + lastSeq（续传）；
        // 本地草稿不带 cursor，由发送时的 subscribe 建立订阅。
        const active = activeRef.current();
        const resumable = active != null && !rowRef.current(active)?.local;
        subscribedRef.current = new Set();
        const hello = resumable
          ? makeHello(conn.token, { sessionId: active, lastSeq: cursorFor(active) })
          : makeHello(conn.token);
        if (resumable) subscribedRef.current.add(active);
        ws.send(JSON.stringify(hello));
      };

      ws.onmessage = (ev) => {
        if (!live()) return;
        let msg: unknown;
        try {
          msg = JSON.parse(String(ev.data));
        } catch {
          return; // 非法帧丢弃。
        }
        if (isServerMessage(msg)) handle(msg);
      };

      ws.onclose = (ev) => {
        if (!live()) return;
        if (wsRef.current === ws) wsRef.current = null;
        setReady(false);
        subscribedRef.current = new Set();
        if (ev.code === POLICY_VIOLATION) fatalRef.current = "连接被服务端拒绝（令牌无效或协议不匹配）";
        schedule("连接断开");
      };

      ws.onerror = () => {
        // onclose 紧随其后，统一在 onclose 里重连。
      };
    };

    const schedule = (detail: string) => {
      if (closedRef.current) return;
      if (fatalRef.current) {
        dispatchRef.current({ type: "conn", state: "error", detail: fatalRef.current });
        return;
      }
      const backoff = Math.min(BASE_BACKOFF_MS * 2 ** attemptRef.current, MAX_BACKOFF_MS);
      attemptRef.current += 1;
      dispatchRef.current({ type: "conn", state: "reconnecting", detail });
      timer = window.setTimeout(connect, backoff);
    };

    connect();
    return () => {
      closedRef.current = true;
      genRef.current += 1;
      if (timer !== undefined) window.clearTimeout(timer);
      if (refreshTimerRef.current !== undefined) {
        window.clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = undefined;
      }
      sessionsReqRef.current?.abort();
      modelsReqRef.current?.abort();
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, [cursorFor, rememberCursor, scheduleRefresh, sendSubscribe]);

  const send = useCallback((obj: unknown): boolean => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }, []);

  const sendPrompt = useCallback(
    (
      requestId: string,
      sessionId: string,
      text: string,
      mode: "normal" | "plan",
      permission: "readonly" | "ask" | "auto" | null,
      model?: string,
    ) => {
      // daemon 在 prompt 路径自动订阅（ensure_subscription），所以这里只登记本地
      // 订阅表而不多发一帧：新会话 id 此刻尚未在 daemon 落库。
      const sent = send(makePrompt(requestId, sessionId, text, mode, permission, model));
      if (sent) subscribedRef.current.add(sessionId);
      return sent;
    },
    [send],
  );

  const sendAbort = useCallback(
    (requestId: string, sessionId: string) => send(makeAbort(requestId, sessionId)),
    [send],
  );

  const sendApproval = useCallback(
    (id: string, decision: ApprovalRespondMessage["decision"]) =>
      send(makeApprovalRespond(id, decision)),
    [send],
  );

  const subscribe = useCallback((sessionId: string) => subscribeNow(sessionId), [subscribeNow]);

  return {
    conn: connRef.current,
    ready,
    notificationEventVersion,
    sendPrompt,
    sendAbort,
    sendApproval,
    reloadSessions,
    fetchModels,
    updateSessionConfig,
    deleteSession,
    subscribe,
  };
}