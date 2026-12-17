// F1 系统通知设置：Electron preload 桥优先（主进程读写 <data_dir>/notification-prefs.json），
// 浏览器/测试环境回退 localStorage；默认开、免打扰 23:00–08:00。

export interface SystemNotificationPrefs {
  enabled: boolean;
  quietStart: string;
  quietEnd: string;
}

export interface NotificationJumpPayload {
  sessionId?: string | null;
  notificationId?: string | null;
}

export const DEFAULT_NOTIFICATION_PREFS: SystemNotificationPrefs = {
  enabled: true,
  quietStart: "23:00",
  quietEnd: "08:00",
};

const STORAGE_KEY = "pa_notification_prefs";
const TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/;

function normalizeTime(value: unknown, fallback: string): string {
  if (typeof value !== "string") return fallback;
  const trimmed = value.trim();
  return TIME_RE.test(trimmed) ? trimmed : fallback;
}

/** 归一化偏好：非法字段回退默认值。 */
export function normalizeNotificationPrefs(raw: unknown): SystemNotificationPrefs {
  const source =
    typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  return {
    enabled:
      typeof source.enabled === "boolean"
        ? source.enabled
        : DEFAULT_NOTIFICATION_PREFS.enabled,
    quietStart: normalizeTime(source.quietStart, DEFAULT_NOTIFICATION_PREFS.quietStart),
    quietEnd: normalizeTime(source.quietEnd, DEFAULT_NOTIFICATION_PREFS.quietEnd),
  };
}

/** 读取当前系统通知设置。 */
export function loadNotificationPrefs(): SystemNotificationPrefs {
  try {
    const bridge = window.personalAgent;
    if (typeof bridge?.getNotificationPrefs === "function") {
      return normalizeNotificationPrefs(bridge.getNotificationPrefs());
    }
  } catch {
    // preload 桥异常时回退到本地存储。
  }
  try {
    const storage = window.localStorage;
    if (storage) {
      const stored = storage.getItem(STORAGE_KEY);
      if (stored) return normalizeNotificationPrefs(JSON.parse(stored));
    }
  } catch {
    // localStorage 不可用或内容损坏时回退默认值。
  }
  return { ...DEFAULT_NOTIFICATION_PREFS };
}

/** 保存系统通知设置；返回归一化后的实际值。 */
export function saveNotificationPrefs(prefs: unknown): SystemNotificationPrefs {
  const normalized = normalizeNotificationPrefs(prefs);
  try {
    const bridge = window.personalAgent;
    if (typeof bridge?.setNotificationPrefs === "function") {
      return normalizeNotificationPrefs(bridge.setNotificationPrefs(normalized));
    }
  } catch {
    // preload 桥异常时回退到本地存储。
  }
  try {
    const storage = window.localStorage;
    if (storage) storage.setItem(STORAGE_KEY, JSON.stringify(normalized));
  } catch {
    // 存储不可用时仅在内存中生效。
  }
  return normalized;
}
