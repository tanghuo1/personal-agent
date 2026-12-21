// B6：updater.mjs 离线单测（假 dialog / Notification / autoUpdater，不启动 Electron）。
import assert from "node:assert/strict";
import { test } from "node:test";

import { createUpdater } from "../updater.mjs";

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

class FakeAutoUpdater {
  constructor() {
    this.handlers = new Map();
    this.checkCalls = 0;
    this.downloadCalls = 0;
    this.quitCalls = [];
    this.checkError = null;
    this.downloadError = null;
  }

  on(event, handler) {
    const list = this.handlers.get(event) ?? [];
    list.push(handler);
    this.handlers.set(event, list);
  }

  emit(event, ...args) {
    for (const handler of this.handlers.get(event) ?? []) handler(...args);
  }

  async checkForUpdates() {
    this.checkCalls += 1;
    if (this.checkError) throw this.checkError;
  }

  async downloadUpdate() {
    this.downloadCalls += 1;
    if (this.downloadError) throw this.downloadError;
  }

  quitAndInstall(...args) {
    this.quitCalls.push(args);
  }
}

const flush = async () => {
  for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

function setup(overrides = {}) {
  FakeNotification.supported = true;
  FakeNotification.instances = [];
  const logs = [];
  const dialogs = [];
  const responses = [...(overrides.dialogResponses ?? [])];
  const state = { quitting: 0 };
  const autoUpdater = overrides.autoUpdater ?? new FakeAutoUpdater();
  let loadCalls = 0;
  const updater = createUpdater({
    app: { getVersion: () => overrides.version ?? "0.1.23" },
    dialog: {
      showMessageBox: (...args) => {
        const options = args.length === 2 ? args[1] : args[0];
        dialogs.push(options);
        const response = responses.length ? responses.shift() : 0;
        return Promise.resolve({ response });
      },
    },
    Notification: FakeNotification,
    isPackaged: overrides.isPackaged ?? true,
    log: (message) => logs.push(message),
    getMainWindow: () => overrides.mainWindow ?? null,
    setQuitting: () => {
      state.quitting += 1;
    },
    loadUpdater: () => {
      loadCalls += 1;
      if (overrides.loadError) throw overrides.loadError;
      return autoUpdater;
    },
  });
  return {
    updater,
    autoUpdater,
    logs,
    dialogs,
    state,
    options: overrides,
    loadCalls: () => loadCalls,
  };
}

function clearUpdateDisabled(t) {
  const previous = process.env.PA_UPDATE_DISABLED;
  delete process.env.PA_UPDATE_DISABLED;
  t.after(() => {
    if (previous === undefined) delete process.env.PA_UPDATE_DISABLED;
    else process.env.PA_UPDATE_DISABLED = previous;
  });
}

test("开发态：跳过更新检查且不加载 updater；手动检查给出提示", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ isPackaged: false });
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.loadCalls(), 0);
  assert.equal(ctx.dialogs.length, 0);
  assert.ok(ctx.logs.some((line) => line.includes("跳过更新检查（开发态未打包）")));

  await ctx.updater.checkForUpdates(true);
  assert.equal(ctx.loadCalls(), 0);
  assert.equal(ctx.dialogs.length, 1);
  assert.match(ctx.dialogs[0].message, /开发态/);
});

test("PA_UPDATE_DISABLED=1：打包态也跳过检查并记录原因", async (t) => {
  const previous = process.env.PA_UPDATE_DISABLED;
  process.env.PA_UPDATE_DISABLED = "1";
  t.after(() => {
    if (previous === undefined) delete process.env.PA_UPDATE_DISABLED;
    else process.env.PA_UPDATE_DISABLED = previous;
  });
  const ctx = setup({ isPackaged: true });
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.loadCalls(), 0);
  assert.ok(ctx.logs.some((line) => line.includes("PA_UPDATE_DISABLED=1")));
});

test("打包态：懒加载一次并配置 autoDownload/allowPrerelease，重复检查复用实例", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ version: "0.2.0-beta.1" });
  await ctx.updater.checkForUpdates(false);
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.loadCalls(), 1);
  assert.equal(ctx.autoUpdater.checkCalls, 2);
  assert.equal(ctx.autoUpdater.autoDownload, false);
  assert.equal(ctx.autoUpdater.autoInstallOnAppQuit, true);
  assert.equal(ctx.autoUpdater.allowPrerelease, true);
  assert.equal(typeof ctx.autoUpdater.logger?.info, "function");
  assert.ok(
    ctx.logs.some((line) =>
      line.includes("自动更新已启用：version=0.2.0-beta.1 allowPrerelease=true"),
    ),
  );
});

test("更新可用：弹系统通知与询问框，选择下载后调用 downloadUpdate 且同版本去重", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ dialogResponses: [0, 0] });
  await ctx.updater.checkForUpdates(false);
  ctx.autoUpdater.emit("update-available", { version: "0.2.0" });
  await flush();
  assert.equal(FakeNotification.instances.length, 1);
  assert.equal(FakeNotification.instances[0].shown, true);
  assert.match(FakeNotification.instances[0].options.body, /0\.2\.0/);
  assert.equal(ctx.dialogs.length, 1);
  assert.equal(ctx.dialogs[0].title, "发现新版本");
  assert.equal(ctx.autoUpdater.downloadCalls, 1);

  ctx.autoUpdater.emit("update-available", { version: "0.2.0" });
  await flush();
  assert.equal(ctx.dialogs.length, 1);
  assert.equal(FakeNotification.instances.length, 1);
});

