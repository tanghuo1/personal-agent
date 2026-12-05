// 守护进程异常退出的重启策略：纯函数 + 有界计数，不依赖 Electron。
//
// 分类只看退出状态与调用方的意图：
//   - quitting / stopping：应用正在退出或用户主动停止 → never restart；
//   - code === 0：正常退出 → never restart；
//   - 其它 code / signal / 未知状态：异常退出 → 允许自动重启。
//
// 自动重启最多 3 次，且只统计最近 5 分钟内发生的尝试；退避延迟为
// 1s / 2s / 4s（由连续失败次数决定）。滚动配额与健康状态分开维护：
//   - reset()       只重置连续失败/退避，短暂健康不会补回配额；
//   - markStable()  连续健康满 DEFAULT_STABLE_HEALTH_MS 后才清空配额。
// 否则崩溃循环靠几秒的健康连接就能无限续命。手动重试不经过本策略，
// 只有自动重启才 consume()。

export const ExitKind = Object.freeze({
  NORMAL: "normal",
  UNEXPECTED: "unexpected",
});

export const DEFAULT_RESTART_LIMIT = 3;
export const DEFAULT_RESTART_WINDOW_MS = 5 * 60 * 1000;
export const DEFAULT_RESTART_DELAYS_MS = Object.freeze([1000, 2000, 4000]);
// 连续健康满 60 秒才算稳定，允许清空 5 分钟滚动重启配额。
export const DEFAULT_STABLE_HEALTH_MS = 60 * 1000;

function normalizedCode(code) {
  return Number.isInteger(code) ? code : null;
}

function normalizedSignal(signal) {
  return typeof signal === "string" && signal.trim() !== "" ? signal : null;
}

function exitDetail(code, signal) {
  const parts = [];
  if (code !== null) parts.push(`码 ${code}`);
  if (signal !== null) parts.push(`信号 ${signal}`);
  return parts.length > 0 ? parts.join("，") : "未知退出状态";
}

/**
 * 判定一次守护进程退出是否需要自动重启。
 *
 * @param {{ code?: number|null, signal?: string|null, stopping?: boolean, quitting?: boolean }} [exit]
 * @returns {{ kind: string, autoRestart: boolean, silent: boolean, reason: string,
 *            detail: string, code: number|null, signal: string|null }}
 *   silent 表示应用正在退出/停止，调用方不必再展示错误页。
 */
export function classifyExit(exit = {}) {
  const code = normalizedCode(exit.code);
  const signal = normalizedSignal(exit.signal);
  const detail = exitDetail(code, signal);
  const stopping = Boolean(exit.stopping || exit.quitting);

  if (stopping) {
    return {
      kind: ExitKind.NORMAL,
      autoRestart: false,
      silent: true,
      reason: `已请求停止（${detail}）`,
      detail,
      code,
      signal,
    };
  }

  if (signal === null && code === 0) {
    return {
      kind: ExitKind.NORMAL,
      autoRestart: false,
      silent: false,
      reason: `正常退出（${detail}）`,
      detail,
      code,
      signal,
    };
  }

  return {
    kind: ExitKind.UNEXPECTED,
    autoRestart: true,
    silent: false,
    reason: `异常退出（${detail}）`,
    detail,
    code,
    signal,
  };
}

/**
 * 有界自动重启计数器。
 *
 * plan() 只预览下一次尝试，不占用次数；consume() 才真正记录一次自动重启。
 * 分开的好处：倒计时尚未执行就被用户手动重试取消时，这次没有发生过的
 * 尝试不会被计入 5 分钟窗口。
 *
 * 状态分成两份，互不覆盖：
 *   - attempts：5 分钟滚动窗口内的自动重启时间戳，只有 markStable() 能清空；
 *   - consecutiveFailures：连续自动重启失败次数，决定 1s→2s→4s 退避，
 *     reset()（短暂健康）与 markStable() 都会清零。
 */
export function createRestartPolicy(options = {}) {
  const maxAttempts = options.maxAttempts ?? DEFAULT_RESTART_LIMIT;
  const windowMs = options.windowMs ?? DEFAULT_RESTART_WINDOW_MS;
  const delaysMs = options.delaysMs ?? DEFAULT_RESTART_DELAYS_MS;

  if (!Number.isInteger(maxAttempts) || maxAttempts < 1) {
    throw new TypeError("maxAttempts must be a positive integer");
  }
  if (!Number.isFinite(windowMs) || windowMs <= 0) {
    throw new TypeError("windowMs must be a positive number");
  }
  if (!Array.isArray(delaysMs) || delaysMs.length === 0) {
    throw new TypeError("delaysMs must be a non-empty array");
  }
  for (const delay of delaysMs) {
    if (!Number.isFinite(delay) || delay < 0) {
      throw new TypeError("delaysMs entries must be non-negative numbers");
    }
  }

  let attempts = [];
  let consecutiveFailures = 0;

  function prune(at) {
    const cutoff = at - windowMs;
    attempts = attempts.filter((timestamp) => timestamp > cutoff);
  }

  return {
    /** 预览下一次尝试；不修改计数器。 */
    plan(at = Date.now()) {
      prune(at);
      const used = attempts.length;
      if (used >= maxAttempts) {
        return {
          allowed: false,
          attempt: used,
          maxAttempts,
          remaining: 0,
          delayMs: 0,
          windowMs,
        };
      }
      const attempt = used + 1;
      return {
        allowed: true,
        attempt,
        maxAttempts,
        remaining: maxAttempts - attempt,
        delayMs: delaysMs[Math.min(consecutiveFailures, delaysMs.length - 1)],
        windowMs,
      };
    },

    /** 记录一次真正发生的自动重启；达到上限时返回 false。 */
    consume(at = Date.now()) {
      prune(at);
      if (attempts.length >= maxAttempts) return false;
      attempts.push(at);
      consecutiveFailures += 1;
      return true;
    },

    /** 短暂健康：只清空连续失败/退避，滚动配额保持不变。 */
    reset() {
      consecutiveFailures = 0;
    },

    /** 连续健康满稳定窗口：清空滚动配额与退避。 */
    markStable() {
      attempts = [];
      consecutiveFailures = 0;
    },

    /** 当前窗口内的自动重启次数。 */
    count(at = Date.now()) {
      prune(at);
      return attempts.length;
    },
  };
}
