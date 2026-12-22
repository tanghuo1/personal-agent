// 顶部栏与通知中心面板（从 App.tsx 拆出）。

import type { Dispatch, SetStateAction } from "react";
import { sessionTitle, type AppState } from "./state";
import { redactSecrets } from "./markdown";
import type { ConnectionInfo } from "./protocol";
import type { NotificationItem } from "./ops";
import { CONN_LABELS, Spinner } from "./AppParts";

export function AppHeader({
  state,
  conn,
  opsOpen,
  onOpenOps,
  activeCount,
  unreadCount,
  notificationsOpen,
  setNotificationsOpen,
  focusedNotificationId,
  notifications,
  openNotification,
  handleNotificationAction,
  markAllRead,
}: {
  state: AppState;
  conn: ConnectionInfo;
  opsOpen: boolean;
  onOpenOps: () => void;
  activeCount: number;
  unreadCount: number;
  notificationsOpen: boolean;
  setNotificationsOpen: Dispatch<SetStateAction<boolean>>;
  focusedNotificationId?: string | null;
  notifications: NotificationItem[];
  openNotification: (item: NotificationItem) => void;
  handleNotificationAction: (item: NotificationItem) => void;
  markAllRead: () => void;
}) {
  return (
      <header className="topbar">
        <h1>个人助理</h1>
        <span className="runtime">{state.runtimeId ? `运行实例 ${state.runtimeId}` : conn.wsUrl}</span>
        <button
          type="button"
          className="ops-open"
          onClick={() => onOpenOps()}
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
                        className={`notif-item${item.read ? " read" : " unread"}${
                          item.id === focusedNotificationId ? " focused" : ""
                        }`}
                        data-read={item.read ? "true" : "false"}
                        data-notification-id={item.id}
                        data-focused={
                          item.id === focusedNotificationId ? "true" : undefined
                        }
                        ref={(node) => {
                          if (node && item.id === focusedNotificationId) {
                            if (typeof node.scrollIntoView === "function") {
                              node.scrollIntoView({ block: "nearest" });
                            }
                          }
                        }}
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
                          onClick={() => handleNotificationAction(item)}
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
  );
}
