// 运维面板 API 共享的请求与取值辅助（从 ops.ts 拆出）。

import { httpOrigin, type ConnectionInfo } from "./protocol";

/** 请求结果：成功给 data，失败给中文 error；aborted 表示被后一次请求取代。 */
export interface Fetched<T> {
  data?: T;
  error?: string;
  aborted?: boolean;
  /** 命令类响应的附加元数据（如 /session new|switch 的目标会话 id）。 */
  sessionId?: string;
}

export function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function asString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

export function asStringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

export function pickNumber(row: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const n = asNumber(row[key]);
    if (n != null) return n;
  }
  return null;
}

export function failure(status: number, hint?: Record<number, string>): string {
  if (status === 401) return "令牌无效（401）";
  return hint?.[status] ?? `HTTP ${status}`;
}

/** 通用 JSON GET/POST：非 2xx 与网络错误都转成中文 error。 */
export async function request<T>(
  conn: ConnectionInfo,
  path: string,
  init: RequestInit,
  parse: (raw: unknown) => T,
  label: string,
  hints?: Record<number, string>,
): Promise<Fetched<T>> {
  try {
    const response = await fetch(`${httpOrigin(conn.wsUrl)}${path}`, {
      ...init,
      headers: { "X-PA-Token": conn.token, ...(init.headers ?? {}) },
    });
    if (!response.ok) {
      return { error: `${label}失败（${failure(response.status, hints)}）` };
    }
    let raw: unknown = {};
    try {
      raw = await response.json();
    } catch {
      // 空响应体（如 204）按空对象处理，由 parse 兜底。
    }
    return { data: parse(raw) };
  } catch (err) {
    if (init.signal?.aborted) return { aborted: true };
    const detail = err instanceof Error ? err.message : String(err);
    return { error: `${label}失败（${detail}）` };
  }
}

/** 与 request 相同，但把后端返回的 {"error": "..."} 详情带进错误文案。 */
export async function requestWithDetail<T>(
  conn: ConnectionInfo,
  path: string,
  init: RequestInit,
  parse: (raw: unknown) => T,
  label: string,
  meta?: (raw: unknown) => Partial<Fetched<T>>,
): Promise<Fetched<T>> {
  try {
    const response = await fetch(`${httpOrigin(conn.wsUrl)}${path}`, {
      ...init,
      headers: { "X-PA-Token": conn.token, ...(init.headers ?? {}) },
    });
    if (!response.ok) {
      let detail = "";
      try {
        const body = (await response.json()) as Record<string, unknown> | null;
        if (body && typeof body.error === "string") detail = body.error;
      } catch {
        // 非 JSON 错误体：退回状态码提示。
      }
      if (response.status === 401) return { error: `${label}失败（令牌无效（401））` };
      return { error: detail ? `${label}失败：${detail}` : `${label}失败（HTTP ${response.status}）` };
    }
    let raw: unknown = {};
    try {
      raw = await response.json();
    } catch {
      // 空响应体按空对象处理。
    }
    return { data: parse(raw), ...(meta ? meta(raw) : {}) };
  } catch (err) {
    if (init.signal?.aborted) return { aborted: true };
    const detail = err instanceof Error ? err.message : String(err);
    return { error: `${label}失败（${detail}）` };
  }
}
