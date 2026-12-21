// B6：notification-observer.mjs 离线单测（假 WS / 假 fetch / 假 Notification）。
import assert from "node:assert/strict";
import { test } from "node:test";

import { createNotificationObserver } from "../notification-observer.mjs";

class FakeNotification {
  static supported = true;
  static instances = [];

  static isSupported() {
    return FakeNotification.supported;
  }

  constructor(options) {
    this.options = options;
    this.shown = false;
    FakeNotification.instances.push(this);
  }

  on() {}

  show() {
    this.shown = true;
  }
}

class FakeWs {
  constructor() {
    this.sent = [];
    this.messageHandlers = [];
    this.closeHandlers = [];
    this.closeCalls = 0;
  }

  send(text) {
    this.sent.push(JSON.parse(text));
  }

  onMessage(handler) {
    this.messageHandlers.push(handler);
  }

  onClose(handler) {
    this.closeHandlers.push(handler);
  }

  /** 主动关闭：与真实 ws-observer 一致，不触发 onClose。 */
  close() {
    this.closeCalls += 1;
  }

  /** 模拟远端断开或协议违规。 */
  drop() {
    for (const handler of this.closeHandlers) handler();
  }

  emit(message) {
    const text = typeof message === "string" ? message : JSON.stringify(message);
    for (const handler of this.messageHandlers) handler(text);
  }
}

