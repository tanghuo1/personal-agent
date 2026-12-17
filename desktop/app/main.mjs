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

import { spawn, spawnSync } from "node:child_process";
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import os from "node:os";
import process from "node:process";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import { connectWs } from "./ws-observer.mjs";
import {
  createSystemNotifier,
  DEFAULT_NOTIFICATION_PREFS,
  normalizeNotificationPrefs,
} from "./system-notifications.mjs";
import { classifyNavigation, NavigationKind } from "./navigation-policy.mjs";
import { cleanupPortableTempIfNeeded } from "./portable-cleanup.mjs";
import {
  classifyExit,
  createRestartPolicy,
  DEFAULT_STABLE_HEALTH_MS,
  ExitKind,
} from "./daemon-restart-policy.mjs";
import {
  defaultWorkspaceDir,
  fallbackWorkspaceDir,
  prepareWorkspace,
} from "./workspace-path.mjs";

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
// 数据目录、日志与 port/token 发现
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
const LOG_FILE = path.join(DATA_DIR, "shell.log");
const NOTIFICATION_PREFS_FILE = path.join(DATA_DIR, "notification-prefs.json");
const LOG_MAX_BYTES = 2 * 1024 * 1024; // 约 2 MB，超出后滚动为 shell.log.1
let logBytes = -1; // 首次写入时再取文件大小。

// 打包态工作区：默认「文档/Personal Agent」，创建失败才退到 <data_dir>/workspace，
// 绝不回退到整个用户目录（home / USERPROFILE）。开发态沿用 daemon 的默认根，
// 只有显式设置 PERSONAL_AGENT_WORKSPACE 时才把它作为 AGENT_WORKSPACE 传入。
let workspace = null;

/**
 * 读取 `config.json` 里的全盘模式声明（`workspace: "*"` 或同义词）。
 *
 * 打包态必须由这里读取：daemon 拿到的 AGENT_WORKSPACE 由本文件决定，
 * daemon 自己读 config.json 的结果会被这里覆盖。读失败一律按受限模式处理。
 */
function unrestrictedWorkspaceDeclared() {
  try {
    const raw = readFileSync(path.join(DATA_DIR, "config.json"), "utf8");
    const value = JSON.parse(raw)?.workspace;
    if (typeof value !== "string") return false;
    return ["*", "unrestricted", "any", "all"].includes(value.trim().toLowerCase());
  } catch {
    return false;
  }
}

function resolvePackagedWorkspace() {
  if (workspace) return workspace;
  let documents = "";
  try {
    documents = app.getPath("documents");
  } catch (error) {
    log(`读取系统「文档」目录失败：${error?.message ?? error}`);
  }
  const fallbackPath = fallbackWorkspaceDir(DATA_DIR);
  workspace = prepareWorkspace({
    override: process.env.PERSONAL_AGENT_WORKSPACE,
    // 读不到「文档」目录时直接落到数据目录，仍然不会用 home。
    defaultPath: documents ? defaultWorkspaceDir(documents) : fallbackPath,
    fallbackPath,
    ensureDir: (directory) => mkdirSync(directory, { recursive: true }),
    log,
  });
  log(
    `工作区：${workspace.path}（来源 ${workspace.source}` +
      `${workspace.fallback ? "，默认目录不可用" : ""}）`,
  );
  return workspace;
}

/** 当前 shell.log 放不下这一行时，滚动成 shell.log.1 再新建。 */
function rotateLog() {
  try {
    // Windows 的 rename 不能覆盖已存在的目标文件。
    rmSync(`${LOG_FILE}.1`, { force: true });
    renameSync(LOG_FILE, `${LOG_FILE}.1`);
  } catch {
    // 没有旧日志（首次运行）或没有权限 —— 忽略。
  }
  logBytes = 0;
}

/** 写 shell.log（大小上限约 2MB）并转发到控制台；日志失败不影响壳。 */
function log(message) {
  const line = `[${new Date().toISOString()}] ${message}`;
  console.log(line);
  try {
    if (logBytes < 0) {
      try {
        logBytes = statSync(LOG_FILE).size;
      } catch {
        logBytes = 0;
      }
    }
    const size = Buffer.byteLength(line, "utf8") + 1;
    if (logBytes + size > LOG_MAX_BYTES) rotateLog();
    mkdirSync(DATA_DIR, { recursive: true });
    appendFileSync(LOG_FILE, `${line}\n`, "utf8");
    logBytes += size;
  } catch {
    // 权限/磁盘问题不能拖垮壳。
  }
}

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

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function raceTimeout(promise, ms) {
  return Promise.race([promise, delay(ms).then(() => false)]);
}

