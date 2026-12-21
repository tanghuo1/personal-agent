// 通知观察者（第二条 WS 客户端）
//
// 认证后订阅所有会话，监听：
//  - 通知中心新增（turn.end / schedule.fired 后拉取 /api/notifications，另有
//    8 秒轮询兜底跟进提醒、模型自愈等不产生 WS 事件的来源）；
//  - 新待确认项（approval.request 帧与 snapshot 的 pendingApprovals 去重）。
// 断线按 1s→2s→…→15s 退避重连；观察者失效不影响主窗口。
//
// 首连时 daemon 会先回 snapshot（含当前 lastSeq）再补历史事件：每个会话用
// snapshot 的 lastSeq 当基线丢弃历史事件；通知中心首次拉取只建立基线不弹，
// 避免每次启动把整段历史弹一遍。

import { connectWs } from "./ws-observer.mjs";
import {
  createSystemNotifier,
  notificationEventFromRow,
} from "./system-notifications.mjs";

const OBSERVER_CLIENT = "personal-agent-shell-observer";

export function createNotificationObserver({
  Notification,
  getMainWindow,
  getNotificationPrefs,
  focusWindow,
  getIcon,
  log,
  // 可选注入点（测试用），默认保持真实 WS 连接与全局 fetch。
  connectWsImpl = connectWs,
  fetchImpl = fetch,
}) {
  let observer = null;
  let observerTimer = null;
  let observerPollTimer = null;
  let observerDebounceTimer = null;
  let observerStopped = true;

  const systemNotifier = createSystemNotifier({
    NotificationCtor: Notification,
    isForeground: () => {
      const mainWindow = getMainWindow();
      return Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isFocused());
    },
    getPrefs: () => getNotificationPrefs(),
    now: () => new Date(),
    focusWindow,
    sendIpc: (channel, payload) => {
      const mainWindow = getMainWindow();
      if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed()) {
        mainWindow.webContents.send(channel, payload);
      }
    },
    getIcon: () => getIcon(),
    log,
  });

  function rememberBounded(set, value, limit = 500) {
    set.add(value);
    while (set.size > limit) {
      const first = set.values().next().value;
      if (first === undefined) break;
      set.delete(first);
    }
  }

  /**
   * 第二条 WS 客户端：认证后订阅所有会话，监听：
   *  - 通知中心新增（turn.end / schedule.fired 后拉取 /api/notifications，另有
   *    8 秒轮询兜底跟进提醒、模型自愈等不产生 WS 事件的来源）；
   *  - 新待确认项（approval.request 帧与 snapshot 的 pendingApprovals 去重）。
   * 断线按 1s→2s→…→15s 退避重连；观察者失效不影响主窗口。
   *
   * 首连时 daemon 会先回 snapshot（含当前 lastSeq）再补历史事件：每个会话用
   * snapshot 的 lastSeq 当基线丢弃历史事件；通知中心首次拉取只建立基线不弹，
   * 避免每次启动把整段历史弹一遍。
   */
  function startNotificationObserver(conn) {
    if (!conn) return;
    stopNotificationObserver();
    observerStopped = false;
    let backoff = 1000;
    const sessionBaselines = new Map();
    const seenNotifications = new Set();
    const seenApprovals = new Set();
    let notificationsBaselineReady = false;
    let pollInFlight = false;

    const requestJson = async (urlPath) => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 4000);
      try {
        const response = await fetchImpl(`http://127.0.0.1:${conn.port}${urlPath}`, {
          headers: { "X-PA-Token": conn.token },
          signal: controller.signal,
        });
        if (!response.ok) return null;
        return await response.json();
      } catch {
        return null;
      } finally {
        clearTimeout(timer);
      }
    };

    const pollNotifications = async () => {
      if (observerStopped || pollInFlight) return;
      pollInFlight = true;
      try {
        const data = await requestJson("/api/notifications?unread=1&limit=20");
        if (observerStopped || !data || !Array.isArray(data.notifications)) return;
        const rows = data.notifications;
        if (!notificationsBaselineReady) {
          notificationsBaselineReady = true;
          for (const row of rows) {
            if (typeof row?.id === "string" && row.id) rememberBounded(seenNotifications, row.id);
          }
          return;
        }
        // API 按时间倒序；按正序弹出，多条同时到达时顺序自然。
        for (const row of [...rows].reverse()) {
          const id = typeof row?.id === "string" ? row.id : "";
          if (!id || seenNotifications.has(id)) continue;
          rememberBounded(seenNotifications, id);
          systemNotifier.notify(notificationEventFromRow(row));
        }
      } finally {
        pollInFlight = false;
      }
    };

    const schedulePoll = (delayMs) => {
      if (observerStopped) return;
      clearTimeout(observerDebounceTimer);
      observerDebounceTimer = setTimeout(() => {
        observerDebounceTimer = null;
        void pollNotifications();
      }, delayMs);
    };

    const clearObserverTimers = () => {
      clearInterval(observerPollTimer);
      observerPollTimer = null;
      clearTimeout(observerDebounceTimer);
      observerDebounceTimer = null;
    };

    const schedule = (waitMs) => {
      if (observerStopped) return;
      clearObserverTimers();
      if (observer) {
        observer.close();
        observer = null;
      }
      backoff = Math.min(backoff * 2, 15000);
      clearTimeout(observerTimer);
      observerTimer = setTimeout(connectOnce, waitMs);
    };

    const connectOnce = () => {
      observerTimer = null;
      connectWsImpl("127.0.0.1", conn.port, "/ws")
        .then((ws) => {
          if (observerStopped) {
            ws.close();
            return;
          }
          observer = ws;
          backoff = 1000;
          const subscribed = new Set();

          const subscribeTo = (sessionId) => {
            if (!sessionId || subscribed.has(sessionId)) return;
            subscribed.add(sessionId);
            try {
              ws.send(
                JSON.stringify({
                  type: "subscribe",
                  sessionId,
                  lastSeq: Math.max(sessionBaselines.get(sessionId) ?? 0, 0),
                }),
              );
            } catch {
              // 连接已断开：onClose 会触发重连，重连后重新订阅。
            }
          };

          const loadSubscriptions = async () => {
            if (observerStopped || observer !== ws) return;
            const data = await requestJson("/api/sessions?includeArchived=0");
            if (observerStopped || observer !== ws) return;
            const sessions = Array.isArray(data?.sessions) ? data.sessions : [];
            subscribeTo("default");
            for (const session of sessions) {
              if (typeof session?.id !== "string" || !session.id) continue;
              if (session.archived) continue;
              subscribeTo(session.id);
            }
          };

          ws.onClose(() => schedule(backoff));
          ws.onMessage((text) => {
            let message;
            try {
              message = JSON.parse(text);
            } catch {
              return;
            }
            if (message.type === "error") {
              log(`通知观察者收到错误：${message.code} ${message.message}`);
              return;
            }
            if (message.type === "snapshot") {
              const sid =
                typeof message.sessionId === "string" && message.sessionId
                  ? message.sessionId
                  : "default";
              const lastSeq = Number(message.lastSeq);
              if (Number.isInteger(lastSeq)) {
                const previous = sessionBaselines.get(sid);
                if (previous === undefined || lastSeq > previous) {
                  sessionBaselines.set(sid, lastSeq);
                }
              }
              for (const pending of Array.isArray(message.pendingApprovals)
                ? message.pendingApprovals
                : []) {
                if (typeof pending?.id === "string" && pending.id) {
                  rememberBounded(seenApprovals, pending.id);
                }
              }
              return;
            }
            if (message.type === "approval.request") {
              const id = typeof message.id === "string" ? message.id : "";
              if (!id || seenApprovals.has(id)) return;
              rememberBounded(seenApprovals, id);
              systemNotifier.notify({
                id,
                kind: "approval",
                tool: message.tool,
                sessionId: message.sessionId ?? null,
              });
              return;
            }
            if (message.type !== "event") return;
            const sid =
              typeof message.sessionId === "string" && message.sessionId
                ? message.sessionId
                : "default";
            const seq = Number(message.seq);
            if (Number.isInteger(seq)) {
              const baseline = sessionBaselines.get(sid);
              if (baseline !== undefined && seq <= baseline) return; // 历史回放：不弹。
              sessionBaselines.set(sid, seq);
            }
            if (message.name === "turn.end") {
              systemNotifier.notify({
                kind: "turn_end",
                title: "Personal Agent",
                sessionId: message.sessionId ?? null,
              });
              // 定时任务完成通知在线程里异步落库，稍后拉一次通知中心。
              schedulePoll(1000);
            } else if (message.name === "schedule.fired") {
              schedulePoll(600);
            } else if (message.name === "session.updated") {
              void loadSubscriptions();
            }
          });
          ws.send(
            JSON.stringify({
              type: "hello",
              protocol: 1,
              token: conn.token,
              client: OBSERVER_CLIENT,
            }),
          );
          subscribeTo("default");
          void pollNotifications();
          void loadSubscriptions();
          clearObserverTimers();
          observerPollTimer = setInterval(() => {
            void pollNotifications();
            void loadSubscriptions();
          }, 8000);
        })
        .catch(() => schedule(backoff));
    };

    connectOnce();
  }

  function stopNotificationObserver() {
    observerStopped = true;
    clearTimeout(observerTimer);
    observerTimer = null;
    clearInterval(observerPollTimer);
    observerPollTimer = null;
    clearTimeout(observerDebounceTimer);
    observerDebounceTimer = null;
    if (observer) {
      const current = observer;
      observer = null;
      current.close();
    }
  }

  return { startNotificationObserver, stopNotificationObserver };
}
