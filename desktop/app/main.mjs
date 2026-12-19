// Personal Agent 桌面壳：单实例、守护进程子进程、托盘与通知。
//
// 运行形态：
//  - 开发态：`electron .`（app/）→ spawn `.venv/Scripts/python.exe main.py serve`（仓库根）。
//  - 打包态：`resources/app.asar` → spawn `resources/daemon/personal-agent.exe serve`。
//
// 与 daemon 的握手：子进程把实际端口写入 <data_dir>/daemon/port、令牌写入
// <data_dir>/daemon/token（均为原子替换写入）。本进程轮询读到后加载
// http://127.0.0.1:<port>/，WebSocket 在 /ws。
//
// 数据目录：PERSONAL_AGENT_DATA_DIR 覆盖，否则 %APPDATA%\personal-agent。
// 子进程只认 DATA_DIR（agent.config），所以启动时把 DATA_DIR 设成同一路径；
// PERSONAL_AGENT_DATA_DIR 只是壳自身的便捷变量。
//
// 故障策略：daemon 异常退出时按 1s / 2s / 4s 退避自动重启，最多 3 次 / 5 分钟
// （daemon-restart-policy.mjs）。健康连接建立后不会立刻清空配额：连续健康满
// 60 秒才重置，短暂健康后的再次崩溃仍占用窗口。用尽后显示错误页（带「重试」
// 按钮），改为手动重试；退出、用户停止、正常退出码 0 一律不自动重启，避免
// 崩溃/重启死循环。

import {
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import os from "node:os";
import process from "node:process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createUpdater } from "./updater.mjs";
import {
  DEFAULT_NOTIFICATION_PREFS,
  normalizeNotificationPrefs,
} from "./system-notifications.mjs";
import { createNotificationObserver } from "./notification-observer.mjs";
import { createDaemonClient } from "./daemon-client.mjs";
import { classifyNavigation, NavigationKind } from "./navigation-policy.mjs";
import { cleanupPortableTempIfNeeded } from "./portable-cleanup.mjs";
import {
  createRestartPolicy,
  DEFAULT_STABLE_HEALTH_MS,
} from "./daemon-restart-policy.mjs";

import {
  app,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  dialog,
  ipcMain,
  nativeImage,
  screen,
  shell,
} from "electron";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const isPackaged = app.isPackaged;
// 开发态：desktop/app/；打包态：resources/（app.asar 的上一级）。
const APP_ROOT = isPackaged ? path.dirname(app.getAppPath()) : __dirname;
// 仓库根（开发态）：desktop/app/ 的上两级。
const REPO_ROOT = path.resolve(__dirname, "..", "..");
// CLI 源码（开发态）：repo/cli —— main.py 所在处。
const CLI_ROOT = path.join(REPO_ROOT, "cli");

// ---------------------------------------------------------------------------
// 数据目录、日志与 port/token 发现；守护进程子进程：见 daemon-client.mjs
// ---------------------------------------------------------------------------

const {
  DATA_DIR,
  DAEMON_DIR,
  LOG_FILE,
  NOTIFICATION_PREFS_FILE,
  log,
  delay,
  checkDaemonHealth,
  waitForDaemonFiles,
  DaemonProcess,
} = createDaemonClient({
  app,
  isPackaged,
  appRoot: APP_ROOT,
  repoRoot: REPO_ROOT,
  cliRoot: CLI_ROOT,
  isQuitting: () => quitting,
  cancelStableReset,
  stopNotificationObserver: () => stopNotificationObserver(),
  showFailure,
  handleDaemonCrash,
});

// 已发现的连接信息：主进程持有，preload 通过同步 IPC 读取。
let connection = null;

/** preload 取连接信息（同步：页面脚本执行早期就要拿到 port/token）。 */
ipcMain.on("pa:get-connection", (event) => {
  event.returnValue = connection ? { ...connection } : null;
});

// ---------------------------------------------------------------------------
// 系统通知偏好（F1）：<data_dir>/notification-prefs.json
// ---------------------------------------------------------------------------

function loadNotificationPrefs() {
  try {
    const raw = readFileSync(NOTIFICATION_PREFS_FILE, "utf8");
    return normalizeNotificationPrefs(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_NOTIFICATION_PREFS };
  }
}

function saveNotificationPrefs(prefs) {
  try {
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(NOTIFICATION_PREFS_FILE, `${JSON.stringify(prefs, null, 2)}\n`, "utf8");
  } catch (error) {
    log(`保存系统通知设置失败：${error?.message ?? error}`);
  }
}

let notificationPrefs = loadNotificationPrefs();

ipcMain.on("pa:get-notification-prefs", (event) => {
  event.returnValue = { ...notificationPrefs };
});

ipcMain.on("pa:set-notification-prefs", (event, raw) => {
  notificationPrefs = normalizeNotificationPrefs(raw);
  saveNotificationPrefs(notificationPrefs);
  log(
    `系统通知设置已更新：enabled=${notificationPrefs.enabled} ` +
      `quiet=${notificationPrefs.quietStart}-${notificationPrefs.quietEnd}`,
  );
  event.returnValue = { ...notificationPrefs };
});

// ---------------------------------------------------------------------------
// 窗口 / 托盘 / 错误页
// ---------------------------------------------------------------------------

let mainWindow = null;
let tray = null;
let quitting = false;
let lastFailure = "";
let retryInFlight = false;
const daemonProcess = new DaemonProcess();

// 自动重启状态：restartPolicy 只统计自动尝试；手动重试取消倒计时且不占用配额。
const restartPolicy = createRestartPolicy();
let restartTimer = null;
let autoRestartActive = false;
// 稳定健康重置：健康检查通过只启动计时，连续健康满窗口后才清空重启配额。
let stableResetTimer = null;
let healthySince = null;

const TRAY_ICON = path.join(__dirname, "icons", "tray.png");

function fallbackIcon() {
  // 1x1 透明 PNG —— 图标缺失时不让 Tray 构造直接抛错。
  return nativeImage.createFromBuffer(
    Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==",
      "base64",
    ),
  );
}

