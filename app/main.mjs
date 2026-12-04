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

import { spawn } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { connectWs } from "./ws-observer.mjs";

import {
  app,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  ipcMain,
  nativeImage,
  screen,
} from "electron";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const isPackaged = app.isPackaged;
// 开发态：app/；打包态：resources/（app.asar 的上一级）。
const APP_ROOT = isPackaged ? path.dirname(app.getAppPath()) : __dirname;
// 仓库根（开发态）：app/ 的上一级 —— main.py 所在处。
const REPO_ROOT = path.dirname(__dirname);

// ---------------------------------------------------------------------------
// 数据目录与 port/token 发现
// ---------------------------------------------------------------------------

function resolveDataDir() {
  const override = process.env.PERSONAL_AGENT_DATA_DIR?.trim();
  if (override) return path.resolve(override);
  const appdata = process.env.APPDATA?.trim();
  if (appdata) return path.join(appdata, "personal-agent");
  if (process.platform === "win32") {
    // APPDATA 缺失（极小概率）：退到用户 profile。
    const home = process.env.USERPROFILE?.trim();
    if (home) return path.join(home, "AppData", "Roaming", "personal-agent");
  }
  return path.join(app.getPath("home"), ".local", "share", "personal-agent");
}

const DATA_DIR = resolveDataDir();
const DAEMON_DIR = path.join(DATA_DIR, "daemon");

// 已发现的连接信息：主进程持有，preload 通过同步 IPC 读取。
let connection = null;

/** preload 取连接信息（同步：页面脚本执行早期就要拿到 port/token）。 */
ipcMain.on("pa:get-connection", (event) => {
  event.returnValue = connection ? { ...connection } : null;
});

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** 读 port/token 文件；任一无有效值即返回 null（容忍原子替换窗口）。 */
function readDaemonFiles() {
  try {
    const port = Number.parseInt(readFileSync(path.join(DAEMON_DIR, "port"), "utf8").trim(), 10);
    const token = readFileSync(path.join(DAEMON_DIR, "token"), "utf8").trim();
    if (Number.isInteger(port) && port > 0 && port < 65536 && token) {
      return { port, token };
    }
  } catch {
    // 文件尚未出现或读到半截 —— 由调用方决定是否继续等。
  }
  return null;
}

async function waitForDaemonFiles(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const found = readDaemonFiles();
    if (found) return found;
    if (Date.now() >= deadline) return null;
    await delay(250);
  }
}

// ---------------------------------------------------------------------------
// 守护进程子进程
// ---------------------------------------------------------------------------

class DaemonProcess {
  constructor() {
    this.child = null;
    this.exitCode = null;
    this.stopping = false;
  }

  command() {
    if (isPackaged) {
      const exe = path.join(APP_ROOT, "daemon", "personal-agent.exe");
      return {
        exe,
        args: ["serve"],
        // 安装目录只用于定位随包资源；工具的工作区由 AGENT_WORKSPACE 决定。
        cwd: path.dirname(exe),
      };
    }
    // 开发态默认用仓库内 .venv 解释器，可用 PERSONAL_AGENT_PYTHON 覆盖。
    const venvPython =
      process.platform === "win32"
        ? path.join(REPO_ROOT, ".venv", "Scripts", "python.exe")
        : path.join(REPO_ROOT, ".venv", "bin", "python");
    const python = process.env.PERSONAL_AGENT_PYTHON?.trim() || venvPython;
    return { exe: python, args: ["main.py", "serve"], cwd: REPO_ROOT };
  }

  start() {
    if (this.child) return;
    const { exe, args, cwd } = this.command();
    if (!existsSync(exe)) {
      throw new Error(
        isPackaged
          ? `打包内缺少守护进程：${exe}`
          : `找不到 Python 解释器：${exe}\n可用 PERSONAL_AGENT_PYTHON 指定。`,
      );
    }
    this.child = spawn(exe, args, {
      cwd,
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
      env: {
        ...process.env,
        DATA_DIR,
        PERSONAL_AGENT_DATA_DIR: DATA_DIR,
        ...(isPackaged
          ? {
              AGENT_WORKSPACE:
                process.env.PERSONAL_AGENT_WORKSPACE?.trim() ||
                process.env.USERPROFILE ||
                app.getPath("home"),
            }
          : {}),
      },
    });
    this.child.stdout.on("data", (chunk) => logChunk("daemon", chunk));
    this.child.stderr.on("data", (chunk) => logChunk("daemon", chunk));
    this.child.on("error", (error) => {
      this.exitCode = -1;
      this.onUnexpectedExit(`无法启动守护进程：${error.message}`);
    });
    this.child.on("exit", (code) => {
      this.exitCode = code ?? -1;
      this.onUnexpectedExit(`守护进程已退出（码 ${code ?? "未知"}）`);
    });
  }

  onUnexpectedExit(reason) {
    if (this.stopping) return;
    if (mainWindow && !mainWindow.isDestroyed()) {
      loadErrorPage(mainWindow, reason);
    } else {
      app.quit();
    }
  }

  /** 杀整棵进程树（Windows: taskkill /T；其它平台对进程组发 SIGTERM）。 */
  stop() {
    const child = this.child;
    if (!child || child.exitCode !== null) return;
    this.stopping = true;
    if (process.platform === "win32") {
      spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], {
        windowsHide: true,
        stdio: "ignore",
      });
      return;
    }
    try {
      process.kill(-child.pid, "SIGTERM");
    } catch {
      child.kill("SIGTERM");
    }
  }
}

function logChunk(tag, chunk) {
  for (const line of String(chunk).split(/\r?\n/)) {
    if (line.trim()) console.log(`[${tag}] ${line}`);
  }
}

