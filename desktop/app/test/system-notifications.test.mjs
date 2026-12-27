// F1 系统通知离线测试：用假 Notification 验证前台/免打扰/截断/点击跳转 IPC。
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  BODY_MAX_CHARS,
  DEFAULT_NOTIFICATION_PREFS,
  buildNotificationContent,
  createSystemNotifier,
  isQuietHours,
  normalizeNotificationPrefs,
  truncateBody,
  NOTIFICATION_JUMP_CHANNEL,
} from "../system-notifications.mjs";
import * as systemNotifications from "../system-notifications.mjs";

class FakeNotification {
  static supported = true;
  static instances = [];

  static isSupported() {
    return FakeNotification.supported;
  }

  static reset() {
    FakeNotification.supported = true;
    FakeNotification.instances = [];
  }

  constructor(options) {
    this.options = options;
    this.handlers = {};
    this.shown = false;
    FakeNotification.instances.push(this);
  }

  on(event, handler) {
    this.handlers[event] = handler;
  }

  show() {
    this.shown = true;
  }

  click() {
    this.handlers.click?.();
  }
}

function makeNotifier(overrides = {}) {
  FakeNotification.reset();
  const calls = { focus: 0, ipc: [] };
  const prefs = overrides.prefs ?? { ...DEFAULT_NOTIFICATION_PREFS };
  const notifier = createSystemNotifier({
    NotificationCtor: FakeNotification,
    isForeground: () => overrides.foreground ?? false,
    getPrefs: () => overrides.livePrefs?.() ?? prefs,
    now: () => new Date(overrides.now ?? "2026-12-17T12:00:00"),
    focusWindow: () => {
      calls.focus += 1;
    },
    sendIpc: (channel, payload) => {
      calls.ipc.push({ channel, payload });
    },
    log: () => {},
  });
  return { notifier, calls, prefs };
}

const sampleEvent = {
  id: "n1",
  kind: "notification",
  title: "定时任务",
  source: "schedule",
  sessionId: "session-1",
};

test("默认偏好：系统通知默认开，免打扰默认 23:00–08:00", () => {
  assert.deepEqual(normalizeNotificationPrefs(null), {
    enabled: true,
    quietStart: "23:00",
    quietEnd: "08:00",
  });
  assert.equal(DEFAULT_NOTIFICATION_PREFS.enabled, true);
  assert.equal(DEFAULT_NOTIFICATION_PREFS.quietStart, "23:00");
  assert.equal(DEFAULT_NOTIFICATION_PREFS.quietEnd, "08:00");
  // 非法时间回退默认值，布尔值保持严格。
  assert.deepEqual(normalizeNotificationPrefs({ enabled: false, quietStart: "xx", quietEnd: "25:00" }), {
    enabled: false,
    quietStart: "23:00",
    quietEnd: "08:00",
  });
});

test("窗口在前台时不弹系统通知", () => {
  const { notifier } = makeNotifier({ foreground: true });
  const result = notifier.notify(sampleEvent);
  assert.equal(result.shown, false);
  assert.equal(result.reason, "foreground");
  assert.equal(FakeNotification.instances.length, 0);
});

test("免打扰时段内不弹，时段外正常弹", () => {
  const quietNight = makeNotifier({ now: "2026-12-17T23:30:00" });
  const night = quietNight.notifier.notify(sampleEvent);
  assert.equal(night.shown, false);
  assert.equal(night.reason, "quiet_hours");

  const quietEarly = makeNotifier({ now: "2026-12-17T02:15:00" });
  assert.equal(quietEarly.notifier.notify(sampleEvent).shown, false);

  const daytime = makeNotifier({ now: "2026-12-17T12:00:00" });
  const shown = daytime.notifier.notify(sampleEvent);
  assert.equal(shown.shown, true);
  assert.equal(FakeNotification.instances.length, 1);
  assert.equal(FakeNotification.instances[0].shown, true);

  // 08:00 与 23:00 边界：左闭右开。
  const atEnd = makeNotifier({ now: "2026-12-17T08:00:00" });
  assert.equal(atEnd.notifier.notify(sampleEvent).shown, true);
  const atStart = makeNotifier({ now: "2026-12-17T23:00:00" });
  assert.equal(atStart.notifier.notify(sampleEvent).shown, false);
});

