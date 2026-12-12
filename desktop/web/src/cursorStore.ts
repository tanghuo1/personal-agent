// 每会话事件游标的 localStorage 持久化。
//
// 这里只存不含秘密的 seq 数字（连接 token/端口仍由桌面壳注入，不走 localStorage）。
// 页面刷新后，ws 客户端用持久化值作为 hello/subscribe 的 lastSeq，避免从 0
// 重放整条事件流。存储不可用（隐私模式、配额满）时静默退化为内存游标。

const CURSOR_PREFIX = "pa:event-cursor:v1";

function storage(): Storage | undefined {
  try {
    return typeof window === "undefined" ? undefined : window.localStorage;
  } catch {
    return undefined;
  }
}

/** 同一 daemon（ws 地址）+ 会话 的键；不含 token。 */
export function cursorStorageKey(daemonKey: string, sessionId: string): string {
  return `${CURSOR_PREFIX}:${encodeURIComponent(daemonKey)}:${encodeURIComponent(sessionId)}`;
}

/** 读取某个会话已持久化的游标；坏数据/未设置返回 undefined。 */
export function loadCursor(daemonKey: string, sessionId: string): number | undefined {
  const store = storage();
  if (!store) return undefined;
  try {
    const raw = store.getItem(cursorStorageKey(daemonKey, sessionId));
    if (raw === null || raw === "") return undefined;
    const value = Number(raw);
    return Number.isInteger(value) && value >= 0 ? value : undefined;
  } catch {
    return undefined;
  }
}

/** 持久化游标；失败只影响刷新后的续传，不影响当前页面。 */
export function saveCursor(daemonKey: string, sessionId: string, seq: number): void {
  if (!Number.isInteger(seq) || seq < 0) return;
  const store = storage();
  if (!store) return;
  try {
    store.setItem(cursorStorageKey(daemonKey, sessionId), String(seq));
  } catch {
    // 忽略：本页仍使用内存里的 seqRef。
  }
}

/** 清除某个会话的持久化游标（会话被重置/删除时使用）。 */
export function clearCursor(daemonKey: string, sessionId: string): void {
  const store = storage();
  if (!store) return;
  try {
    store.removeItem(cursorStorageKey(daemonKey, sessionId));
  } catch {
    // 忽略。
  }
}
