// 预加载：只暴露连接信息，其余一概不给渲染进程。
// contextIsolation: true / nodeIntegration: false / sandbox: true（见 main.mjs）。
// sandbox 预加载里只有 ipcRenderer 可用：用同步 IPC 取主进程的 port/token。

const { contextBridge, ipcRenderer } = require("electron");

function getConnection() {
  const connection = ipcRenderer.sendSync("pa:get-connection");
  return connection ? { port: connection.port, token: connection.token } : null;
}

contextBridge.exposeInMainWorld("personalAgent", { getConnection });