const flush = async () => {
  for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

const CONN = { port: 8765, token: "tok-1" };

function createHarness(overrides = {}) {
  FakeNotification.supported = true;
  FakeNotification.instances = [];
  const logs = [];
  const fetchCalls = [];
  const connectCalls = [];
  const sockets = [];
  const responses = overrides.responses ?? {};
  const customConnect = overrides.connectWsImpl;
  const connectWsImpl = (host, port, path) => {
    connectCalls.push({ host, port, path });
    if (customConnect) return customConnect(host, port, path);
    const ws = new FakeWs();
    sockets.push(ws);
    return Promise.resolve(ws);
  };
  const fetchImpl = async (url, init) => {
    fetchCalls.push({ url, init });
    const parsed = new URL(url);
    const handler = responses[parsed.pathname];
    if (!handler) return { ok: true, status: 200, json: async () => ({}) };
    const body = typeof handler === "function" ? handler(parsed, init) : handler;
    return { ok: true, status: 200, json: async () => body };
  };
  const observer = createNotificationObserver({
    Notification: FakeNotification,
    getMainWindow: () => overrides.mainWindow ?? null,
    getNotificationPrefs: () =>
      overrides.prefs ?? { enabled: true, quietStart: "00:00", quietEnd: "00:00" },
    focusWindow: () => {},
    getIcon: () => null,
    log: (message) => logs.push(message),
    connectWsImpl,
    fetchImpl,
  });
  return { observer, logs, fetchCalls, connectCalls, sockets };
}

test("无连接信息：startNotificationObserver 直接返回，不发起连接", async () => {
  const h = createHarness();
  h.observer.startNotificationObserver(null);
  h.observer.startNotificationObserver(undefined);
  await flush();
  assert.equal(h.connectCalls.length, 0);
  assert.equal(h.fetchCalls.length, 0);
});

test("连接成功后：发送 hello，并订阅默认会话与非归档会话（归档/非法 id 跳过）", async (t) => {
  const h = createHarness({
    responses: {
      "/api/sessions": {
        sessions: [{ id: "s-1" }, { id: "s-2", archived: true }, { id: "" }, { nope: 1 }],
      },
      "/api/notifications": { notifications: [] },
    },
  });
  t.after(() => h.observer.stopNotificationObserver());
  h.observer.startNotificationObserver(CONN);
  await flush();

  assert.equal(h.connectCalls.length, 1);
  assert.deepEqual(h.connectCalls[0], { host: "127.0.0.1", port: 8765, path: "/ws" });
  const ws = h.sockets[0];
  const hello = ws.sent.find((message) => message.type === "hello");
  assert.deepEqual(hello, {
    type: "hello",
    protocol: 1,
    token: "tok-1",
    client: "personal-agent-shell-observer",
  });
  const subscribed = ws.sent
    .filter((message) => message.type === "subscribe")
    .map((message) => message.sessionId);
  assert.deepEqual(subscribed.sort(), ["default", "s-1"]);
  assert.equal(ws.sent.filter((m) => m.type === "subscribe").length, 2);

  const urls = h.fetchCalls.map((call) => {
    const parsed = new URL(call.url);
    return `${parsed.pathname}${parsed.search}`;
  });
  assert.ok(urls.includes("/api/sessions?includeArchived=0"));
  assert.ok(urls.includes("/api/notifications?unread=1&limit=20"));
  for (const call of h.fetchCalls) {
    assert.equal(call.init.headers["X-PA-Token"], "tok-1");
  }
});

test("事件基线：历史事件不弹通知，基线之后的新事件才弹；错误帧与坏 JSON 不崩溃", async (t) => {
  const h = createHarness();
  t.after(() => {
    h.observer.stopNotificationObserver();
    t.mock.timers.reset();
  });
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  h.observer.startNotificationObserver(CONN);
  await flush();
  const ws = h.sockets[0];
  ws.emit({ type: "snapshot", sessionId: "default", lastSeq: 5, pendingApprovals: [] });
  ws.emit({ type: "event", sessionId: "default", seq: 4, name: "turn.end" });
  ws.emit({ type: "event", sessionId: "default", seq: 5, name: "turn.end" });
  await flush();
  assert.equal(FakeNotification.instances.length, 0);

  ws.emit({ type: "event", sessionId: "default", seq: 6, name: "turn.end" });
  await flush();
  assert.equal(FakeNotification.instances.length, 1);
  assert.equal(FakeNotification.instances[0].options.body, "一轮对话已完成");

  ws.emit("not json");
  ws.emit({ type: "error", code: "E_BAD", message: "bad frame" });
  await flush();
  assert.ok(h.logs.some((line) => line.includes("通知观察者收到错误：E_BAD bad frame")));
  assert.equal(FakeNotification.instances.length, 1);
});

test("待确认项：snapshot 预置和重复的 approval.request 只弹一次", async (t) => {
  const h = createHarness();
  t.after(() => h.observer.stopNotificationObserver());
  h.observer.startNotificationObserver(CONN);
  await flush();
  const ws = h.sockets[0];
  ws.emit({ type: "snapshot", pendingApprovals: [{ id: "a-1" }] });
  ws.emit({ type: "approval.request", id: "a-1", tool: "shell", sessionId: "s-1" });
  ws.emit({ type: "approval.request", id: "a-2", tool: "write_file", sessionId: "s-1" });
  ws.emit({ type: "approval.request", id: "a-2", tool: "write_file", sessionId: "s-1" });
  await flush();
  assert.equal(FakeNotification.instances.length, 1);
  assert.equal(FakeNotification.instances[0].options.title, "待确认操作");
  assert.equal(FakeNotification.instances[0].options.body, "来自工具：write_file");
});

test("通知中心：首次拉取只建立基线，之后新增行按时间正序通知且不重复弹", async (t) => {
  let notifications = [{ id: "n-1", title: "旧通知", source: "schedule" }];
  const h = createHarness({
    responses: { "/api/notifications": () => ({ notifications }) },
  });
  t.after(() => {
    h.observer.stopNotificationObserver();
    t.mock.timers.reset();
  });
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  h.observer.startNotificationObserver(CONN);
  await flush();
  assert.equal(FakeNotification.instances.length, 0);

  notifications = [
    { id: "n-3", title: "新通知C", source: "mail", sender: "a@b.c" },
    { id: "n-2", title: "新通知B", source: "followup" },
    { id: "n-1", title: "旧通知", source: "schedule" },
  ];
  t.mock.timers.tick(8000);
  await flush();
  assert.equal(FakeNotification.instances.length, 2);
  assert.equal(FakeNotification.instances[0].options.body, "有新的跟进提醒");
  assert.equal(FakeNotification.instances[1].options.body, "来自邮件：a@b.c");

  t.mock.timers.tick(8000);
  await flush();
  assert.equal(FakeNotification.instances.length, 2);
});

test("断线重连：首次等待 1s，再次失败退避到 2s，成功后重置退避", async (t) => {
  const created = [];
  let rejectNext = false;
  const h = createHarness({
    connectWsImpl: () => {
      if (rejectNext) return Promise.reject(new Error("refused"));
      const ws = new FakeWs();
      created.push(ws);
      return Promise.resolve(ws);
    },
  });
  t.after(() => {
    h.observer.stopNotificationObserver();
    t.mock.timers.reset();
  });
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  h.observer.startNotificationObserver(CONN);
  await flush();
  assert.equal(h.connectCalls.length, 1);
  assert.equal(created.length, 1);

  created[0].drop();
  rejectNext = true;
  t.mock.timers.tick(999);
  await flush();
  assert.equal(h.connectCalls.length, 1);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(h.connectCalls.length, 2);

  t.mock.timers.tick(1999);
  await flush();
  assert.equal(h.connectCalls.length, 2);
  rejectNext = false;
  t.mock.timers.tick(1);
  await flush();
  assert.equal(h.connectCalls.length, 3);
  assert.equal(created.length, 2);
});

test("stopNotificationObserver：主动关闭连接并清掉轮询与重连定时器", async (t) => {
  const h = createHarness({
    responses: { "/api/sessions": { sessions: [{ id: "s-1" }] } },
  });
  t.after(() => t.mock.timers.reset());
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  h.observer.startNotificationObserver(CONN);
  await flush();
  const ws = h.sockets[0];
  const fetchCountBefore = h.fetchCalls.length;

  h.observer.stopNotificationObserver();
  assert.equal(ws.closeCalls, 1);
  t.mock.timers.tick(20000);
  await flush();
  assert.equal(h.fetchCalls.length, fetchCountBefore);
  assert.equal(h.connectCalls.length, 1);
  assert.equal(FakeNotification.instances.length, 0);
});
