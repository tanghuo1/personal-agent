// WS 客户端：hello 握手、指数退避重连、重连续传（lastSeq）、
// (sessionId, seq) 去重（去重兜底在 state reducer 里按 seq 做）。

import { useCallback, useEffect, useRef, useState } from "react";
import type { Action } from "./state";
import {
  isServerMessage,
  makeAbort,
  makeApprovalRespond,
  makeHello,
  makePrompt,
  resolveConnection,
  type ApprovalRespondMessage,
  type ConnectionInfo,
  type ServerMessage,
} from "./protocol";

const BASE_BACKOFF_MS = 800;
const MAX_BACKOFF_MS = 15_000;
/** daemon 鉴权失败时的关闭码（server.py: `close(code=1008)`）；重连也不会成功。 */
const POLICY_VIOLATION = 1008;

export interface WsClient {
  conn: ConnectionInfo;
  ready: boolean;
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
  /** App 切换会话时调用：事件帧不带 sessionId，用它做路由兜底。 */
  setActiveSession: (id: string) => void;
}

export function useWsClient(dispatch: (a: Action) => void): WsClient {
  const connRef = useRef<ConnectionInfo>(resolveConnection());
  const [ready, setReady] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);
  const dispatchRef = useRef(dispatch);
  dispatchRef.current = dispatch;

  // 每会话已见最大 seq：重连时随 hello 附带（协议文档：重连带 lastSeq）。
  const lastSeqRef = useRef<Map<string, number>>(new Map());
  const activeRef = useRef<string>("");
  const attemptRef = useRef(0);
  const closedRef = useRef(false);
  /** 鉴权被拒后停止重连（令牌错了，再试也一样）。 */
  const fatalRef = useRef<string | null>(null);

  useEffect(() => {
    closedRef.current = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const handle = (msg: ServerMessage) => {
      attemptRef.current = 0;
      switch (msg.type) {
        case "welcome":
          setReady(true);
          dispatchRef.current({ type: "conn", state: "open" });
          dispatchRef.current({ type: "welcome", msg });
          return;
        case "snapshot":
          // 游标只由已应用事件推进；快照的 lastSeq 是最新 seq，提前写入会吞掉 backlog。
          dispatchRef.current({ type: "snapshot", msg });
          return;
        case "receipt":
          dispatchRef.current({ type: "receipt", msg });
          return;
        case "event": {
          const id = msg.sessionId;
          const prev = lastSeqRef.current.get(id) ?? 0;
          if (msg.seq > prev) lastSeqRef.current.set(id, msg.seq);
          dispatchRef.current({ type: "event", sessionId: id, msg });
          return;
        }
        case "approval.request":
          dispatchRef.current({
            type: "approval",
            sessionId: msg.sessionId ?? activeRef.current,
            payload: msg,
          });
          return;
        case "error":
          if (msg.code === "bad_token" || msg.code === "unsupported_protocol") {
            // 与 daemon 一致：这两类错误后服务端会关闭连接，不再重试。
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
      wsRef.current = ws;

      ws.onopen = () => {
        // 第一帧必须是 hello。续传游标只认当前活动会话：daemon 的 hello 只接受
        // 单个 (sessionId, lastSeq)，其余会话在切换时重新订阅（见 subscribe）。
        const active = activeRef.current;
        const seq = active ? lastSeqRef.current.get(active) ?? 0 : 0;
        const hello =
          active && seq > 0 ? makeHello(conn.token, { sessionId: active, lastSeq: seq }) : makeHello(conn.token);
        ws.send(JSON.stringify(hello));
      };

      ws.onmessage = (ev) => {
        let msg: unknown;
        try {
          msg = JSON.parse(String(ev.data));
        } catch {
          return; // 非法帧丢弃。
        }
        if (isServerMessage(msg)) handle(msg);
      };

      ws.onclose = (ev) => {
        wsRef.current = null;
        setReady(false);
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
      timer = setTimeout(connect, backoff);
    };

    connect();
    return () => {
      closedRef.current = true;
      clearTimeout(timer);
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, []);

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
    ) => send(makePrompt(requestId, sessionId, text, mode, permission, model)),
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

  const setActiveSession = useCallback((id: string) => {
    activeRef.current = id;
  }, []);

  return { conn: connRef.current, ready, sendPrompt, sendAbort, sendApproval, setActiveSession };
}
