// B6：daemon-client.mjs 离线单测（临时数据目录、假子进程、本地健康检查服务）。
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";

import { createDaemonClient } from "../daemon-client.mjs";

function makeTempDir(t, prefix = "pa-daemon-client-") {
  const dir = mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function makeFakeExecutable(t, name = "python.exe") {
  const file = path.join(makeTempDir(t), name);
  writeFileSync(file, "");
  return file;
}

const envOriginals = new WeakMap();

function withEnv(t, name, value) {
  let originals = envOriginals.get(t);
  if (!originals) {
    originals = new Map();
    envOriginals.set(t, originals);
  }
  if (!originals.has(name)) {
    const previous = process.env[name];
    originals.set(name, previous);
    t.after(() => {
      const original = originals.get(name);
      if (original === undefined) delete process.env[name];
      else process.env[name] = original;
    });
  }
  if (value === undefined) delete process.env[name];
  else process.env[name] = value;
}

function fakeApp(documents) {
  return {
    getPath: (name) => {
      if (name === "documents" || name === "home") return documents;
      throw new Error(`未预期的路径：${name}`);
    },
  };
}

class FakeChild extends EventEmitter {
  constructor(pid = null) {
    super();
    this.pid = pid;
    this.exitCode = null;
    this.stdout = new EventEmitter();
    this.stderr = new EventEmitter();
    this.killCalls = [];
  }

  kill(signal) {
    this.killCalls.push(signal);
  }
}

function makeClient(t, overrides = {}) {
  t.mock.method(console, "log", () => {});
  const dataDir = overrides.dataDir ?? makeTempDir(t);
  withEnv(t, "PERSONAL_AGENT_DATA_DIR", dataDir);
  const calls = { crash: [], failure: [], stopObserver: 0, cancel: 0 };
  const spawnCalls = [];
  const spawnSyncCalls = [];
  const spawnImpl =
    overrides.spawnImpl ??
    ((exe, args, options) => {
      const child = new FakeChild();
      spawnCalls.push({ exe, args, options, child });
      return child;
    });
  const spawnSyncImpl = (command, args, options) => {
    spawnSyncCalls.push({ command, args, options });
    return { status: 0 };
  };
  const cliRoot = overrides.cliRoot ?? makeTempDir(t);
  const client = createDaemonClient({
    app: overrides.app ?? fakeApp(overrides.documents ?? makeTempDir(t)),
    isPackaged: overrides.isPackaged ?? false,
    appRoot: overrides.appRoot ?? makeTempDir(t),
    repoRoot: overrides.repoRoot ?? makeTempDir(t),
    cliRoot,
    isQuitting: overrides.isQuitting ?? (() => false),
    cancelStableReset: () => {
      calls.cancel += 1;
    },
    stopNotificationObserver: () => {
      calls.stopObserver += 1;
    },
    showFailure: (message) => calls.failure.push(message),
    handleDaemonCrash: (verdict, detail) => calls.crash.push({ verdict, detail }),
    spawnImpl,
    spawnSyncImpl,
  });
  return { client, calls, spawnCalls, spawnSyncCalls, cliRoot, dataDir };
}

function startServer(t, handler) {
  const server = createServer(handler);
  t.after(
    () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(() => resolve());
      }),
  );
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      server.removeListener("error", reject);
      resolve({ port: server.address().port, server });
    });
  });
}

test("数据目录与连接文件：PERSONAL_AGENT_DATA_DIR 覆盖，readDaemonFiles 容忍缺失与非法值", (t) => {
  const { client, dataDir } = makeClient(t);
  assert.equal(client.DATA_DIR, path.resolve(dataDir));
  assert.equal(client.DAEMON_DIR, path.join(path.resolve(dataDir), "daemon"));
  assert.equal(client.LOG_FILE, path.join(path.resolve(dataDir), "shell.log"));
  assert.equal(
    client.NOTIFICATION_PREFS_FILE,
    path.join(path.resolve(dataDir), "notification-prefs.json"),
  );
  assert.equal(client.readDaemonFiles(), null);

  mkdirSync(client.DAEMON_DIR, { recursive: true });
  writeFileSync(path.join(client.DAEMON_DIR, "port"), "not-a-port");
  writeFileSync(path.join(client.DAEMON_DIR, "token"), "secret");
  assert.equal(client.readDaemonFiles(), null);

  writeFileSync(path.join(client.DAEMON_DIR, "port"), " 70000 ");
  assert.equal(client.readDaemonFiles(), null);

  writeFileSync(path.join(client.DAEMON_DIR, "port"), " 8765 \n");
  assert.deepEqual(client.readDaemonFiles(), { port: 8765, token: "secret" });

  writeFileSync(path.join(client.DAEMON_DIR, "token"), "   \n");
  assert.equal(client.readDaemonFiles(), null);
});

