// 会话配置与会话管理操作（从 App.tsx 拆出）。

import { useEffect, type Dispatch, type SetStateAction } from "react";
import { clearCursor } from "./cursorStore";
import type { SessionConfigPatch } from "./protocol";
import type { Action, AppState, SessionState } from "./state";
import type { WsClient } from "./ws";

export function useSessionOps({
  ws,
  dispatch,
  active,
  state,
  showArchived,
  setShowArchived,
  setOpError,
  setConfigWarning,
}: {
  ws: WsClient;
  dispatch: Dispatch<Action>;
  active: SessionState | null;
  state: AppState;
  showArchived: boolean;
  setShowArchived: Dispatch<SetStateAction<boolean>>;
  setOpError: Dispatch<SetStateAction<string | null>>;
  setConfigWarning: Dispatch<SetStateAction<string | null>>;
}) {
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

  return { patchConfig, renameSession, archiveSession, deleteSession, toggleArchived };
}
