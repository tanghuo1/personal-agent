// R12 通知中心：未读数、列表、已读/撤回与轮询刷新（从 App.tsx 拆出）。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  NOTIFICATIONS_POLL_MS,
  fetchNotifications,
  markAllNotificationsRead,
  markNotificationRead,
  withdrawQueuedMail,
  type NotificationItem,
} from "./ops";
import type { ConnectionInfo } from "./protocol";
import type { SessionState } from "./state";
import type { WsClient } from "./ws";
import { parkedIdFromNotification } from "./parkedList";

export function useNotificationCenter({
  conn,
  ready,
  notificationEventVersion,
  reloadSessions,
  sessionsRef,
  selectSession,
  openParkedList,
}: {
  conn: ConnectionInfo;
  ready: boolean;
  notificationEventVersion: number;
  reloadSessions: WsClient["reloadSessions"];
  sessionsRef: { current: SessionState[] };
  selectSession: (id: string) => void;
  /** C1/C2：通知「查看」打开运维抽屉的「待批准」列表，可带 parkedId 定位行。 */
  openParkedList?: (parkedId?: string) => void;
}) {
    /** R12 通知中心：铃铛未读数、列表与展开状态。 */
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  /** C2：系统通知点开后定位到的通知 id（通知中心高亮该条）。 */
  const [focusedNotificationId, setFocusedNotificationId] = useState<string | null>(
    null,
  );
  const notificationsSeqRef = useRef(0);

    const refreshNotifications = useCallback(async () => {
      if (!conn.configured) return;
      const seq = ++notificationsSeqRef.current;
      const result = await fetchNotifications(conn);
      if (seq !== notificationsSeqRef.current) return;
      if (result.data) {
        setNotifications(result.data.notifications);
        setUnreadCount(result.data.unreadCount);
      }
    }, [conn.configured, conn.wsUrl, conn.token]);

    // 连接就绪、收到会改变通知的 WS 事件（turn.end / schedule.fired）时刷新。
    useEffect(() => {
      if (!ready) return;
      void refreshNotifications();
    }, [ready, notificationEventVersion, refreshNotifications]);

    /** C2：点击系统通知跳转到通知中心里的这一条通知。 */
    const focusNotification = useCallback(
      (notificationId: string) => {
        const target = notificationId.trim();
        if (!target) return;
        setFocusedNotificationId(target);
        setNotificationsOpen(true);
        void refreshNotifications();
      },
      [refreshNotifications],
    );

    /** 点击通知：标已读，并跳转到对应会话。 */
    const openNotification = (item: NotificationItem) => {
      setNotificationsOpen(false);
      if (!item.read) {
        setNotifications((previous) =>
          previous.map((entry) => (entry.id === item.id ? { ...entry, read: true } : entry)),
        );
        setUnreadCount((count) => Math.max(0, count - 1));
        void markNotificationRead(conn, item.id).then((result) => {
          if (result.error) void refreshNotifications();
        });
      }
      if (item.source === "parked") {
        openParkedList?.(parkedIdFromNotification(item));
        return;
      }
      if (item.sessionId) {
        const target = item.sessionId;
        if (sessionsRef.current.some((session) => session.info.id === target)) {
          selectSession(target);
        } else {
          void reloadSessions(true).then(() => selectSession(target));
        }
      }
    };

    /** F12：通知上的「撤回」操作（延迟发信窗口内）。 */
    const withdrawNotification = (item: NotificationItem) => {
      const queueId = item.actionRef;
      if (!queueId) return;
      setNotifications((previous) =>
        previous.map((entry) =>
          entry.id === item.id ? { ...entry, actionLabel: "", actionRef: null } : entry,
        ),
      );
      void withdrawQueuedMail(conn, queueId).then(() => {
        void refreshNotifications();
      });
    };

    const markNotificationReadLocal = (item: NotificationItem) => {
      if (item.read) return;
      setNotifications((previous) =>
        previous.map((entry) => (entry.id === item.id ? { ...entry, read: true } : entry)),
      );
      setUnreadCount((count) => Math.max(0, count - 1));
      void markNotificationRead(conn, item.id).then((result) => {
        if (result.error) void refreshNotifications();
      });
    };

    /** C1：通知按钮按来源分派：parked 打开「待批准」列表，其余仍走撤回邮件。 */
    const handleNotificationAction = (item: NotificationItem) => {
      if (item.source === "parked") {
        markNotificationReadLocal(item);
        setNotificationsOpen(false);
        openParkedList?.(parkedIdFromNotification(item));
        return;
      }
      withdrawNotification(item);
    };

    /** 全部标为已读（乐观更新，失败时回滚并重新拉取）。 */
    const markAllRead = () => {
      const previous = notifications;
      const previousUnread = unreadCount;
      setNotifications((entries) => entries.map((entry) => ({ ...entry, read: true })));
      setUnreadCount(0);
      void markAllNotificationsRead(conn).then((result) => {
        if (result.error) {
          setNotifications(previous);
          setUnreadCount(previousUnread);
          void refreshNotifications();
        }
      });
    };

    // 每 30 秒低频刷新，兜底后台定时任务等无 WS 事件的场景。
    useEffect(() => {
      if (!ready) return;
      const timer = window.setInterval(() => {
        void refreshNotifications();
      }, NOTIFICATIONS_POLL_MS);
      return () => window.clearInterval(timer);
    }, [ready, refreshNotifications]);

  return {
    notifications,
    unreadCount,
    notificationsOpen,
    setNotificationsOpen,
    focusedNotificationId,
    focusNotification,
    refreshNotifications,
    openNotification,
    withdrawNotification,
    handleNotificationAction,
    markAllRead,
  };
}
