// 数据目录、日志与 port/token 发现；守护进程子进程管理。
//
// 数据目录：PERSONAL_AGENT_DATA_DIR 覆盖，否则 %APPDATA%\personal-agent。
// 子进程只认 DATA_DIR（agent.config），所以启动时把 DATA_DIR 设成同一路径；
// PERSONAL_AGENT_DATA_DIR 只是壳自身的便捷变量。

import { spawn, spawnSync } from "node:child_process";
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
} from "node:fs";
import path from "node:path";
import process from "node:process";
import {
  classifyExit,
  ExitKind,
} from "./daemon-restart-policy.mjs";
import {
  defaultWorkspaceDir,
  fallbackWorkspaceDir,
  prepareWorkspace,
} from "./workspace-path.mjs";

export function createDaemonClient({
  app,
  isPackaged,
  appRoot,
  repoRoot,
  cliRoot,
  isQuitting,
  cancelStableReset,
  stopNotificationObserver,
  showFailure,
  handleDaemonCrash,
  // 可选注入点（测试用），默认仍用真实子进程接口。
  spawnImpl = spawn,
  spawnSyncImpl = spawnSync,
}) {
  // -------------------------------------------------------------------------
  // 数据目录、日志与 port/token 发现
  // -------------------------------------------------------------------------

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

  // -------------------------------------------------------------------------
  // 守护进程子进程
  // -------------------------------------------------------------------------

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
        const exe = path.join(appRoot, "daemon", "personal-agent.exe");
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
          ? path.join(repoRoot, ".venv", "Scripts", "python.exe")
          : path.join(repoRoot, ".venv", "bin", "python");
      const python = process.env.PERSONAL_AGENT_PYTHON?.trim() || venvPython;
      return { exe: python, args: ["main.py", "serve"], cwd: cliRoot };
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
      this.child = spawnImpl(exe, args, {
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
          quitting: isQuitting(),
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
          quitting: isQuitting(),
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
      if (this.stopping || isQuitting() || this.reported) return;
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
        const result = spawnSyncImpl("taskkill", args, { windowsHide: true, stdio: "ignore" });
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

  return {
    DATA_DIR,
    DAEMON_DIR,
    LOG_FILE,
    NOTIFICATION_PREFS_FILE,
    log,
    delay,
    raceTimeout,
    HEALTH_CHECK_TIMEOUT_MS,
    checkDaemonHealth,
    readDaemonFiles,
    waitForDaemonFiles,
    DaemonProcess,
  };
}
