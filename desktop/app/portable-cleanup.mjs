// Portable 版临时解压目录清理。
//
// electron-builder 的 portable 目标每次启动会把应用解压到 os.tmpdir() 下以
// unpackDirName 为前缀的目录；异常退出时这些目录会累积。启动时扫描 tmpDir 的
// 直接子目录，只保留当前正在运行的那一份，删除其余同前缀旧目录。
//
// 安全约束：
// - 只处理 tmpDir 的直接子目录，不递归扫描别的层级；
// - 当前运行目录（含其祖先目录）绝不删除；
// - minAgeMs 内新建的目录跳过（可能另一个实例正在使用）；
// - 删除失败只记录并继续，函数整体永不 throw，不能影响应用启动。

import fsDefault from "node:fs";
import path from "node:path";

export const DEFAULT_MARKER_PREFIX = "PersonalAgent-Portable";
export const DEFAULT_MIN_AGE_MS = 60_000;

function normalizePath(value) {
  if (typeof value !== "string" || value.trim() === "") return "";
  try {
    return path.resolve(value);
  } catch {
    return "";
  }
}

function samePath(left, right) {
  const a = normalizePath(left);
  const b = normalizePath(right);
  if (!a || !b) return false;
  return process.platform === "win32"
    ? a.toLowerCase() === b.toLowerCase()
    : a === b;
}

/** child 是否严格位于 parent 之下（不包含 child === parent）。 */
function isInside(parent, child) {
  const root = normalizePath(parent);
  const target = normalizePath(child);
  if (!root || !target) return false;
  const relative = path.relative(root, target);
  if (relative === "" || path.isAbsolute(relative)) return false;
  return relative !== ".." && !relative.startsWith(`..${path.sep}`);
}

/** 当前 exe 是否位于 tmpDir 下（决定是否值得执行 portable 清理）。 */
export function isRunningFromPortableTemp(execPath, tmpDir) {
  try {
    return isInside(tmpDir, execPath);
  } catch {
    return false;
  }
}

/**
 * 当前 exe 所在的 tmpDir 直接子目录（portable 的解压目录）。
 * exe 必须在某个子目录内；直接放在 tmpDir 下或不在 tmpDir 下时返回 null。
 */
export function portableTempDirFor(execPath, tmpDir) {
  try {
    if (!isRunningFromPortableTemp(execPath, tmpDir)) return null;
    const root = normalizePath(tmpDir);
    const relative = path.relative(root, normalizePath(execPath));
    const parts = relative.split(path.sep).filter(Boolean);
    if (parts.length < 2) return null;
    const candidate = path.join(root, parts[0]);
    return isInside(root, candidate) ? candidate : null;
  } catch {
    return null;
  }
}

function emptyResult() {
  return { removed: [], skipped: [], failed: [] };
}

/**
 * 删除 tmpDir 下同前缀的旧 portable 解压目录。
 *
 * @param {object} options
 * @param {string} options.tmpDir 扫描根目录（通常是 os.tmpdir()）
 * @param {string} options.currentDir 当前正在使用的解压目录；必须位于 tmpDir 下
 * @param {string} [options.markerPrefix] 目录名前缀
 * @param {number} [options.minAgeMs] 新建目录保护期，默认 60s
 * @param {number} [options.now] 当前时间（测试注入）
 * @param {object} [options.fs] fs 实现（测试注入 EPERM 等）
 * @param {(line: string) => void} [options.log] 日志回调
 * @returns {{removed: string[], skipped: string[], failed: Array<{path: string, code: string}>}}
 */
