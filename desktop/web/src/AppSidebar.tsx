// 左侧会话侧栏（从 App.tsx 拆出）。

import type { Dispatch, SetStateAction } from "react";
import { isArchived, type SessionState } from "./state";
import { SessionItem } from "./AppSessionItem";

export function AppSidebar({
  newSession,
  search,
  setSearch,
  showArchived,
  toggleArchived,
  visibleSessions,
  sessions,
  activeId,
  selectSession,
  renameSession,
  archiveSession,
  deleteSession,
  undoSessionFiles,
  opError,
  sessionsError,
  setOpError,
}: {
  newSession: () => void;
  search: string;
  setSearch: Dispatch<SetStateAction<string>>;
  showArchived: boolean;
  toggleArchived: () => void;
  visibleSessions: SessionState[];
  sessions: SessionState[];
  activeId: string | null;
  selectSession: (id: string) => void;
  renameSession: (session: SessionState, raw: string) => Promise<boolean>;
  archiveSession: (session: SessionState, archived: boolean) => Promise<void>;
  deleteSession: (session: SessionState) => Promise<boolean>;
  undoSessionFiles: (sessionId: string) => void;
  opError: string | null;
  sessionsError?: string;
  setOpError: Dispatch<SetStateAction<string | null>>;
}) {
  return (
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
              {sessions.length === 0 ? "暂无会话，点击上方新建。" : "没有匹配的会话。"}
            </div>
          )}
          {visibleSessions.map((s) => (
            <SessionItem
              key={s.info.id}
              session={s}
              active={s.info.id === activeId}
              onClick={() => selectSession(s.info.id)}
              onRename={(title) => renameSession(s, title)}
              onArchive={() => void archiveSession(s, !isArchived(s))}
              onDelete={() => deleteSession(s)}
              onUndo={() => undoSessionFiles(s.info.id)}
            />
          ))}
        </div>
        {(opError || sessionsError) && (
          <div className="sidebar-error" role="alert" title={opError ?? sessionsError}>
            <span>{opError ?? sessionsError}</span>
            {opError && (
              <button type="button" className="dismiss" onClick={() => setOpError(null)} aria-label="关闭">
                ×
              </button>
            )}
          </div>
        )}
      </aside>
  );
}
