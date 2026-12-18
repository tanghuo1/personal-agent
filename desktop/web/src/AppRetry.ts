// 失败轮重试：副作用保护、未确认重试的确认/超时清理（从 App.tsx 拆出）。

import { useCallback, useEffect, useRef, type Dispatch, type SetStateAction } from "react";
import { newRequestId, type PermissionMode } from "./protocol";
import { hasLiveTurn, retrySideEffectRisk, type Action, type AppState, type SessionState } from "./state";
import type { WsClient } from "./ws";

export function useRetryFailedTurn({
  ws,
  active,
  planMode,
  permission,
  model,
  dispatch,
  state,
  setRetryNotice,
}: {
  ws: WsClient;
  active: SessionState | null;
  planMode: boolean;
  permission: PermissionMode;
  model: string;
  dispatch: Dispatch<Action>;
  state: AppState;
  setRetryNotice: Dispatch<SetStateAction<string | null>>;
}) {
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

  return { retryFailedTurn };
}