test("waitForDaemonFiles：daemon 已退出或超时返回 null，文件出现后返回连接", async (t) => {
  const { client } = makeClient(t);
  const started = Date.now();
  assert.equal(await client.waitForDaemonFiles(5000, () => true), null);
  assert.ok(Date.now() - started < 1000);
  assert.equal(await client.waitForDaemonFiles(40, () => false), null);

  mkdirSync(client.DAEMON_DIR, { recursive: true });
  setTimeout(() => {
    writeFileSync(path.join(client.DAEMON_DIR, "port"), "8765");
    writeFileSync(path.join(client.DAEMON_DIR, "token"), "tok");
  }, 80);
  assert.deepEqual(await client.waitForDaemonFiles(3000, () => false), {
    port: 8765,
    token: "tok",
  });
});

test("checkDaemonHealth：带鉴权头，覆盖 ok、HTTP 错误、非法 JSON 与 ok!==true", async (t) => {
  let mode = "ok";
  let seenToken = null;
  const { port } = await startServer(t, (req, res) => {
    seenToken = req.headers["x-pa-token"];
    if (mode === "ok") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end('{"ok":true,"version":"1.2.3"}');
    } else if (mode === "error") {
      res.writeHead(500, { "content-type": "application/json" });
      res.end('{"error":"boom"}');
    } else if (mode === "badjson") {
      res.writeHead(200);
      res.end("not json");
    } else {
      res.writeHead(200, { "content-type": "application/json" });
      res.end('{"ok":false}');
    }
  });
  const { client } = makeClient(t);

  const ok = await client.checkDaemonHealth({ port, token: "tok-1" });
  assert.equal(seenToken, "tok-1");
  assert.deepEqual(ok, { ok: true, payload: { ok: true, version: "1.2.3" } });

  mode = "error";
  assert.deepEqual(await client.checkDaemonHealth({ port, token: "tok-1" }), {
    ok: false,
    reason: "HTTP 500（boom）",
  });

  mode = "badjson";
  assert.deepEqual(await client.checkDaemonHealth({ port, token: "tok-1" }), {
    ok: false,
    reason: "响应不是合法 JSON",
  });

  mode = "notok";
  assert.deepEqual(await client.checkDaemonHealth({ port, token: "tok-1" }), {
    ok: false,
    reason: "健康检查返回 ok !== true",
  });
});

test("checkDaemonHealth：超时与连接失败都返回 ok:false 且不抛异常", async (t) => {
  const { port } = await startServer(t, () => {
    // 永不响应。
  });
  const { client } = makeClient(t);
  const timedOut = await client.checkDaemonHealth({ port, token: "tok-1" }, 60);
  assert.equal(timedOut.ok, false);
  assert.equal(timedOut.reason, "健康检查超时（60ms）");

  const probe = createServer();
  await new Promise((resolve) => probe.listen(0, "127.0.0.1", resolve));
  const deadPort = probe.address().port;
  await new Promise((resolve) => probe.close(resolve));
  const refused = await client.checkDaemonHealth({ port: deadPort, token: "tok-1" }, 2000);
  assert.equal(refused.ok, false);
  assert.match(refused.reason, /fetch failed|ECONNREFUSED|connect/i);
});

test("DaemonProcess.command：开发态支持 PERSONAL_AGENT_PYTHON 覆盖，打包态指向随包 exe", (t) => {
  const repoRoot = makeTempDir(t);
  const cliRoot = makeTempDir(t);
  const dev = makeClient(t, { repoRoot, cliRoot });
  withEnv(t, "PERSONAL_AGENT_PYTHON", undefined);
  const venvPython =
    process.platform === "win32"
      ? path.join(repoRoot, ".venv", "Scripts", "python.exe")
      : path.join(repoRoot, ".venv", "bin", "python");
  const devProc = new dev.client.DaemonProcess();
  assert.deepEqual(devProc.command(), {
    exe: venvPython,
    args: ["main.py", "serve"],
    cwd: cliRoot,
  });

  const customPython = path.join(makeTempDir(t), "python.exe");
  withEnv(t, "PERSONAL_AGENT_PYTHON", customPython);
  assert.equal(devProc.command().exe, customPython);

  const appRoot = makeTempDir(t);
  const packaged = makeClient(t, { isPackaged: true, appRoot });
  const packagedProc = new packaged.client.DaemonProcess();
  assert.deepEqual(packagedProc.command(), {
    exe: path.join(appRoot, "daemon", "personal-agent.exe"),
    args: ["serve"],
    cwd: path.join(appRoot, "daemon"),
  });
});