function trayIcon() {
  return existsSync(TRAY_ICON) ? nativeImage.createFromPath(TRAY_ICON) : fallbackIcon();
}

/** 壳自身错误页的 file: URL；仅这个文件允许在窗口内以 file: 方式导航。 */
const ERROR_PAGE_URL = pathToFileURL(path.join(__dirname, "error.html")).href;

/**
 * 导航策略随连接状态变化：只有拿到握手结果后，对应 origin 才算内部。
 * 每次判定都重新读取 connection，重试换了端口也不会沿用旧 origin。
 */
function navigationPolicyOptions() {
  return {
    daemonUrl: connection ? `http://127.0.0.1:${connection.port}/` : "",
    errorPageUrl: ERROR_PAGE_URL,
  };
}

/** 只把策略判定为 external-allowed（https:）的目标交给系统浏览器。 */
function openInSystemBrowser(url, source) {
  // 二次判定：调用方即使传错，也绝不把非 https 交给 shell.openExternal。
  const verdict = classifyNavigation(url, navigationPolicyOptions());
  if (verdict.kind !== NavigationKind.EXTERNAL_ALLOWED) {
    log(`已拒绝外部打开（${source}，${verdict.reason}）：${verdict.url}`);
    return;
  }
  log(`已在系统浏览器打开（${source}）：${verdict.url}`);
  shell.openExternal(verdict.url).catch((error) => {
    log(`打开系统浏览器失败（${source}）：${verdict.url} —— ${error?.message ?? error}`);
  });
}

/**
 * 导航 / 新窗口守卫：
 *  - will-navigate 只放行当前 daemon origin 与壳自身错误页（#retry 是同文档导航，
 *    不经过这里，行为不变）；
 *  - 外部 http(s) 一律阻止离开应用，其中 https 交给系统浏览器；其它协议只记日志；
 *  - setWindowOpenHandler 永远 deny：应用内不创建新窗口，https 可外部打开。
 */
function installNavigationGuards(window) {
  const { webContents } = window;

  const handleNavigation = (event, url, source) => {
    const verdict = classifyNavigation(url, navigationPolicyOptions());
    if (verdict.kind === NavigationKind.INTERNAL) return;
    event.preventDefault();
    if (verdict.kind === NavigationKind.EXTERNAL_ALLOWED) {
      openInSystemBrowser(verdict.url, source);
    } else {
      log(`已拦截${source}（${verdict.reason}）：${verdict.url}`);
    }
  };

  webContents.on("will-navigate", (event, url) => handleNavigation(event, url, "页面导航"));
  // 服务端 30x 不触发 will-navigate；同样按策略判定，避免同源入口把窗口带出去。
  webContents.on("will-redirect", (event, url) => handleNavigation(event, url, "重定向"));

  webContents.setWindowOpenHandler(({ url }) => {
    const verdict = classifyNavigation(url, navigationPolicyOptions());
    if (verdict.kind === NavigationKind.EXTERNAL_ALLOWED) {
      openInSystemBrowser(verdict.url, "新窗口");
    } else {
      log(`已拦截新窗口（${verdict.reason}）：${verdict.url}`);
    }
    // 任何情况下都不在应用内开新窗口。
    return { action: "deny" };
  });
}