export function cleanupPortableDirs({
  tmpDir,
  currentDir,
  markerPrefix = DEFAULT_MARKER_PREFIX,
  minAgeMs = DEFAULT_MIN_AGE_MS,
  now = Date.now(),
  fs = fsDefault,
  log = () => {},
} = {}) {
  const result = emptyResult();
  const logger = typeof log === "function" ? log : () => {};
  try {
    const root = normalizePath(tmpDir);
    if (!root) return result;
    // 没有可信的 currentDir 时宁可不删，避免误删正在使用的那一份。
    if (!isInside(root, currentDir)) {
      logger(`Portable 清理跳过：currentDir 不在 tmpDir 下（${String(currentDir ?? "")}）`);
      return result;
    }
    const marker = String(markerPrefix || DEFAULT_MARKER_PREFIX);
    const grace = Number.isFinite(minAgeMs)
      ? Math.max(0, minAgeMs)
      : DEFAULT_MIN_AGE_MS;
    const timestamp = Number.isFinite(now) ? now : Date.now();

    let entries;
    try {
      entries = fs.readdirSync(root, { withFileTypes: true });
    } catch (error) {
      logger(`Portable 清理跳过（无法读取 ${root}）：${error?.message ?? error}`);
      return result;
    }

    for (const entry of entries) {
      try {
        const name = typeof entry === "string" ? entry : entry?.name;
        if (typeof name !== "string" || !name.startsWith(marker)) continue;
        const childPath = path.join(root, name);
        // 只处理 tmpDir 的直接子目录（readdir 本身已保证，这里再防御一次）。
        if (!samePath(path.dirname(childPath), root)) continue;

        let isDirectory;
        if (entry && typeof entry.isDirectory === "function") {
          isDirectory = entry.isDirectory();
        } else {
          isDirectory = fs.statSync(childPath).isDirectory();
        }
        if (!isDirectory) continue;

        // 当前运行目录及其祖先目录一律不动。
        if (samePath(childPath, currentDir) || isInside(childPath, currentDir)) {
          continue;
        }

        let stat;
        try {
          stat = fs.statSync(childPath);
        } catch (error) {
          result.skipped.push(childPath);
          logger(`跳过无法读取状态的临时目录 ${childPath}：${error?.message ?? error}`);
          continue;
        }
        const mtime = Number(stat?.mtimeMs);
        if (!Number.isFinite(mtime) || timestamp - mtime < grace) {
          // 可能是另一个刚启动的实例正在使用它。
          result.skipped.push(childPath);
          continue;
        }

        try {
          fs.rmSync(childPath, {
            recursive: true,
            force: true,
            maxRetries: 2,
            retryDelay: 100,
          });
          result.removed.push(childPath);
        } catch (error) {
          const code = error?.code || "UNKNOWN";
          result.failed.push({ path: childPath, code });
          logger(
            `无法删除旧的 Portable 临时目录 ${childPath}（${code}）：` +
              `${error?.message ?? error}`,
          );
        }
      } catch (error) {
        const pathText = typeof entry === "string" ? entry : entry?.name;
        result.failed.push({
          path: String(pathText ?? "?"),
          code: error?.code || "UNKNOWN",
        });
        logger(`Portable 清理条目失败（已忽略）：${error?.message ?? error}`);
      }
    }
  } catch (error) {
    // 整体兜底：清理失败绝不影响应用启动。
    logger(`Portable 清理失败（已忽略）：${error?.message ?? error}`);
  }
  return result;
}

/**
 * 仅在当前 exe 从 tmpDir 下的 portable 解压目录运行时执行清理。
 * 非 portable 运行（开发态、安装版）直接返回 ran=false，不碰文件系统。
 */
export function cleanupPortableTempIfNeeded({
  execPath,
  tmpDir,
  markerPrefix,
  minAgeMs,
  now,
  fs,
  log,
} = {}) {
  try {
    if (!isRunningFromPortableTemp(execPath, tmpDir)) {
      return { ran: false, ...emptyResult() };
    }
    const currentDir = portableTempDirFor(execPath, tmpDir);
    if (!currentDir) return { ran: false, ...emptyResult() };
    const result = cleanupPortableDirs({
      tmpDir,
      currentDir,
      markerPrefix,
      minAgeMs,
      now,
      fs,
      log,
    });
    return { ran: true, ...result };
  } catch (error) {
    try {
      log?.(`Portable 清理失败（已忽略）：${error?.message ?? error}`);
    } catch {
      // 日志失败也不能影响启动。
    }
    return { ran: false, ...emptyResult() };
  }
}