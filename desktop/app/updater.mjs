// 自动更新（electron-updater，仅打包态）
//
// 仓库公开，检查更新不需要 token：electron-builder 的 publish 配置会写进
// resources/app-update.yml（provider=github owner=tanghuo1 repo=personal-agent），
// 壳直接读它。开发态没有 app-update.yml，也不该联网，故只在 app.isPackaged 且
// PA_UPDATE_DISABLED!=="1" 时懒加载 electron-updater。
//
// 策略：autoDownload=false（先问用户），autoInstallOnAppQuit=true（下载完等
// 下次正常退出时静默安装）。ready 后检查一次，之后每 6 小时一次；任何错误
// 只写 shell.log，不退出、不重试循环。

import { createRequire } from "node:module";
import process from "node:process";

/** 默认加载 electron-updater（CJS 通路，见 setupAutoUpdater 注释）。 */
function defaultLoadUpdater() {
  const require = createRequire(import.meta.url);
  const module = require("electron-updater");
  return module.autoUpdater ?? module.default?.autoUpdater;
}

export function createUpdater({
  app,
  dialog,
  Notification,
  isPackaged,
  log,
  getMainWindow,
  setQuitting,
  // 可选注入点（测试用），默认仍走 createRequire("electron-updater")。
  loadUpdater = defaultLoadUpdater,
}) {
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
    const mainWindow = getMainWindow();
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
    // electron-updater 是 CJS。默认用 createRequire 而不是 `await import()`：Electron
    // 的 ESM 加载器对 CJS 依赖链接不稳定，createRequire 走稳定的 CJS 通路。
    updaterPromise = Promise.resolve()
      .then(() => {
        const autoUpdater = loadUpdater();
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
              setQuitting();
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

  return { checkForUpdates, startUpdateSchedule, stopUpdateSchedule };
}