// 健康检查必须轻量：只打本机 /api/health，2 秒内不返回即判定本次连接失败。
const HEALTH_CHECK_TIMEOUT_MS = 2000;

/**
 * 调用守护进程的鉴权健康检查。
 * 返回 `{ ok: true, payload }` 或 `{ ok: false, reason }`；从不抛异常。
 */
async function checkDaemonHealth(conn, timeoutMs = HEALTH_CHECK_TIMEOUT_MS) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`http://127.0.0.1:${conn.port}/api/health`, {
      headers: { "x-pa-token": conn.token },
      signal: controller.signal,
    });
    if (!response.ok) {
      let detail = "";
      try {
        const body = await response.json();
        if (body?.error) detail = `（${body.error}）`;
      } catch {
        // 错误响应体不是 JSON —— 状态码已经足够。
      }
      return { ok: false, reason: `HTTP ${response.status}${detail}` };
    }
    let payload;
    try {
      payload = await response.json();
    } catch {
      return { ok: false, reason: "响应不是合法 JSON" };
    }
    if (!payload || payload.ok !== true) {
      return { ok: false, reason: "健康检查返回 ok !== true" };
    }
    return { ok: true, payload };
  } catch (error) {
    const reason =
      error?.name === "AbortError"
        ? `健康检查超时（${timeoutMs}ms）`
        : String(error?.message ?? error);
    return { ok: false, reason };
  } finally {
    clearTimeout(timer);
  }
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

/**
 * 轮询连接文件。
 *
 * `isDead` 让等待在 daemon 退出时立刻结束，而不是白等满 30 秒。
 */