test("更新可用但用户暂缓：不下载；下载失败恢复下载状态并记录日志", async (t) => {
  clearUpdateDisabled(t);
  const deferred = setup({ dialogResponses: [1] });
  await deferred.updater.checkForUpdates(false);
  deferred.autoUpdater.emit("update-available", { version: "0.3.0" });
  await flush();
  assert.equal(deferred.autoUpdater.downloadCalls, 0);
  assert.ok(deferred.logs.some((line) => line.includes("用户暂缓下载 v0.3.0")));

  const failing = setup({ dialogResponses: [0] });
  failing.autoUpdater.downloadError = new Error("disk full");
  await failing.updater.checkForUpdates(false);
  failing.autoUpdater.emit("update-available", { version: "0.4.0" });
  await flush();
  assert.equal(failing.autoUpdater.downloadCalls, 1);
  assert.ok(failing.logs.some((line) => line.includes("下载更新失败：disk full")));
});

test("更新已下载：确认后 setQuitting 并 quitAndInstall；选择稍后则不退出", async (t) => {
  clearUpdateDisabled(t);
  const confirm = setup({ dialogResponses: [0] });
  await confirm.updater.checkForUpdates(false);
  confirm.autoUpdater.emit("update-downloaded", { version: "0.2.0" });
  await flush();
  assert.equal(confirm.state.quitting, 1);
  assert.deepEqual(confirm.autoUpdater.quitCalls, [[true, true]]);
  assert.match(confirm.dialogs[0].message, /v0\.2\.0 已下载完成/);

  const later = setup({ dialogResponses: [1] });
  await later.updater.checkForUpdates(false);
  later.autoUpdater.emit("update-downloaded", { version: "0.2.0" });
  await flush();
  assert.equal(later.state.quitting, 0);
  assert.equal(later.autoUpdater.quitCalls.length, 0);
  assert.ok(later.logs.some((line) => line.includes("用户选择稍后安装")));
});

test("已是最新版本：仅手动检查弹提示，自动检查只记日志", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup();
  await ctx.updater.checkForUpdates(true);
  ctx.autoUpdater.emit("update-not-available");
  await flush();
  assert.equal(ctx.dialogs.length, 1);
  assert.match(ctx.dialogs[0].message, /已是最新版本（v0\.1\.23）/);

  await ctx.updater.checkForUpdates(false);
  ctx.autoUpdater.emit("update-not-available");
  await flush();
  assert.equal(ctx.dialogs.length, 1);
  assert.ok(ctx.logs.some((line) => line.includes("更新检查：已是最新版本")));
});

test("更新失败：手动检查弹警告并重置同版本提示，自动检查只记日志", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ dialogResponses: [0, 1] });
  await ctx.updater.checkForUpdates(true);
  ctx.autoUpdater.emit("error", new Error("network down"));
  await flush();
  assert.equal(ctx.dialogs.length, 1);
  assert.equal(ctx.dialogs[0].title, "检查更新失败");
  assert.equal(ctx.dialogs[0].detail, "network down");

  // error 后同一版本可以再次询问。
  ctx.autoUpdater.emit("update-available", { version: "0.2.0" });
  await flush();
  assert.equal(ctx.dialogs.length, 2);
  assert.equal(ctx.dialogs[1].title, "发现新版本");

  const auto = setup();
  await auto.updater.checkForUpdates(false);
  auto.autoUpdater.emit("error", new Error("offline"));
  await flush();
  assert.equal(auto.dialogs.length, 0);
  assert.ok(auto.logs.some((line) => line.includes("更新失败：offline")));
});

test("checkForUpdates 抛错：手动检查弹警告且 updateChecking 复位，下次检查仍执行", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ dialogResponses: [0] });
  ctx.autoUpdater.checkError = new Error("boom");
  await ctx.updater.checkForUpdates(true);
  assert.equal(ctx.dialogs.length, 1);
  assert.equal(ctx.dialogs[0].title, "检查更新失败");
  assert.ok(ctx.logs.some((line) => line.includes("更新检查失败：boom")));

  ctx.autoUpdater.checkError = null;
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.autoUpdater.checkCalls, 2);
});

test("加载 electron-updater 失败：记录日志并放弃，下次检查重新加载", async (t) => {
  clearUpdateDisabled(t);
  const ctx = setup({ loadError: new Error("missing app-update.yml") });
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.loadCalls(), 1);
  assert.ok(
    ctx.logs.some((line) => line.includes("无法加载 electron-updater：missing app-update.yml")),
  );

  ctx.options.loadError = null;
  await ctx.updater.checkForUpdates(false);
  assert.equal(ctx.loadCalls(), 2);
  assert.equal(ctx.autoUpdater.checkCalls, 1);
});

test("调度：开发态不排期；打包态首检后每 6 小时一次，stopUpdateSchedule 可取消", async (t) => {
  clearUpdateDisabled(t);
  const dev = setup({ isPackaged: false });
  dev.updater.startUpdateSchedule();
  assert.ok(dev.logs.some((line) => line.includes("自动更新未启用")));

  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const ctx = setup();
  t.after(() => {
    ctx.updater.stopUpdateSchedule();
    t.mock.timers.reset();
  });
  ctx.updater.startUpdateSchedule();
  t.mock.timers.tick(7999);
  await flush();
  assert.equal(ctx.loadCalls(), 0);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(ctx.autoUpdater.checkCalls, 1);

  ctx.updater.stopUpdateSchedule();
  t.mock.timers.tick(6 * 60 * 60 * 1000);
  await flush();
  assert.equal(ctx.autoUpdater.checkCalls, 1);
});