function createWindow() {
  const { workArea } = screen.getPrimaryDisplay();
  const width = Math.min(1280, Math.max(720, Math.floor(workArea.width * 0.8)));
  const height = Math.min(860, Math.max(540, Math.floor(workArea.height * 0.8)));
  mainWindow = new BrowserWindow({
    width,
    height,
    title: "Personal Agent",
    icon: existsSync(TRAY_ICON) ? TRAY_ICON : undefined,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  // 导航/新窗口守卫：必须在任何页面加载之前挂上。
  installNavigationGuards(mainWindow);
  mainWindow.on("close", (event) => {
    if (!quitting && tray) {
      // 关闭到托盘：拦下默认关闭，隐藏窗口。
      event.preventDefault();
      mainWindow.hide();
    }
  });
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
  // 错误页的「重试」按钮把 hash 改成 #retry —— 同文档导航，主进程可靠收到；
  // 不需要额外的 IPC 暴露。
  mainWindow.webContents.on("did-navigate-in-page", (_event, url, isMainFrame) => {
    if (!isMainFrame || typeof url !== "string") return;
    if (url.startsWith("file:") && url.includes("#retry")) retryDaemon();
  });
  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show();
  });
  return mainWindow;
}

/** 显示并聚焦窗口；从托盘隐藏状态唤起时先 show 再 focus。 */
function focusWindow() {
  if (!app.isReady()) return; // 第二条实例可能在 whenReady 之前到达。
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow();
    if (!connection) loadErrorPage(mainWindow, lastFailure || "守护进程尚未连接", "error");
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  if (!mainWindow.isVisible()) mainWindow.show();
  mainWindow.show();
  mainWindow.focus();
}

function createTray() {
  if (tray) return;
  tray = new Tray(trayIcon());
  tray.setToolTip("Personal Agent");
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: "显示主窗口 (Show)", click: () => focusWindow() },
      { label: "检查更新 (Check for updates)", click: () => checkForUpdates(true) },
      { type: "separator" },
      {
        label: "退出 (Quit)",
        click: () => {
          // 先置位：close 处理器不再拦关闭，before-quit 开始清场。
          quitting = true;
          app.quit();
        },
      },
    ]),
  );
  tray.on("click", () => focusWindow());
  tray.on("double-click", () => focusWindow());
}

/** daemon 缺失/失败时的可读错误页 —— 不是白屏。 */
function loadErrorPage(window, message, mode = "error") {
  if (!window || window.isDestroyed()) return;
  window
    .loadFile(path.join(__dirname, "error.html"), {
      query: {
        reason: String(message),
        dataDir: DATA_DIR,
        logPath: LOG_FILE,
        mode,
      },
    })
    .catch((error) => {
      // error.html 本身缺失（打包异常）时也不能白屏。
      log(`错误页加载失败：${error?.message ?? error}`);
      const text = `Personal Agent 启动失败\n\n${String(message)}\n\n数据目录：${DATA_DIR}`;
      window.loadURL(`data:text/plain;charset=utf-8,${encodeURIComponent(text)}`);
    });
}

/** 记录并展示失败原因；同时停掉通知观察者（它连的是旧端口）。 */
function showFailure(message, label = "启动失败") {
  lastFailure = String(message);
  log(`${label}：${lastFailure.replace(/\s*\n\s*/g, " ")}`);
  stopNotificationObserver();
  if (mainWindow && !mainWindow.isDestroyed()) {
    loadErrorPage(mainWindow, lastFailure, "error");
    // 托盘隐藏状态下出错：把窗口叫回前台，否则用户看不到任何反馈。
    if (!mainWindow.isVisible()) mainWindow.show();
    mainWindow.focus();
  }
}

// ---------------------------------------------------------------------------
// 异常退出 → 有界自动重启
// ---------------------------------------------------------------------------

/** 取消尚未执行的自动重启；返回是否真的取消了。 */
function cancelAutoRestart() {
  if (restartTimer === null) return false;
  clearTimeout(restartTimer);
  restartTimer = null;
  log("已取消排队中的自动重启");
  return true;
}

