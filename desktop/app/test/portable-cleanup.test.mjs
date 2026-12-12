import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, test } from "node:test";
import {
  cleanupPortableDirs,
  cleanupPortableTempIfNeeded,
  DEFAULT_MARKER_PREFIX,
  isRunningFromPortableTemp,
  portableTempDirFor,
} from "../portable-cleanup.mjs";

const roots = [];

function makeRoot() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "pa-portable-cleanup-"));
  roots.push(root);
  return root;
}

function createDir(root, name, ageMs) {
  const dir = path.join(root, name);
  fs.mkdirSync(dir, { recursive: true });
  if (ageMs !== undefined) {
    const stamp = new Date(Date.now() - ageMs);
    fs.utimesSync(dir, stamp, stamp);
  }
  return dir;
}

afterEach(() => {
  while (roots.length > 0) {
    fs.rmSync(roots.pop(), { recursive: true, force: true });
  }
});

test("只删除同前缀旧目录：当前目录、不同前缀和非直接子目录都保留", () => {
  const root = makeRoot();
  const current = createDir(root, "PersonalAgent-Portable-current", 120_000);
  const oldA = createDir(root, "PersonalAgent-Portable-a", 120_000);
  const oldB = createDir(root, "PersonalAgent-Portable-b", 120_000);
  const oldC = createDir(root, "PersonalAgent-Portable-c", 120_000);
  const other = createDir(root, "AnotherApp-cache", 120_000);
  const nested = createDir(
    root,
    path.join("container", "PersonalAgent-Portable-nested"),
    120_000,
  );
  const now = Date.now();

  const result = cleanupPortableDirs({
    tmpDir: root,
    currentDir: current,
    now,
    minAgeMs: 60_000,
  });

  assert.equal(fs.existsSync(current), true, "当前目录不能删");
  assert.equal(fs.existsSync(oldA), false);
  assert.equal(fs.existsSync(oldB), false);
  assert.equal(fs.existsSync(oldC), false);
  assert.equal(fs.existsSync(other), true, "不同前缀不能碰");
  assert.equal(fs.existsSync(nested), true, "只处理 tmpDir 的直接子目录");
  assert.deepEqual(
    result.removed.map((item) => path.basename(item)).sort(),
    ["PersonalAgent-Portable-a", "PersonalAgent-Portable-b", "PersonalAgent-Portable-c"],
  );
});

test("minAgeMs 内的新目录跳过，旧目录照常删除", () => {
  const root = makeRoot();
  const current = createDir(root, "PersonalAgent-Portable-current", 120_000);
  const oldDir = createDir(root, "PersonalAgent-Portable-old", 120_000);
  const fresh = createDir(root, "PersonalAgent-Portable-fresh", 0);
  const now = Date.now();

  const result = cleanupPortableDirs({
    tmpDir: root,
    currentDir: current,
    now,
    minAgeMs: 60_000,
  });

  assert.equal(fs.existsSync(oldDir), false);
  assert.equal(fs.existsSync(fresh), true, "刚新建的目录可能在用，必须跳过");
  assert.equal(path.basename(result.skipped[0]), "PersonalAgent-Portable-fresh");
});

test("单目录删除抛 EPERM 时只记录，继续删其它目录且不抛异常", () => {
  const root = makeRoot();
  const current = createDir(root, "PersonalAgent-Portable-current", 120_000);
  const busy = createDir(root, "PersonalAgent-Portable-busy", 120_000);
  const removable = createDir(root, "PersonalAgent-Portable-ok", 120_000);
  const logs = [];
  const fakeFs = {
    readdirSync: (...args) => fs.readdirSync(...args),
    statSync: (...args) => fs.statSync(...args),
    rmSync: (target, options) => {
      if (path.resolve(target) === path.resolve(busy)) {
        const error = new Error("EPERM: operation not permitted");
        error.code = "EPERM";
        throw error;
      }
      return fs.rmSync(target, options);
    },
  };

  let result;
  assert.doesNotThrow(() => {
    result = cleanupPortableDirs({
      tmpDir: root,
      currentDir: current,
      now: Date.now(),
      minAgeMs: 60_000,
      fs: fakeFs,
      log: (line) => logs.push(line),
    });
  });

  assert.equal(fs.existsSync(busy), true, "删除失败的目录保留");
  assert.equal(fs.existsSync(removable), false, "失败后要继续处理其它目录");
  assert.deepEqual(result.failed.map((item) => item.code), ["EPERM"]);
  assert.equal(result.failed[0].path, busy);
  assert.ok(logs.some((line) => line.includes("EPERM")));
});