async function waitForDaemonFiles(timeoutMs = 30000, isDead = () => false) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const found = readDaemonFiles();
    if (found) return found;
    if (isDead()) return null;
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
    this.reported = false;
  }

  isRunning() {
    return this.child !== null && this.child.exitCode === null;
  }

  /** 进程已退出时清空状态，供「重试」重新 spawn。 */
  reset() {
    if (this.isRunning()) return;
    this.child = null;
    this.exitCode = null;
    this.stopping = false;
    this.reported = false;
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
    return { exe: python, args: ["main.py", "serve"], cwd: CLI_ROOT };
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
    this.exitCode = null;
    this.stopping = false;
    this.reported = false;
    this.child = spawn(exe, args, {
      cwd,
      windowsHide: true,
      // 非 Windows：独立进程组，退出时能一次杀掉整棵树。
      detached: process.platform !== "win32",
      stdio: ["ignore", "pipe", "pipe"],
      env: {
        ...process.env,
        DATA_DIR,
        PERSONAL_AGENT_DATA_DIR: DATA_DIR,
        ...(isPackaged
          ? {
              AGENT_WORKSPACE: unrestrictedWorkspaceDeclared()
                ? "*"
                : resolvePackagedWorkspace().path,
            }
          : process.env.PERSONAL_AGENT_WORKSPACE?.trim()
            ? {
                AGENT_WORKSPACE: path.resolve(
                  process.env.PERSONAL_AGENT_WORKSPACE.trim(),
                ),
              }
            : {}),
      },
    });
    log(`守护进程已启动：pid=${this.child.pid ?? "?"}（${exe} ${args.join(" ")}）`);
    this.child.stdout.on("data", (chunk) => logChunk("daemon", chunk));
    this.child.stderr.on("data", (chunk) => logChunk("daemon", chunk));
    this.child.on("error", (error) => {
      this.exitCode = -1;
      cancelStableReset();
      const verdict = classifyExit({
        code: -1,
        signal: null,
        stopping: this.stopping,
        quitting,
      });
      log(`守护进程启动失败：${error.message}（分类 ${verdict.kind}）`);
      this.onUnexpectedExit(verdict, `无法启动守护进程：${error.message}`);
    });
    this.child.on("exit", (code, signal) => {
      this.exitCode = code ?? -1;
      cancelStableReset();
      const verdict = classifyExit({
        code,
        signal,
        stopping: this.stopping,
        quitting,
      });
      log(
        `守护进程退出分类：${verdict.kind}（${verdict.detail}）` +
          ` autoRestart=${verdict.autoRestart} silent=${verdict.silent}`,
      );
      if (verdict.kind === ExitKind.UNEXPECTED) {
        this.onUnexpectedExit(verdict);
        return;
      }
      if (verdict.silent || this.reported) return;
      // 正常退出码 0：不自动重启，但仍给出可操作的错误页。
      this.reported = true;
      stopNotificationObserver();
      showFailure(
        `守护进程已正常退出（${verdict.detail}）。\n点击「重试」重新启动守护进程。`,
      );
    });
  }

  /** 非预期退出：交给重启策略；手动停止/退出/已上报时不重复处理。 */
  onUnexpectedExit(verdict, detailOverride) {
    if (this.stopping || quitting || this.reported) return;
    this.reported = true;
    stopNotificationObserver();
    handleDaemonCrash(verdict, detailOverride);
  }

  /** 向整棵进程树发终止信号；force=true 时强制结束。 */
  signalTree(pid, force) {
    if (!pid) return;
    if (process.platform === "win32") {
      const args = ["/pid", String(pid), "/T"];
      if (force) args.push("/F");
      const result = spawnSync("taskkill", args, { windowsHide: true, stdio: "ignore" });
      if (result.error) log(`taskkill 失败（pid=${pid}）：${result.error.message}`);
      return;
    }
    try {
      process.kill(-pid, force ? "SIGKILL" : "SIGTERM");
    } catch {
      try {
        process.kill(pid, force ? "SIGKILL" : "SIGTERM");
      } catch (error) {
        log(`终止守护进程失败（pid=${pid}）：${error.message}`);
      }
    }
  }

  /**
   * 先礼后兵：正常终止整棵树 → 等 graceMs → 强制 taskkill /F → 再等 2s。
   * 返回时 child 已清空；不留下孤儿进程。
   */
  async stopAndWait(graceMs = 4000) {
    const child = this.child;
    if (!child || child.exitCode !== null) {
      this.child = null;
      return;
    }
    this.stopping = true;
    const exited = new Promise((resolve) => {
      if (child.exitCode !== null) {
        resolve(true);
        return;
      }
      child.once("exit", () => resolve(true));
    });
    log(`正在终止守护进程树（pid=${child.pid}）`);
    this.signalTree(child.pid, false);
    if (!(await raceTimeout(exited, graceMs))) {
      log(`守护进程 ${graceMs}ms 内未退出，强制终止整棵树`);
      this.signalTree(child.pid, true);
      if (!(await raceTimeout(exited, 2000))) {
        try {
          child.kill("SIGKILL");
        } catch {
          // 已经退出或句柄失效。
        }
        await raceTimeout(exited, 1000);
      }
    }
    this.child = null;
  }
}

function logChunk(tag, chunk) {
  for (const line of String(chunk).split(/\r?\n/)) {
    if (line.trim()) log(`[${tag}] ${line}`);
  }
}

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
// 通知观察者（第二条 WS 客户端）
// ---------------------------------------------------------------------------

const OBSERVER_CLIENT = "personal-agent-shell-observer";
let observer = null;
let observerTimer = null;
let observerPollTimer = null;
let observerDebounceTimer = null;
let observerStopped = true;

