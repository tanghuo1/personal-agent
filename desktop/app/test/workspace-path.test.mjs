import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import {
  chooseWorkspacePath,
  DEFAULT_WORKSPACE_NAME,
  defaultWorkspaceDir,
  FALLBACK_WORKSPACE_NAME,
  fallbackWorkspaceDir,
  prepareWorkspace,
  WORKSPACE_ENV,
} from "../workspace-path.mjs";

// 所有用例只注入假的 ensureDir，不写真实用户目录。

test("默认工作区位于「文档」下的 Personal Agent", () => {
  const documents = path.join(path.sep, "tmp", "Documents");
  const expected = path.join(documents, DEFAULT_WORKSPACE_NAME);
  assert.equal(defaultWorkspaceDir(documents), expected);
  assert.equal(defaultWorkspaceDir(documents), path.join(documents, "Personal Agent"));
});

test("备用工作区位于数据目录的 workspace 子目录", () => {
  const dataDir = path.join(path.sep, "tmp", "data");
  assert.equal(
    fallbackWorkspaceDir(dataDir),
    path.join(dataDir, FALLBACK_WORKSPACE_NAME),
  );
});

test("纯选择：显式覆盖优先且解析为绝对路径", () => {
  const chosen = chooseWorkspacePath({
    override: "custom-workspace",
    defaultPath: path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME),
    fallbackPath: path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME),
    defaultReady: true,
  });
  assert.equal(chosen.path, path.resolve("custom-workspace"));
  assert.equal(chosen.source, WORKSPACE_ENV);
  assert.equal(chosen.fallback, false);
});

test("纯选择：默认就绪用默认，否则用备用", () => {
  const defaultPath = path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME);
  const fallbackPath = path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME);
  const ready = chooseWorkspacePath({
    override: "",
    defaultPath,
    fallbackPath,
    defaultReady: true,
  });
  assert.equal(ready.path, defaultPath);
  assert.equal(ready.fallback, false);

  const failed = chooseWorkspacePath({
    override: "  ",
    defaultPath,
    fallbackPath,
    defaultReady: false,
  });
  assert.equal(failed.path, fallbackPath);
  assert.equal(failed.fallback, true);
});

test("默认目录创建成功时使用默认目录", () => {
  const created = [];
  const logs = [];
  const result = prepareWorkspace({
    override: "",
    defaultPath: path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME),
    fallbackPath: path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME),
    ensureDir: (directory) => created.push(directory),
    log: (line) => logs.push(line),
  });
  assert.deepEqual(created, [result.path]);
  assert.equal(result.path, path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME));
  assert.equal(result.source, "packaged default");
  assert.equal(result.fallback, false);
  assert.equal(result.error, null);
  assert.deepEqual(logs, []);
});

test("默认目录创建失败：记录原因并退到数据目录工作区", () => {
  const defaultPath = path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME);
  const fallbackPath = path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME);
  const logs = [];
  const failure = new Error("EACCES: permission denied");
  const created = [];
  const result = prepareWorkspace({
    override: "",
    defaultPath,
    fallbackPath,
    ensureDir: (directory) => {
      created.push(directory);
      if (directory === defaultPath) throw failure;
    },
    log: (line) => logs.push(line),
  });

  assert.deepEqual(created, [defaultPath, fallbackPath]);
  assert.equal(result.path, fallbackPath);
  assert.equal(result.fallback, true);
  assert.match(result.error, /EACCES/);
  assert.match(logs[0], /创建默认工作区失败/);
  assert.match(logs[0], /EACCES/);
  assert.match(logs[1], /改用数据目录工作区/);
});

test("默认与备用都失败：仍用数据目录工作区，不回退到 home", () => {
  const defaultPath = path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME);
  const fallbackPath = path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME);
  const logs = [];
  const result = prepareWorkspace({
    override: "",
    defaultPath,
    fallbackPath,
    ensureDir: () => {
      throw new Error("disk full");
    },
    log: (line) => logs.push(line),
  });

  assert.equal(result.path, fallbackPath);
  assert.equal(result.fallback, true);
  assert.match(result.error, /disk full/);
  assert.match(logs[0], /创建默认工作区失败/);
  assert.match(logs[1], /创建备用工作区失败/);
  assert.ok(logs.some((line) => /守护进程仍以该路径启动/.test(line)));
  assert.ok(!logs.some((line) => /\bUSERPROFILE\b|home directory/i.test(line)));
});

test("显式覆盖创建失败：保留用户路径并记录日志，不替换为备用目录", () => {
  const override = path.join(path.sep, "tmp", "user-picked");
  const logs = [];
  const result = prepareWorkspace({
    override,
    defaultPath: path.join(path.sep, "tmp", "Documents", DEFAULT_WORKSPACE_NAME),
    fallbackPath: path.join(path.sep, "tmp", "data", FALLBACK_WORKSPACE_NAME),
    ensureDir: () => {
      throw new Error("EACCES: read only");
    },
    log: (line) => logs.push(line),
  });

  assert.equal(result.path, path.resolve(override));
  assert.equal(result.source, WORKSPACE_ENV);
  assert.equal(result.fallback, false);
  assert.match(result.error, /read only/);
  assert.match(logs[0], new RegExp(WORKSPACE_ENV));
  assert.match(logs[0], /仍使用该路径/);
});