test("非 portable 运行（execPath 不在 tmpDir）不执行任何清理", () => {
  const root = makeRoot();
  const oldDir = createDir(root, "PersonalAgent-Portable-old", 120_000);
  const outside = path.resolve(os.tmpdir(), "..", "PersonalAgent.exe");
  let readdirCalls = 0;
  const fakeFs = {
    readdirSync: (...args) => {
      readdirCalls += 1;
      return fs.readdirSync(...args);
    },
    statSync: (...args) => fs.statSync(...args),
    rmSync: (...args) => fs.rmSync(...args),
  };

  assert.equal(isRunningFromPortableTemp(outside, root), false);
  const result = cleanupPortableTempIfNeeded({
    execPath: outside,
    tmpDir: root,
    now: Date.now(),
    minAgeMs: 60_000,
    fs: fakeFs,
  });

  assert.equal(result.ran, false);
  assert.equal(readdirCalls, 0, "非 portable 运行不应扫描目录");
  assert.equal(fs.existsSync(oldDir), true);
});

test("portable exe 位于 tmpDir 下时执行清理并保留当前目录", () => {
  const root = makeRoot();
  const current = createDir(root, "PersonalAgent-Portable-current", 120_000);
  const oldDir = createDir(root, "PersonalAgent-Portable-old", 120_000);
  const exe = path.join(current, "app", "Personal Agent.exe");
  fs.mkdirSync(path.dirname(exe), { recursive: true });
  fs.writeFileSync(exe, "");

  const result = cleanupPortableTempIfNeeded({
    execPath: exe,
    tmpDir: root,
    now: Date.now(),
    minAgeMs: 60_000,
  });

  assert.equal(result.ran, true);
  assert.equal(fs.existsSync(current), true);
  assert.equal(fs.existsSync(oldDir), false);
  assert.deepEqual(
    result.removed.map((item) => path.basename(item)),
    ["PersonalAgent-Portable-old"],
  );
});

test("从嵌套 exe 找到 tmpDir 下的顶层解压目录", () => {
  const root = makeRoot();
  const current = createDir(root, "PersonalAgent-Portable-current", 120_000);
  const exe = path.join(current, "app", "Personal Agent.exe");
  fs.mkdirSync(path.dirname(exe), { recursive: true });
  fs.writeFileSync(exe, "");

  assert.equal(isRunningFromPortableTemp(exe, root), true);
  assert.equal(portableTempDirFor(exe, root), current);
});

test("连续启动 3 次后，同一临时根目录下只剩当前一份", () => {
  const root = makeRoot();
  let previous = null;

  for (let round = 1; round <= 3; round += 1) {
    const current = createDir(root, `PersonalAgent-Portable-run${round}`, 0);
    const now = Date.now();
    if (previous) {
      const oldStamp = new Date(now - 120_000);
      fs.utimesSync(previous, oldStamp, oldStamp);
    }
    cleanupPortableDirs({
      tmpDir: root,
      currentDir: current,
      now,
      minAgeMs: 60_000,
    });
    if (previous) assert.equal(fs.existsSync(previous), false);
    assert.equal(fs.existsSync(current), true);
    previous = current;
  }

  const remaining = fs
    .readdirSync(root, { withFileTypes: true })
    .filter(
      (entry) =>
        entry.isDirectory() && entry.name.startsWith(DEFAULT_MARKER_PREFIX),
    )
    .map((entry) => entry.name);
  assert.deepEqual(remaining, ["PersonalAgent-Portable-run3"]);
});

test("tmpDir 不可读时整体不抛异常，返回空结果", () => {
  const root = makeRoot();
  const missing = path.join(root, "does-not-exist");
  let result;
  assert.doesNotThrow(() => {
    result = cleanupPortableDirs({
      tmpDir: missing,
      currentDir: path.join(missing, "current"),
      now: Date.now(),
      minAgeMs: 60_000,
    });
  });
  assert.deepEqual(result, { removed: [], skipped: [], failed: [] });
});