test("关闭系统通知开关后不弹", () => {
  const { notifier } = makeNotifier({
    prefs: { enabled: false, quietStart: "23:00", quietEnd: "08:00" },
  });
  const result = notifier.notify(sampleEvent);
  assert.equal(result.shown, false);
  assert.equal(result.reason, "disabled");
  assert.equal(FakeNotification.instances.length, 0);
});

test("通知正文截断到 120 字以内", () => {
  assert.equal(truncateBody("a".repeat(200)).length, BODY_MAX_CHARS);
  assert.equal(BODY_MAX_CHARS, 120);

  const { notifier } = makeNotifier();
  const result = notifier.notify({
    id: "a1",
    kind: "approval",
    tool: "x".repeat(300),
    sessionId: "session-1",
  });
  assert.equal(result.shown, true);
  const body = FakeNotification.instances[0].options.body;
  assert.ok(body.length <= 120, `body length ${body.length} should be <= 120`);
  assert.ok(body.startsWith("来自工具："));
});

test("点击通知聚焦窗口并发出跳转 IPC", () => {
  const { notifier, calls } = makeNotifier();
  const result = notifier.notify(sampleEvent);
  assert.equal(result.shown, true);
  FakeNotification.instances[0].click();
  assert.equal(calls.focus, 1);
  assert.equal(calls.ipc.length, 1);
  assert.equal(calls.ipc[0].channel, NOTIFICATION_JUMP_CHANNEL);
  assert.equal(calls.ipc[0].payload.sessionId, "session-1");
  assert.equal(calls.ipc[0].payload.notificationId, "n1");
});

test("延迟发信通知系统通知文字为「将在 N 秒后发送给 x」且点开跳到这条通知", () => {
  const event = systemNotifications.notificationEventFromRow({
    id: "mail-queue-note-1",
    title: "邮件已进入发送队列",
    body: "30 秒后发出给 a@b.com，可撤回",
    source: "mail",
    sessionId: "session-1",
    actionLabel: "撤回",
    actionRef: "q1",
  });
  const { notifier, calls } = makeNotifier();
  const result = notifier.notify(event);
  assert.equal(result.shown, true);
  const options = FakeNotification.instances[0].options;
  assert.equal(options.title, "邮件已进入发送队列");
  assert.equal(options.body, "将在 30 秒后发送给 a@b.com");
  FakeNotification.instances[0].click();
  assert.equal(calls.ipc.length, 1);
  assert.equal(calls.ipc[0].channel, NOTIFICATION_JUMP_CHANNEL);
  assert.equal(calls.ipc[0].payload.notificationId, "mail-queue-note-1");
  assert.equal(calls.ipc[0].payload.sessionId, "session-1");
});

test("延迟发信通知文字使用实际延迟秒数与多个收件人", () => {
  const content = buildNotificationContent({
    id: "mail-queue-note-2",
    kind: "notification",
    title: "邮件已进入发送队列",
    source: "mail",
    body: "60 秒后发出给 a@b.com, c@d.com，可撤回",
  });
  assert.equal(content.title, "邮件已进入发送队列");
  assert.equal(content.body, "将在 60 秒后发送给 a@b.com, c@d.com");
});

test("通知正文只用来源摘要，不包含 untrusted 原文", () => {
  const rawSecret = "<<UNTRUSTED RAW EMAIL BODY 机密原文>>";
  const mail = buildNotificationContent({
    id: "m1",
    kind: "notification",
    title: "新邮件",
    source: "mail",
    sender: "boss@example.com",
    body: rawSecret,
  });
  assert.equal(mail.title, "新邮件");
  assert.equal(mail.body, "来自邮件：boss@example.com");
  assert.ok(!mail.body.includes(rawSecret));
  assert.ok(!mail.body.includes("机密原文"));

  const mailNoSender = buildNotificationContent({
    title: "新邮件",
    source: "mail",
    body: rawSecret,
  });
  assert.equal(mailNoSender.body, "来自邮件");

  const approval = buildNotificationContent({
    kind: "approval",
    tool: "shell",
    params: { command: "rm -rf / # untrusted" },
  });
  assert.equal(approval.title, "待确认操作");
  assert.equal(approval.body, "来自工具：shell");
  assert.ok(!approval.body.includes("rm -rf"));
});