test("DaemonProcess.start：缺解释器抛错；正常启动传 DATA_DIR、工作区环境变量并记录日志", (t) => {
  const dev = makeClient(t);
  withEnv(t, "PERSONAL_AGENT_PYTHON", path.join(makeTempDir(t), "missing-python.exe"));
  const missing = new dev.client.DaemonProcess();
  assert.throws(() => missing.start(), /找不到 Python 解释器/);

  const packagedMissing = makeClient(t, {
    isPackaged: true,
    appRoot: path.join(makeTempDir(t), "empty-app"),
  });
  const packagedProc = new packagedMissing.client.DaemonProcess();
  assert.throws(() => packagedProc.start(), /打包内缺少守护进程/);

  const exeDir = makeTempDir(t);
  const fakePython = path.join(exeDir, "python.exe");
  writeFileSync(fakePython, "");
  const workspace = path.join(exeDir, "ws");
  const cliRoot = makeTempDir(t);
  const dev2 = makeClient(t, { cliRoot });
  withEnv(t, "PERSONAL_AGENT_PYTHON", fakePython);
  withEnv(t, "PERSONAL_AGENT_WORKSPACE", workspace);
  const proc = new dev2.client.DaemonProcess();
  proc.start();
  assert.equal(dev2.spawnCalls.length, 1);
  const call = dev2.spawnCalls[0];
  assert.equal(call.exe, fakePython);
  assert.deepEqual(call.args, ["main.py", "serve"]);
  assert.equal(call.options.cwd, cliRoot);
  assert.equal(call.options.windowsHide, true);
  assert.deepEqual(call.options.stdio, ["ignore", "pipe", "pipe"]);
  assert.equal(call.options.env.DATA_DIR, dev2.client.DATA_DIR);
  assert.equal(call.options.env.PERSONAL_AGENT_DATA_DIR, dev2.client.DATA_DIR);
  assert.equal(call.options.env.AGENT_WORKSPACE, path.resolve(workspace));

  // 打包态：config.json 声明全盘模式时 AGENT_WORKSPACE="*"。
  const appRoot = makeTempDir(t);
  mkdirSync(path.join(appRoot, "daemon"), { recursive: true });
  writeFileSync(path.join(appRoot, "daemon", "personal-agent.exe"), "");
  const packed = makeClient(t, { isPackaged: true, appRoot });
  withEnv(t, "PERSONAL_AGENT_WORKSPACE", undefined);
  writeFileSync(path.join(packed.dataDir, "config.json"), JSON.stringify({ workspace: "*" }));
  const packedProc = new packed.client.DaemonProcess();
  packedProc.start();
  assert.equal(packed.spawnCalls.length, 1);
  assert.equal(packed.spawnCalls[0].options.env.AGENT_WORKSPACE, "*");
});

test("DaemonProcess 退出处理：异常退出交 handleDaemonCrash，正常退出码 0 显示错误页", (t) => {
  withEnv(t, "PERSONAL_AGENT_PYTHON", makeFakeExecutable(t));
  const crashing = makeClient(t);
  const proc = new crashing.client.DaemonProcess();
  proc.start();
  const child = crashing.spawnCalls[0].child;
  child.exitCode = 1;
  child.emit("exit", 1, null);
  assert.equal(crashing.calls.crash.length, 1);
  assert.equal(crashing.calls.crash[0].verdict.kind, "unexpected");
  assert.equal(crashing.calls.stopObserver, 1);
  assert.equal(crashing.calls.cancel, 1);
  assert.equal(crashing.calls.failure.length, 0);

  const normal = makeClient(t);
  const proc2 = new normal.client.DaemonProcess();
  proc2.start();
  const child2 = normal.spawnCalls[0].child;
  child2.exitCode = 0;
  child2.emit("exit", 0, null);
  assert.equal(normal.calls.crash.length, 0);
  assert.equal(normal.calls.failure.length, 1);
  assert.match(normal.calls.failure[0], /守护进程已正常退出/);
  assert.equal(normal.calls.stopObserver, 1);
  child2.emit("exit", 0, null);
  assert.equal(normal.calls.failure.length, 1);
});

test("DaemonProcess.stopAndWait：已退出直接清空，运行中设置 stopping 并等待 exit", async (t) => {
  withEnv(t, "PERSONAL_AGENT_PYTHON", makeFakeExecutable(t));
  const exited = makeClient(t);
  const proc = new exited.client.DaemonProcess();
  proc.start();
  const child = exited.spawnCalls[0].child;
  child.exitCode = 0;
  await proc.stopAndWait(50);
  assert.equal(proc.child, null);

  const running = makeClient(t);
  const proc2 = new running.client.DaemonProcess();
  proc2.start();
  const child2 = running.spawnCalls[0].child;
  const stopping = proc2.stopAndWait(200);
  await Promise.resolve();
  assert.equal(proc2.stopping, true);
  child2.exitCode = 0;
  child2.emit("exit", 0, null);
  await stopping;
  assert.equal(proc2.child, null);

  if (process.platform === "win32") {
    const win = makeClient(t);
    const proc3 = new win.client.DaemonProcess();
    proc3.start();
    const child3 = win.spawnCalls[0].child;
    child3.pid = 4321;
    const pending = proc3.stopAndWait(200);
    await Promise.resolve();
    assert.equal(win.spawnSyncCalls.length, 1);
    assert.equal(win.spawnSyncCalls[0].command, "taskkill");
    assert.deepEqual(win.spawnSyncCalls[0].args, ["/pid", "4321", "/T"]);
    child3.exitCode = 0;
    child3.emit("exit", 0, null);
    await pending;
    assert.equal(proc3.child, null);
  }
});