// ---------------------------------------------------------------------------
// 窗口 / 托盘 / 错误页
// ---------------------------------------------------------------------------

let mainWindow = null;
let tray = null;
let quitting = false;
const daemonProcess = new DaemonProcess();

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
  mainWindow.on("close", (event) => {
    if (!quitting && tray) {
      // 关闭到托盘：拦下默认关闭，隐藏窗口。
      event.preventDefault();
      mainWindow.hide();
    }
  });
  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show();
  });
  return mainWindow;
}

function focusWindow() {
  if (!app.isReady()) return; // 第二条实例可能在 whenReady 之前到达。
  if (!mainWindow || mainWindow.isDestroyed()) createWindow();
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function createTray() {
  tray = new Tray(trayIcon());
  tray.setToolTip("Personal Agent");
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: "显示主窗口", click: () => focusWindow() },
      { type: "separator" },
      {
        label: "退出",
        click: () => {
          quitting = true;
          app.quit();
        },
      },
    ]),
  );
  tray.on("click", () => focusWindow());
}

/** daemon 缺失/失败时的可读错误页 —— 不是白屏。 */
function loadErrorPage(window, message) {
  if (!window || window.isDestroyed()) return;
  window.loadFile(path.join(__dirname, "error.html"), {
    query: { reason: String(message), dataDir: DATA_DIR },
  });
}

// ---------------------------------------------------------------------------
// 通知观察者（第二条 WS 客户端）
// ---------------------------------------------------------------------------

const OBSERVER_CLIENT = "personal-agent-shell-observer";
let observer = null;
let observerTimer = null;
let observerStopped = true;

/**
 * 第二条 WS 客户端：认证后监听 turn.end，弹系统通知。
 * 断线按 1s→15s 退避重连；观察者失效不影响主窗口。
 *
 * 订阅范围：daemon 只向「已 subscribe 的会话」广播事件，而订阅发生在客户端
 * hello/prompt 时。壳不知道渲染进程当前会话 id，因此固定订阅 `default`
 * （首次加载时渲染进程用的也是它）。其它会话要能通知，需要 daemon 侧做广播
 * （已同 daemon 负责人确认范围）。
 */
function startNotificationObserver(conn) {
  observerStopped = false;
  let backoff = 1000;

  const schedule = (waitMs) => {
    if (observerStopped) return;
    if (observer) {
      observer.close();
      observer = null;
    }
    backoff = Math.min(backoff * 2, 15000);
    observerTimer = setTimeout(connectOnce, waitMs);
  };

  const connectOnce = () => {
    connectWs("127.0.0.1", conn.port, "/ws")
      .then((ws) => {
        if (observerStopped) {
          ws.close();
          return;
        }
        observer = ws;
        backoff = 1000;
        ws.onClose(() => schedule(backoff));
        ws.onMessage((text) => {
          let message;
          try {
            message = JSON.parse(text);
          } catch {
            return;
          }
          if (message.type === "event" && message.name === "turn.end" && Notification.isSupported()) {
            new Notification({
              title: "Personal Agent",
              body: "一轮对话已完成",
              icon: trayIcon(),
            }).show();
          }
        });
        ws.send(
          JSON.stringify({
            type: "hello",
            protocol: 1,
            token: conn.token,
            client: OBSERVER_CLIENT,
            sessionId: "default",
            lastSeq: 0,
          }),
        );
      })
      .catch(() => schedule(backoff));
  };

  connectOnce();
}

function stopNotificationObserver() {
  observerStopped = true;
  if (observerTimer) {
    clearTimeout(observerTimer);
    observerTimer = null;
  }
  if (observer) {
    observer.close();
    observer = null;
  }
}

// ---------------------------------------------------------------------------
// 启动流程
// ---------------------------------------------------------------------------

async function boot() {
  createWindow();
  createTray();

  try {
    daemonProcess.start();
  } catch (error) {
    loadErrorPage(mainWindow, String(error?.message ?? error));
    return;
  }

  const conn = await waitForDaemonFiles(30000);
  if (!conn) {
    const exited = daemonProcess.exitCode;
    loadErrorPage(
      mainWindow,
      `30 秒内未发现 ${path.join(DAEMON_DIR, "port")} / token。\n` +
        (exited === null ? "守护进程仍在运行但没有写出连接信息。" : `守护进程退出码：${exited}`),
    );
    return;
  }
  connection = conn;

  const url = `http://127.0.0.1:${conn.port}/`;
  // 端口文件出现 ≠ HTTP 已开始监听：短暂重试后再判定失败。
  let loaded = false;
  for (let attempt = 0; attempt < 10 && !loaded; attempt += 1) {
    try {
      await mainWindow.loadURL(url);
      loaded = true;
    } catch {
      await delay(400);
    }
  }
  if (!loaded) {
    loadErrorPage(mainWindow, `页面加载失败：${url}（daemon 尚未监听 HTTP）。`);
    return;
  }
  startNotificationObserver(conn);
}

// ---------------------------------------------------------------------------
// 单实例锁 → 进入主流程
// ---------------------------------------------------------------------------

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => focusWindow());

  app.whenReady().then(() => {
    app.setAppUserModelId("com.personal-agent.desktop");
    app.on("activate", () => focusWindow());
    app.on("before-quit", () => {
      quitting = true;
      stopNotificationObserver();
      daemonProcess.stop();
    });
    app.on("window-all-closed", () => {
      if (!tray) app.quit(); // 无托盘（异常路径）时不留下无窗口进程。
    });
    boot();
  });
}