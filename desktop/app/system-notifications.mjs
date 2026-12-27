// F1 Windows 原生通知：系统通知策略与 Electron Notification 封装。
//
// 纯逻辑（偏好归一化、免打扰时段、正文截断与摘要）与 Electron 依赖分离，
// 便于 desktop/app/test 用假 Notification 离线断言；main.mjs 负责把真实的
// Notification / 前台焦点 / 窗口跳转 IPC 接进来。
//
// 安全约束：通知正文绝不透传事件里的 untrusted 原文（邮件正文、工具参数等），
// 只按来源拼结构化摘要（如「来自邮件：<发件人>」「来自工具：<工具名>」），
// 并统一截断到 120 字以内。

export const BODY_MAX_CHARS = 120;
export const TITLE_MAX_CHARS = 80;
export const NOTIFICATION_JUMP_CHANNEL = "pa:notification-jump";

export const DEFAULT_NOTIFICATION_PREFS = Object.freeze({
  enabled: true,
  quietStart: "23:00",
  quietEnd: "08:00",
});

const TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/;

function normalizeTime(value, fallback) {
  if (typeof value !== "string") return fallback;
  const trimmed = value.trim();
  if (!TIME_RE.test(trimmed)) return fallback;
  return trimmed;
}

/** 归一化设置：开关默认开，免打扰默认 23:00–08:00；非法字段回退默认值。 */
export function normalizeNotificationPrefs(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    enabled:
      typeof source.enabled === "boolean"
        ? source.enabled
        : DEFAULT_NOTIFICATION_PREFS.enabled,
    quietStart: normalizeTime(source.quietStart, DEFAULT_NOTIFICATION_PREFS.quietStart),
    quietEnd: normalizeTime(source.quietEnd, DEFAULT_NOTIFICATION_PREFS.quietEnd),
  };
}

/** 把 "HH:MM" 解析为当天分钟数；非法返回 null。 */
export function parseMinutes(value) {
  if (typeof value !== "string") return null;
  const match = TIME_RE.exec(value.trim());
  if (!match) return null;
  return Number(match[1]) * 60 + Number(match[2]);
}

/** 当前时刻（本地时间）是否落在免打扰时段内；支持跨午夜（如 23:00–08:00）。 */
export function isQuietHours(date, prefs) {
  const normalized = normalizeNotificationPrefs(prefs);
  const start = parseMinutes(normalized.quietStart);
  const end = parseMinutes(normalized.quietEnd);
  if (start === null || end === null || start === end) return false;
  const current = date.getHours() * 60 + date.getMinutes();
  if (start < end) return current >= start && current < end;
  return current >= start || current < end;
}

/** 截断正文到 max 字符（含结尾省略号），不超过上限。 */
export function truncateBody(text, max = BODY_MAX_CHARS) {
  const value = String(text ?? "");
  const limit = Number.isInteger(max) && max > 0 ? max : BODY_MAX_CHARS;
  if (value.length <= limit) return value;
  if (limit === 1) return "…";
  return `${value.slice(0, limit - 1)}…`;
}