/** 取消稳定健康计时；崩溃/退出/停止时调用，死亡连接绝不能重置配额。 */
function cancelStableReset() {
  if (stableResetTimer !== null) {
    clearTimeout(stableResetTimer);
    stableResetTimer = null;
  }
  healthySince = null;
}

/** 稳定健康计时到点：清空滚动配额；定时器提前触发时先补足剩余时间。 */
function finishStableReset() {
  stableResetTimer = null;
  if (quitting || healthySince === null) {
    healthySince = null;
    return;
  }
  const elapsed = Date.now() - healthySince;
  const remaining = DEFAULT_STABLE_HEALTH_MS - elapsed;
  if (remaining > 0) {
    stableResetTimer = setTimeout(finishStableReset, remaining);
    return;
  }
  healthySince = null;
  restartPolicy.markStable();
  log(
    `守护进程已连续健康 ${DEFAULT_STABLE_HEALTH_MS / 1000} 秒：` +
      "自动重启配额已重置",
  );
}

/**
 * 健康检查通过：只重置连续失败/退避，滚动配额留到连续健康满
 * DEFAULT_STABLE_HEALTH_MS。短暂健康后的再次崩溃仍占用配额。
 */
function noteDaemonHealthy() {
  if (quitting) return;
  restartPolicy.reset();
  if (stableResetTimer !== null) return; // 已在同一个连续健康区间内
  healthySince = Date.now();
  stableResetTimer = setTimeout(finishStableReset, DEFAULT_STABLE_HEALTH_MS);
  log(
    `守护进程健康：连续健康 ${DEFAULT_STABLE_HEALTH_MS / 1000} 秒后` +
      "才重置自动重启配额",
  );
}

/**
 * 异常退出入口：只在没有手动重试/自动重启在进行时排队一次。
 * 退避与配额完全由 restartPolicy 决定，避免崩溃后热循环。
 */
function handleDaemonCrash(verdict, detailOverride) {
  if (quitting) return;
  cancelStableReset();
  const detail = detailOverride || verdict.detail;
  log(`守护进程异常退出：${detail}`);
  if (retryInFlight) {
    log("手动重试进行中：本次退出由手动重试流程处理，不再排队自动重启");
    return;
  }
  if (autoRestartActive) {
    log("自动重启进行中：本次退出由当前自动重启流程处理");
    return;
  }
  if (restartTimer !== null) {
    log("已有自动重启在倒计时：忽略重复的退出事件");
    return;
  }
  scheduleAutoRestart({ detail, failedAttempt: false });
}

/** 按策略排队下一次自动重启；用尽时显示可手动重试的失败页。 */
function scheduleAutoRestart({ detail, failedAttempt }) {
  if (quitting) return;
  const plan = restartPolicy.plan();
  if (!plan.allowed) {
    const minutes = Math.max(1, Math.round(plan.windowMs / 60000));
    const message =
      `守护进程异常退出（${detail}）。\n` +
      `自动重启已达上限（${plan.maxAttempts}/${plan.maxAttempts}，` +
      `${minutes} 分钟内），已停止自动重启。\n` +
      "请查看壳日志与守护进程日志，修复后点击「重试」手动启动。";
    log(
      `自动重启已达上限（${plan.maxAttempts}/${plan.maxAttempts}，` +
        `${minutes} 分钟窗口），转为手动重试`,
    );
    showFailure(message, "自动重启放弃");
    return;
  }

  const message = failedAttempt
    ? `自动重启失败，正在重试（${plan.attempt}/${plan.maxAttempts}），` +
      `${plan.delayMs}ms 后执行…`
    : `守护进程异常退出（${detail}），正在自动重启（${plan.attempt}/${plan.maxAttempts}）…`;
  showFailure(message, failedAttempt ? "自动重启失败" : "自动重启");
  log(`计划自动重启 ${plan.attempt}/${plan.maxAttempts}：${plan.delayMs}ms 后执行`);

  restartTimer = setTimeout(() => {
    restartTimer = null;
    if (quitting) return;
    if (!restartPolicy.consume()) {
      log("自动重启配额在等待期间已用尽，转为手动重试");
      showFailure(
        "自动重启配额已用尽，已停止自动重启。\n" +
          "请查看壳日志与守护进程日志，修复后点击「重试」手动启动。",
        "自动重启放弃",
      );
      return;
    }
    runAutoRestart(plan.attempt, plan.maxAttempts);
  }, plan.delayMs);
}

