// 打包态工作区路径选择：默认「文档/Personal Agent」，失败才退到数据目录的
// workspace 子目录；绝不回退到整个用户目录（home/USERPROFILE）。
//
// 本模块不依赖 Electron、不做 I/O：目录创建由调用方以 ensureDir 注入，
// 以便用 node:test 覆盖成功 / 失败分支而不写真实用户目录。

import path from "node:path";

/** 覆盖打包态工作区的环境变量（Windows 桌面壳读取）。 */
export const WORKSPACE_ENV = "PERSONAL_AGENT_WORKSPACE";
/** 默认工作区目录名（位于系统「文档」目录下）。 */
export const DEFAULT_WORKSPACE_NAME = "Personal Agent";
/** 默认目录创建失败时的数据目录子目录名。 */
export const FALLBACK_WORKSPACE_NAME = "workspace";

/** 默认工作区：`<documents>/Personal Agent`。 */
export function defaultWorkspaceDir(documentsDir) {
  return path.join(documentsDir, DEFAULT_WORKSPACE_NAME);
}

/** 备用工作区：`<data_dir>/workspace`。 */
export function fallbackWorkspaceDir(dataDir) {
  return path.join(dataDir, FALLBACK_WORKSPACE_NAME);
}

/** 把错误转成可写进日志的一行文本；不抛异常。 */
function errorText(error) {
  return error instanceof Error ? error.message : String(error);
}

/**
 * 纯路径选择（不触盘、不抛异常）。
 *
 * 入参：
 *   override     `PERSONAL_AGENT_WORKSPACE` 的原始值；
 *   defaultPath  `documents/Personal Agent`；
 *   fallbackPath `<data_dir>/workspace`；
 *   defaultReady 默认目录是否已创建成功。
 *
 * 返回 `{ path, source, fallback }`；`source` 只用于日志，不写进报告。
 */
export function chooseWorkspacePath({
  override,
  defaultPath,
  fallbackPath,
  defaultReady,
}) {
  const explicit = (override ?? "").trim();
  if (explicit) {
    return {
      path: path.resolve(path.normalize(explicit)),
      source: WORKSPACE_ENV,
      fallback: false,
    };
  }
  if (defaultReady) {
    return { path: defaultPath, source: "packaged default", fallback: false };
  }
  return { path: fallbackPath, source: "packaged default", fallback: true };
}

/**
 * 创建并确定打包态工作区目录。
 *
 * 规则：
 * - `PERSONAL_AGENT_WORKSPACE` 显式设置时以它为准；创建失败只记日志，不替换；
 * - 否则先创建默认目录；失败则创建 `<data_dir>/workspace` 并记日志；
 * - 备用目录也创建失败时仍返回该路径（守护进程照常启动并自行报错），
 *   但绝不返回 home / USERPROFILE。
 *
 * 入参：override / defaultPath / fallbackPath / ensureDir（可抛错）/ log。
 * 返回 `{ path, source, fallback, error }`。
 */
export function prepareWorkspace({
  override,
  defaultPath,
  fallbackPath,
  ensureDir,
  log = () => {},
}) {
  const explicit = (override ?? "").trim();
  if (explicit) {
    const chosen = chooseWorkspacePath({
      override: explicit,
      defaultPath,
      fallbackPath,
      defaultReady: false,
    });
    try {
      ensureDir(chosen.path);
    } catch (error) {
      log(
        `创建 ${WORKSPACE_ENV} 工作区失败（${chosen.path}）：${errorText(error)}；` +
          "仍使用该路径。",
      );
      return { ...chosen, error: errorText(error) };
    }
    return { ...chosen, error: null };
  }

  let defaultError = null;
  try {
    ensureDir(defaultPath);
  } catch (error) {
    defaultError = error;
    log(`创建默认工作区失败（${defaultPath}）：${errorText(error)}`);
  }

  const chosen = chooseWorkspacePath({
    override: "",
    defaultPath,
    fallbackPath,
    defaultReady: defaultError === null,
  });
  if (!chosen.fallback) {
    return { ...chosen, error: null };
  }

  try {
    ensureDir(fallbackPath);
    log(`改用数据目录工作区：${fallbackPath}`);
    return { ...chosen, error: errorText(defaultError) };
  } catch (fallbackError) {
    log(
      `创建备用工作区失败（${fallbackPath}）：${errorText(fallbackError)}；` +
        "守护进程仍以该路径启动。",
    );
    return { ...chosen, error: errorText(fallbackError) };
  }
}