test("今日无事 silent 通知只写通知中心，不弹系统通知", () => {
  assert.equal(typeof systemNotifications.notificationEventFromRow, "function");
  const event = systemNotifications.notificationEventFromRow({
    id: "briefing-quiet-1",
    title: "每日早报",
    source: "schedule",
    sessionId: "daily-briefing",
    silent: true,
  });
  assert.equal(event.silent, true);
  assert.equal(event.sessionId, "daily-briefing");
  const { notifier } = makeNotifier({ now: "2026-12-17T12:00:00" });
  const result = notifier.notify(event);
  assert.equal(result.shown, false);
  assert.equal(result.reason, "silent");
  assert.equal(FakeNotification.instances.length, 0);
});

test("普通通知 silent=false 照常弹出", () => {
  assert.equal(typeof systemNotifications.notificationEventFromRow, "function");
  const event = systemNotifications.notificationEventFromRow({
    id: "briefing-busy-1",
    title: "每日早报",
    source: "schedule",
    sessionId: "daily-briefing",
    silent: false,
  });
  assert.equal(event.silent, false);
  const { notifier } = makeNotifier({ now: "2026-12-17T12:00:00" });
  const result = notifier.notify(event);
  assert.equal(result.shown, true);
  assert.equal(FakeNotification.instances.length, 1);
});

test("isQuietHours 支持跨午夜与同日时段", () => {
  const prefs = { enabled: true, quietStart: "23:00", quietEnd: "08:00" };
  assert.equal(isQuietHours(new Date("2026-12-17T23:30:00"), prefs), true);
  assert.equal(isQuietHours(new Date("2026-12-17T07:59:00"), prefs), true);
  assert.equal(isQuietHours(new Date("2026-12-17T08:00:00"), prefs), false);
  assert.equal(
    isQuietHours(new Date("2026-12-17T13:30:00"), {
      enabled: true,
      quietStart: "13:00",
      quietEnd: "14:00",
    }),
    true,
  );
  assert.equal(
    isQuietHours(new Date("2026-12-17T15:00:00"), {
      enabled: true,
      quietStart: "13:00",
      quietEnd: "14:00",
    }),
    false,
  );
});

test("C2 parked 通知系统跳转带 parkedId=actionRef，非 parked 通知不带", () => {
  const row = {
    id: "n-parked-1",
    title: "发邮件给 alice@example.com",
    body: "已存为待批准操作",
    source: "parked",
    sessionId: "session-p",
    actionLabel: "查看",
    actionRef: "parked-row-42",
  };
  const event = systemNotifications.notificationEventFromRow(row);
  assert.equal(event.parkedId, "parked-row-42");
  const { notifier, calls } = makeNotifier();
  const result = notifier.notify(event);
  assert.equal(result.shown, true);
  FakeNotification.instances[0].click();
  assert.equal(calls.ipc[0].channel, NOTIFICATION_JUMP_CHANNEL);
  assert.equal(calls.ipc[0].payload.parkedId, "parked-row-42");
  assert.equal(calls.ipc[0].payload.notificationId, "n-parked-1");

  // 非 parked 来源即使带 actionRef（如延迟发信撤回 id）也不当 parkedId。
  const mailEvent = systemNotifications.notificationEventFromRow({
    id: "n-mail-1",
    title: "延迟发信",
    source: "mail",
    actionRef: "queue-1",
  });
  assert.equal(mailEvent.parkedId, null);
  notifier.notify(mailEvent);
  FakeNotification.instances[1].click();
  assert.equal(calls.ipc[1].payload.parkedId, null);
});