/** 执行一次自动重启；连接或健康检查失败都算这次尝试失败。 */
async function runAutoRestart(attempt, maxAttempts) {
  if (quitting) return;
  autoRestartActive = true;
  try {
    log(`自动重启 ${attempt}/${maxAttempts}：开始`);
    const ok = await connectToDaemon();
    if (quitting) {
      log(`自动重启 ${attempt}/${maxAttempts}：应用正在退出，放弃后续尝试`);
      return;
    }
    if (ok) {
      log(
        `自动重启 ${attempt}/${maxAttempts}：成功，` +
          `连续健康满 ${DEFAULT_STABLE_HEALTH_MS / 1000} 秒后才重置配额`,
      );
      return;
    }
    log(`自动重启 ${attempt}/${maxAttempts}：失败`);
    if (daemonProcess.isRunning()) {
      // 连接失败但进程还活着：结束它，下一次尝试才能真正从头启动。
      log("自动重启失败：终止无响应的守护进程，准备下一次尝试");
      try {
        await daemonProcess.stopAndWait(2000);
      } catch (error) {
        log(`终止无响应的守护进程失败：${error?.message ?? error}`);
      }
    }
    scheduleAutoRestart({ detail: "自动重启失败", failedAttempt: true });
  } finally {
    autoRestartActive = false;
  }
}

// ---------------------------------------------------------------------------
// 通知观察者（第二条 WS 客户端）：见 notification-observer.mjs
// ---------------------------------------------------------------------------

const { startNotificationObserver, stopNotificationObserver } = createNotificationObserver({
  Notification,
  getMainWindow: () => mainWindow,
  getNotificationPrefs: () => notificationPrefs,
  focusWindow,
  getIcon: trayIcon,
  log,
});

// ---------------------------------------------------------------------------
// 自动更新（electron-updater，仅打包态）：见 updater.mjs
// ---------------------------------------------------------------------------

const { checkForUpdates, startUpdateSchedule, stopUpdateSchedule } = createUpdater({
  app,
  dialog,
  Notification,
  isPackaged,
  log,
  getMainWindow: () => mainWindow,
  setQuitting: () => {
    quitting = true;
  },
});

// ---------------------------------------------------------------------------
// 启动流程
// ---------------------------------------------------------------------------

/**
 * 启动（或复用）daemon，等 port/token，加载页面，最后接上通知观察者。
 * 返回 false 表示失败（错误页已由本函数或退出回调展示）。
 */
async function connectToDaemon() {
  if (quitting) return false;
  stopNotificationObserver();
  connection = null;

  if (!daemonProcess.isRunning()) {
    daemonProcess.reset();
    // 旧 port 文件指向已死端口：先删掉，避免新一轮握手读到过期端口。
    try {
      rmSync(path.join(DAEMON_DIR, "port"), { force: true });
    } catch {
      // 文件不存在或没有权限 —— 后续等待会给出明确失败。
    }
    try {
      daemonProcess.start();
    } catch (error) {
      showFailure(`无法启动守护进程：${error?.message ?? error}`);
      return false;
    }
  }

  const conn = await waitForDaemonFiles(30000, () => daemonProcess.exitCode !== null);
  if (!conn) {
    // daemon 已退出：退出回调负责错误页，别重复覆盖。
    if (daemonProcess.exitCode !== null) return false;
    showFailure(
      `30 秒内未发现 ${path.join(DAEMON_DIR, "port")} / token。\n` +
        "守护进程仍在运行但没有写出连接信息。",
    );
    return false;
  }
  connection = conn;

  const url = `http://127.0.0.1:${conn.port}/`;
  let lastError = "";
  // 端口文件出现 ≠ HTTP 已开始监听：短暂重试后再判定失败。
  for (let attempt = 0; attempt < 10; attempt += 1) {
    if (daemonProcess.exitCode !== null) return false;
    try {
      await mainWindow.loadURL(url);
      log(`已加载 ${url}`);
      // 页面加载完成 ≠ daemon 可用：鉴权探活失败同样按本次连接失败处理。
      const health = await checkDaemonHealth(conn);
      if (!health.ok) {
        log(`守护进程健康检查失败：${health.reason}`);
        if (daemonProcess.isRunning()) {
          log("健康检查失败：终止无响应的守护进程，供下一次重试重新启动");
          try {
            await daemonProcess.stopAndWait(1500);
          } catch (error) {
            log(`终止无响应的守护进程失败：${error?.message ?? error}`);
          }
        }
        showFailure(
          `守护进程健康检查失败：${health.reason}\n` +
            "本次连接按失败处理；请检查 shell.log 后点击「重试」。",
          "健康检查失败",
        );
        return false;
      }
      if (quitting) {
        log("应用正在退出：放弃本次健康连接");
        return false;
      }
      noteDaemonHealthy();
      const details = health.payload ?? {};
      log(
        `守护进程健康检查通过（pid=${details.pid ?? "?"} ` +
          `version=${details.version ?? "?"} protocol=${details.protocol ?? "?"}）`,
      );
      startNotificationObserver(conn);
      return true;
    } catch (error) {
      lastError = error?.message ?? String(error);
      await delay(400);
    }
  }
  showFailure(`页面加载失败：${url}\n${lastError}`);
  return false;
}