const systemNotifier = createSystemNotifier({
  NotificationCtor: Notification,
  isForeground: () =>
    Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isFocused()),
  getPrefs: () => notificationPrefs,
  now: () => new Date(),
  focusWindow,
  sendIpc: (channel, payload) => {
    if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed()) {
      mainWindow.webContents.send(channel, payload);
    }
  },
  getIcon: () => trayIcon(),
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
      const response = await fetch(`http://127.0.0.1:${conn.port}${urlPath}`, {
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
        systemNotifier.notify({
          id,
          kind: "notification",
          title: row.title,
          source: row.source,
          sender: typeof row.sender === "string" ? row.sender : undefined,
          sessionId: row.sessionId ?? row.session_id ?? null,
        });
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
    connectWs("127.0.0.1", conn.port, "/ws")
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

// ---------------------------------------------------------------------------
// 自动更新（electron-updater，仅打包态）
// ---------------------------------------------------------------------------
//
// 仓库公开，检查更新不需要 token：electron-builder 的 publish 配置会写进
// resources/app-update.yml（provider=github owner=tanghuo1 repo=personal-agent），
// 壳直接读它。开发态没有 app-update.yml，也不该联网，故只在 app.isPackaged 且
// PA_UPDATE_DISABLED!=="1" 时懒加载 electron-updater。
//
// 策略：autoDownload=false（先问用户），autoInstallOnAppQuit=true（下载完等
// 下次正常退出时静默安装）。ready 后检查一次，之后每 6 小时一次；任何错误
// 只写 shell.log，不退出、不重试循环。

const UPDATE_INTERVAL_MS = 6 * 60 * 60 * 1000;
const UPDATE_INITIAL_DELAY_MS = 8000;
let updateTimer = null;
let updateChecking = false;
let updateManualCheck = false;
let updaterPromise = null;
let promptedVersion = "";
let downloading = false;

const updatesEnabled = () => isPackaged && process.env.PA_UPDATE_DISABLED !== "1";

function showDialog(options) {
  const parent =
    mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible() ? mainWindow : null;
  try {
    return parent ? dialog.showMessageBox(parent, options) : dialog.showMessageBox(options);
  } catch (error) {
    log(`更新对话框失败：${error?.message ?? error}`);
    return Promise.resolve({ response: 1 });
  }
}

function updaterLogger() {
  const write = (level) => (message) => log(`[updater/${level}] ${message}`);
  return { info: write("info"), warn: write("warn"), error: write("error"), debug: write("debug") };
}

/** 懒加载并按需接线；返回同一实例（事件监听只注册一次）。 */
function setupAutoUpdater() {
  if (updaterPromise) return updaterPromise;
  // electron-updater 是 CJS。用 createRequire 而不是 `await import()`：Electron
  // 的 ESM 加载器对 CJS 依赖链接不稳定，createRequire 走稳定的 CJS 通路。
  updaterPromise = Promise.resolve()
    .then(() => {
      const require = createRequire(import.meta.url);
      const module = require("electron-updater");
      const autoUpdater = module.autoUpdater ?? module.default?.autoUpdater;
      if (!autoUpdater) throw new Error("electron-updater 未导出 autoUpdater");
      autoUpdater.autoDownload = false;
      autoUpdater.autoInstallOnAppQuit = true;
      autoUpdater.allowPrerelease = String(app.getVersion()).includes("-");
      try {
        autoUpdater.logger = updaterLogger();
      } catch {
        // 自定义 logger 不被接受时退回默认（仍会转发到控制台）。
      }
      log(
        `自动更新已启用：version=${app.getVersion()} ` +
          `allowPrerelease=${autoUpdater.allowPrerelease}`,
      );

      autoUpdater.on("checking-for-update", () => log("更新检查：开始"));
      autoUpdater.on("update-not-available", () => {
        log("更新检查：已是最新版本");
        if (updateManualCheck) {
          updateManualCheck = false;
          showDialog({
            type: "info",
            title: "检查更新",
            message: `已是最新版本（v${app.getVersion()}）`,
            buttons: ["好"],
          });
        }
      });
      autoUpdater.on("update-available", (info) => {
        const version = String(info?.version ?? "?");
        log(`更新可用：v${version}`);
        if (promptedVersion === version || downloading) return;
        promptedVersion = version;
        updateManualCheck = false;
        if (Notification.isSupported()) {
          try {
            new Notification({
              title: "Personal Agent 有可用更新",
              body: `发现 v${version}，点击托盘「检查更新」下载。`,
            }).show();
          } catch (error) {
            log(`更新通知失败：${error?.message ?? error}`);
          }
        }
        showDialog({
          type: "info",
          title: "发现新版本",
          message: `发现 v${version}，是否下载？`,
          detail: "下载完成后会询问是否重启安装。",
          buttons: ["下载", "稍后"],
          defaultId: 0,
          cancelId: 1,
          noLink: true,
        })
          .then(({ response }) => {
            if (response !== 0) {
              log(`用户暂缓下载 v${version}`);
              return;
            }
            downloading = true;
            log(`开始下载 v${version}`);
            return autoUpdater.downloadUpdate().catch((error) => {
              downloading = false;
              log(`下载更新失败：${error?.message ?? error}`);
            });
          })
          .catch((error) => log(`更新对话框异常：${error?.message ?? error}`));
      });
      let lastPercent = -1;
      autoUpdater.on("download-progress", (progress) => {
        const percent = Math.floor(Number(progress?.percent ?? 0));
        if (percent >= lastPercent + 10 || percent === 100) {
          lastPercent = percent;
          log(
            `下载进度 ${percent}%（${progress?.transferred ?? "?"}/` +
              `${progress?.total ?? "?"} bytes）`,
          );
        }
      });
      autoUpdater.on("update-downloaded", (info) => {
        downloading = false;
        const version = String(info?.version ?? "?");
        log(`更新已下载：v${version}，等待用户确认重启`);
        showDialog({
          type: "info",
          title: "更新已就绪",
          message: `v${version} 已下载完成，重启后安装。`,
          buttons: ["重启安装", "稍后"],
          defaultId: 0,
          cancelId: 1,
          noLink: true,
        })
          .then(({ response }) => {
            if (response !== 0) {
              log("用户选择稍后安装（退出时自动安装）");
              return;
            }
            log("用户选择重启安装");
            quitting = true;
            autoUpdater.quitAndInstall(true, true);
          })
          .catch((error) => log(`更新安装对话框异常：${error?.message ?? error}`));
      });
      autoUpdater.on("error", (error) => {
        downloading = false;
        const manual = updateManualCheck;
        updateManualCheck = false;
        // 允许下一次（用户触发的）检查再次询问同一版本；自动检查不弹窗。
        promptedVersion = "";
        log(`更新失败：${error?.message ?? error}`);
        if (manual) {
          showDialog({
            type: "warning",
            title: "检查更新失败",
            message: "无法检查更新，详情见 shell.log。",
            detail: String(error?.message ?? error),
            buttons: ["好"],
          });
        }
      });
      return autoUpdater;
    })
    .catch((error) => {
      // 打包缺依赖/缺 app-update.yml：记录后放弃，不反复重试。
      updaterPromise = null;
      log(`无法加载 electron-updater：${error?.message ?? error}`);
      return null;
    });
  return updaterPromise;
}

async function checkForUpdates(manual = false) {
  if (!updatesEnabled()) {
    const reason = isPackaged ? "PA_UPDATE_DISABLED=1" : "开发态未打包";
    log(`跳过更新检查（${reason}）`);
    if (manual) {
      showDialog({
        type: "info",
        title: "检查更新",
        message: "当前运行的是开发态，自动更新仅在安装版可用。",
        buttons: ["好"],
      });
    }
    return;
  }
  if (updateChecking) return;
  updateChecking = true;
  updateManualCheck = manual;
  try {
    const autoUpdater = await setupAutoUpdater();
    if (!autoUpdater) return;
    await autoUpdater.checkForUpdates();
  } catch (error) {
    log(`更新检查失败：${error?.message ?? error}`);
    const manual = updateManualCheck;
    updateManualCheck = false;
    promptedVersion = "";
    if (manual) {
      showDialog({
        type: "warning",
        title: "检查更新失败",
        message: "无法检查更新，详情见 shell.log。",
        detail: String(error?.message ?? error),
        buttons: ["好"],
      });
    }
  } finally {
    updateChecking = false;
  }
}

/** ready 后延迟首检，之后每 6 小时一次；定时器不阻止退出。 */
function startUpdateSchedule() {
  if (!updatesEnabled()) {
    log("自动更新未启用（开发态或 PA_UPDATE_DISABLED=1）");
    return;
  }
  clearInterval(updateTimer);
  const first = setTimeout(() => {
    checkForUpdates(false);
    updateTimer = setInterval(() => checkForUpdates(false), UPDATE_INTERVAL_MS);
  }, UPDATE_INITIAL_DELAY_MS);
  first.unref?.();
  updateTimer = first;
}

function stopUpdateSchedule() {
  clearInterval(updateTimer);
  clearTimeout(updateTimer);
  updateTimer = null;
}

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