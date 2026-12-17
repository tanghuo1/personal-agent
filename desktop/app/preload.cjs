// 预加载：只暴露连接信息与系统通知设置/跳转订阅，其余一概不给渲染进程。
// contextIsolation: true / nodeIntegration: false / sandbox: true（见 main.mjs）。
// sandbox 预加载里只有 ipcRenderer 可用：用同步 IPC 取主进程的连接与通知设置。

const { contextBridge, ipcRenderer } = require("electron");

function getConnection() {
  const connection = ipcRenderer.sendSync("pa:get-connection");
  return connection ? { port: connection.port, token: connection.token } : null;
}

function getNotificationPrefs() {
  return ipcRenderer.sendSync("pa:get-notification-prefs");
}

function setNotificationPrefs(prefs) {
  return ipcRenderer.sendSync("pa:set-notification-prefs", prefs);
}

/** F1：点击系统通知后主进程发来跳转事件；返回取消订阅函数。 */
function onNotificationJump(callback) {
  if (typeof callback !== "function") return () => {};
  const listener = (_event, payload) => callback(payload);
  ipcRenderer.on("pa:notification-jump", listener);
  return () => ipcRenderer.removeListener("pa:notification-jump", listener);
}

contextBridge.exposeInMainWorld("personalAgent", {
  getConnection,
  getNotificationPrefs,
  setNotificationPrefs,
  onNotificationJump,
});