/** 重试入口：同一时刻只允许一个；手动重试不得占用自动重启配额。 */
async function retryDaemon() {
  if (quitting || retryInFlight) return;
  if (autoRestartActive) {
    log("自动重启正在进行：忽略手动重试");
    return;
  }
  const canceled = cancelAutoRestart();
  retryInFlight = true;
  try {
    log(canceled ? "用户触发重试（已取消排队中的自动重启）" : "用户触发重试");
    if (mainWindow && !mainWindow.isDestroyed()) {
      loadErrorPage(mainWindow, "正在重新连接守护进程…", "starting");
    }
    if (!daemonProcess.isRunning()) daemonProcess.reset();
    await connectToDaemon();
  } finally {
    retryInFlight = false;
  }
}

async function boot() {
  createWindow();
  createTray();
  // 启动期间也显示可读文字，而不是空白窗口（30s 等待期尤其明显）。
  loadErrorPage(mainWindow, "正在启动本地守护进程…", "starting");
  await connectToDaemon();
  // 更新检查不阻塞启动：daemon 起不来也要能收更新提示（错误页照常显示）。
  startUpdateSchedule();
}

// ---------------------------------------------------------------------------
// 退出清场
// ---------------------------------------------------------------------------

let shutdownStarted = false;
let shutdownDone = false;

async function shutdown() {
  quitting = true;
  cancelAutoRestart();
  cancelStableReset();
  stopUpdateSchedule();
  stopNotificationObserver();
  if (tray) {
    try {
      tray.destroy();
    } catch {
      // 托盘已销毁。
    }
    tray = null;
  }
  try {
    await daemonProcess.stopAndWait();
  } catch (error) {
    log(`终止守护进程失败：${error?.message ?? error}`);
  }
  log("桌面壳已退出");
}

app.on("before-quit", (event) => {
  quitting = true;
  if (shutdownDone) return; // 第二次 quit：清场已完成，放行。
  event.preventDefault();
  if (shutdownStarted) return;
  shutdownStarted = true;
  shutdown()
    .catch((error) => log(`退出清场异常：${error?.message ?? error}`))
    .finally(() => {
      shutdownDone = true;
      app.quit();
    });
});

// ---------------------------------------------------------------------------
// 单实例锁 → 进入主流程
// ---------------------------------------------------------------------------

if (!app.requestSingleInstanceLock()) {
  // 第二个实例：退出即可；不建 tray/window，也不碰 daemon。
  app.quit();
} else {
  // Portable 版从 %TEMP% 下的解压目录运行；启动时清理同前缀旧目录，只保留
  // 当前正在用的这一份。任何失败都静默忽略，不能影响启动。
  try {
    cleanupPortableTempIfNeeded({
      execPath: process.execPath,
      tmpDir: os.tmpdir(),
      log,
    });
  } catch (error) {
    log(`Portable 临时目录清理失败（已忽略）：${error?.message ?? error}`);
  }

  // 第二条实例：唤起已有窗口（含托盘隐藏态），并取消正常的关闭到托盘。
  app.on("second-instance", () => focusWindow());

  app.whenReady().then(() => {
    app.setAppUserModelId("com.personal-agent.desktop");
    app.on("activate", () => focusWindow());
    app.on("window-all-closed", () => {
      if (!tray) app.quit(); // 无托盘（异常路径）时不留下无窗口进程。
    });
    // Windows 注销/关机：session-end 没有 preventDefault，只能立即同步清场，
    // 尽量不留孤儿 daemon。
    app.on("session-end", () => {
      quitting = true;
      stopNotificationObserver();
      if (tray) {
        try {
          tray.destroy();
        } catch {
          // 已销毁。
        }
        tray = null;
      }
      const child = daemonProcess.child;
      if (child && child.exitCode === null) {
        daemonProcess.signalTree(child.pid, true);
      }
    });
    boot();
  });
}