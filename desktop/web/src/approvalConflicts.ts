// C2：日历冲突提示的预览形状与校验（从 protocol.ts 拆出以控制单文件行数）。

/** 日历冲突提示里的单个重叠日程（标题与时间已打码）。 */
export interface ApprovalPreviewConflict {
  title: string;
  start: string;
  end: string;
  allDay: boolean;
  source: string;
}

/** 预览里的日程冲突摘要。 */
export interface ApprovalPreviewConflicts {
  count: number;
  events: ApprovalPreviewConflict[];
  note?: string;
  /** A2：重复规则截断时提示只检查了部分时间（count 为 0 也显示该说明）。 */
  truncated?: boolean;
}

/** 校验预览里的冲突摘要；形状不对返回 undefined。 */
export function parsePreviewConflicts(value: unknown): ApprovalPreviewConflicts | undefined {
  if (typeof value !== "object" || value === null) return undefined;
  const raw = value as Record<string, unknown>;
  if (!Array.isArray(raw.events)) return undefined;
  const events: ApprovalPreviewConflict[] = [];
  for (const entry of raw.events) {
    if (typeof entry !== "object" || entry === null) return undefined;
    const item = entry as Record<string, unknown>;
    if (typeof item.title !== "string" || typeof item.start !== "string") {
      return undefined;
    }
    events.push({
      title: item.title,
      start: item.start,
      end: typeof item.end === "string" ? item.end : "",
      allDay: item.allDay === true,
      source: typeof item.source === "string" ? item.source : "",
    });
  }
  const count =
    typeof raw.count === "number" && Number.isFinite(raw.count) ? raw.count : events.length;
  const note = typeof raw.note === "string" && raw.note ? raw.note : undefined;
  const result: ApprovalPreviewConflicts =
    note === undefined ? { count, events } : { count, events, note };
  if (raw.truncated === true) result.truncated = true;
  return result;
}

/** 把线上 JSON 的 conflicts 挂到预览上；存在但形状不对返回 undefined。 */
export function applyPreviewConflicts<T extends { conflicts?: ApprovalPreviewConflicts }>(
  preview: T,
  raw: Record<string, unknown>,
): T | undefined {
  if (raw.conflicts === undefined) return preview;
  const conflicts = parsePreviewConflicts(raw.conflicts);
  if (!conflicts) return undefined;
  preview.conflicts = conflicts;
  return preview;
}