function sanitizeText(value) {
  return String(value ?? "")
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

const SOURCE_LABELS = {
  mail: "邮件",
  schedule: "定时任务",
  followup: "跟进提醒",
  gateway_fallback: "模型自愈",
  usage_limit: "用量提醒",
};

// C2：延迟发信通知（daemon 生成）的固定格式：
// 「<N> 秒后发出给 <收件人>，可撤回」。只有严格匹配该格式才转成桌面系统
// 通知文案「将在 N 秒后发送给 x」，其余邮件通知仍只用结构化摘要。
const DELAYED_MAIL_BODY_RE = /^(\d+(?:\.\d+)?)\s*秒后发出给\s*(.+?)，可撤回$/;

function delayedMailNotice(source) {
  if (String(source.source ?? "").trim() !== "mail") return null;
  if (
    typeof source.delaySeconds === "number" &&
    Number.isFinite(source.delaySeconds) &&
    typeof source.recipients === "string" &&
    source.recipients.trim()
  ) {
    return {
      delay: String(source.delaySeconds),
      recipients: sanitizeText(source.recipients),
    };
  }
  const body = typeof source.body === "string" ? source.body.trim() : "";
  const match = DELAYED_MAIL_BODY_RE.exec(body);
  if (!match) return null;
  const recipients = sanitizeText(match[2]);
  if (!recipients) return null;
  return { delay: match[1], recipients };
}

/**
 * 由事件构造通知标题与正文：
 * - 标题取通知标题（清洗控制字符/换行并限长）；
 * - 正文按来源生成摘要，绝不使用 event.body 的 untrusted 原文。
 */
export function buildNotificationContent(event) {
  const source = event && typeof event === "object" ? event : {};
  const kind = String(source.kind ?? "notification");
  if (kind === "approval") {
    const tool = sanitizeText(source.tool) || "未知工具";
    return {
      title: "待确认操作",
      body: truncateBody(`来自工具：${tool}`),
    };
  }
  if (kind === "turn_end") {
    return {
      title: sanitizeText(source.title) || "Personal Agent",
      body: "一轮对话已完成",
    };
  }
  const rawTitle = sanitizeText(source.title);
  const sourceName = String(source.source ?? "").trim();
  const label = SOURCE_LABELS[sourceName];
  let title = rawTitle;
  if (!title) {
    title = label ? `${label}通知` : "Personal Agent";
  }
  let body;
  if (sourceName === "mail") {
    const delayed = delayedMailNotice(source);
    if (delayed) {
      return {
        title: truncateBody(title, TITLE_MAX_CHARS),
        body: truncateBody(
          `将在 ${delayed.delay} 秒后发送给 ${delayed.recipients}`,
        ),
      };
    }
    const sender = sanitizeText(source.sender);
    body = sender ? `来自邮件：${sender}` : "来自邮件";
  } else if (sourceName === "schedule") {
    body = "定时任务已完成";
  } else if (sourceName === "followup") {
    body = "有新的跟进提醒";
  } else if (sourceName === "gateway_fallback") {
    body = "模型已自动切换";
  } else if (label) {
    body = `来自${label}`;
  } else {
    body = "有新通知";
  }
  return {
    title: truncateBody(title, TITLE_MAX_CHARS),
    body: truncateBody(body),
  };
}

/**
 * 把 /api/notifications 的通知行转成系统通知事件。
 * F2：silent 通知（如早报「今日无事」）只留在通知中心，不弹系统通知。
 */
export function notificationEventFromRow(row) {
  const source = row && typeof row === "object" ? row : {};
  const sourceName = String(source.source ?? "").trim();
  const actionRef =
    typeof source.actionRef === "string"
      ? source.actionRef
      : typeof source.action_ref === "string"
        ? source.action_ref
        : undefined;
  const parkedId =
    sourceName === "parked" && typeof actionRef === "string" && actionRef.trim()
      ? actionRef.trim()
      : null;
  return {
    id: typeof source.id === "string" && source.id ? source.id : null,
    kind: "notification",
    title: source.title,
    source: source.source,
    body: typeof source.body === "string" ? source.body : undefined,
    sender: typeof source.sender === "string" ? source.sender : undefined,
    sessionId: source.sessionId ?? source.session_id ?? null,
    silent: source.silent === true,
    actionRef,
    parkedId,
  };
}

/**
 * 创建系统通知器。
 * deps:
 *  - NotificationCtor：Electron Notification 或测试用假类（需有 isSupported/构造/on/show）
 *  - isForeground()：窗口是否在前台（前台不弹）
 *  - getPrefs()：读取当前偏好（每次弹出时读取，设置变更立即生效）
 *  - now()：返回当前 Date
 *  - focusWindow()：点击时恢复/聚焦窗口
 *  - sendIpc(channel, payload)：点击时通知渲染进程跳转会话
 *  - getIcon()：可选，返回通知图标
 *  - log(message)：可选日志
 */
export function createSystemNotifier(deps = {}) {
  const {
    NotificationCtor,
    isForeground = () => false,
    getPrefs = () => DEFAULT_NOTIFICATION_PREFS,
    now = () => new Date(),
    focusWindow,
    sendIpc,
    getIcon,
    log = () => {},
  } = deps;

  function notify(event) {
    const prefs = normalizeNotificationPrefs(
      typeof getPrefs === "function" ? getPrefs() : getPrefs,
    );
    if (!prefs.enabled) return { shown: false, reason: "disabled" };
    if (event && event.silent === true) {
      return { shown: false, reason: "silent" };
    }
    if (typeof isForeground === "function" && isForeground()) {
      return { shown: false, reason: "foreground" };
    }
    if (isQuietHours(now(), prefs)) {
      return { shown: false, reason: "quiet_hours" };
    }
    if (!NotificationCtor) return { shown: false, reason: "unsupported" };
    if (
      typeof NotificationCtor.isSupported === "function" &&
      !NotificationCtor.isSupported()
    ) {
      return { shown: false, reason: "unsupported" };
    }
    const content = buildNotificationContent(event);
    const payload = {
      sessionId: event?.sessionId ?? null,
      notificationId: event?.id ?? null,
    };
    const sessionId = typeof payload.sessionId === "string" && payload.sessionId.trim()
      ? payload.sessionId
      : null;
    const notificationId = typeof payload.notificationId === "string" && payload.notificationId.trim()
      ? payload.notificationId
      : null;
    const parkedId =
      typeof event?.parkedId === "string" && event.parkedId.trim()
        ? event.parkedId.trim()
        : null;
    const options = {
      title: content.title,
      body: truncateBody(content.body),
    };
    try {
      const icon = typeof getIcon === "function" ? getIcon() : null;
      if (icon) options.icon = icon;
      const notification = new NotificationCtor(options);
      notification.on("click", () => {
        try {
          if (typeof focusWindow === "function") focusWindow();
          if (typeof sendIpc === "function") {
            sendIpc(NOTIFICATION_JUMP_CHANNEL, {
              sessionId,
              notificationId,
              parkedId,
            });
          }
        } catch (error) {
          log(`系统通知点击处理失败：${error?.message ?? error}`);
        }
      });
      notification.show();
      return { shown: true, notification };
    } catch (error) {
      log(`系统通知失败：${error?.message ?? error}`);
      return { shown: false, reason: "error" };
    }
  }

  return { notify };
}
