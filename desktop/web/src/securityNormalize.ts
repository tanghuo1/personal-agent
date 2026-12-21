// C3 安全体检条目的类型与归一化（从 opsNormalize 拆出，保持单文件行数上限）。

import { asString } from "./opsShared";

export interface SecurityCheck {
  id: string;
  title: string;
  status: "ok" | "warn";
  summary: string;
  why: string;
  howToFix: string;
}

/** 未知状态按注意处理，缺 id 的条目丢弃，避免把异常静默标成正常。 */
export function normalizeSecurityChecks(raw: unknown): SecurityCheck[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const security: SecurityCheck[] = [];
  for (const entry of raw) {
    if (typeof entry !== "object" || entry === null) continue;
    const row = entry as Record<string, unknown>;
    const id = asString(row.id).trim();
    if (!id) continue;
    const status: "ok" | "warn" = row.status === "ok" ? "ok" : "warn";
    security.push({
      id,
      title: asString(row.title).trim() || id,
      status,
      summary: asString(row.summary),
      why: asString(row.why) || asString(row.reason),
      howToFix: asString(row.howToFix) || asString(row.how_to_fix) || asString(row.fix),
    });
  }
  return security;
}
