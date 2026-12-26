// 运维抽屉的类型、标签常量与纯工具函数（从 OpsDrawer.tsx 拆出）。

import type { CSSProperties } from "react";
import type { DiagnosticStatus, LogLevelFilter, MemoryPreferences, PreferencesPatch } from "./ops";

export type OpsTab =
  | "tasks"
  | "schedules"
  | "parked"
  | "actions"
  | "today"
  | "inbox"
  | "mail"
  | "mobile"
  | "calendar"
  | "watches"
  | "mcp"
  | "tools"
  | "memory"
  | "context"
  | "logs"
  | "diagnostics"
  | "settings";

export const TABS: { id: OpsTab; label: string }[] = [
  { id: "tasks", label: "任务" },
  { id: "schedules", label: "定时任务" },
  { id: "parked", label: "待批准" },
  { id: "actions", label: "操作记录" },
  { id: "today", label: "今日" },
  { id: "inbox", label: "收件箱" },
  { id: "mail", label: "邮箱" },
  { id: "mobile", label: "手机端" },
  { id: "calendar", label: "日历" },
  { id: "watches", label: "监控" },
  { id: "mcp", label: "MCP" },
  { id: "tools", label: "工具" },
  { id: "memory", label: "记忆" },
  { id: "context", label: "上下文" },
  { id: "logs", label: "日志" },
  { id: "diagnostics", label: "诊断" },
  { id: "settings", label: "设置" },
];

export const MAIL_PROVIDER_LABELS: Record<string, string> = {
  "163": "163 邮箱",
  "126": "126 邮箱",
  qq: "QQ 邮箱",
  gmail: "Gmail",
  outlook: "Outlook",
  other: "其他",
};

export const DIAGNOSTIC_STATUS_LABELS: Record<DiagnosticStatus, string> = {
  ok: "正常",
  warn: "警告",
  error: "错误",
};

export const SECURITY_STATUS_LABELS: Record<"ok" | "warn", string> = {
  ok: "正常",
  warn: "注意",
};

export const TASK_STATUS_LABELS: Record<string, string> = {
  queued: "排队",
  running: "运行中",
  ok: "完成",
  error: "失败",
};

export const ACTION_RESULT_LABELS: Record<string, string> = {
  ok: "成功",
  error: "失败",
  pending: "待发送",
  cancelled: "已撤回",
};

/** C1 待批准操作状态。 */
export const PARKED_STATUS_LABELS: Record<string, string> = {
  pending: "待批准",
  approved: "执行中",
  rejected: "已拒绝",
  expired: "已过期",
  executed: "已执行",
  failed: "执行失败",
};

export const PARKED_TRIGGER_LABELS: Record<string, string> = {
  timeout: "审批超时",
  guard: "污染守卫",
  draft: "助手起草",
};

export const RUN_STATUS_LABELS: Record<string, string> = {
  running: "运行中",
  done: "完成",
  paused_budget: "预算暂停",
  outcome_unknown: "结果未知",
  aborted: "已取消",
  error: "失败",
};

/** 「最近运行」里工具序列默认折叠的胶囊数；超出部分用 +N 展开。 */
export const RUN_TOOL_PILL_LIMIT = 6;

export const RUN_TOOL_PILL_STYLE: CSSProperties = {
  display: "inline-block",
  padding: "1px 7px",
  borderRadius: 999,
  border: "1px solid var(--border-muted)",
  color: "var(--muted)",
  fontSize: 11,
  lineHeight: 1.5,
};

export const RUN_TOOL_MORE_STYLE: CSSProperties = {
  padding: "0 7px",
  borderRadius: 999,
  fontSize: 11,
  lineHeight: 1.5,
};

export const RUN_TOOLS_ROW_STYLE: CSSProperties = {
  display: "flex",
  flexWrap: "wrap",
  alignItems: "center",
  gap: 4,
  marginTop: 4,
};

export const MCP_STATUS_LABELS: Record<string, string> = {
  online: "在线",
  offline: "离线",
  degraded: "降级",
  pending: "等待中",
  connecting: "连接中",
};

export const LOG_LEVELS: { id: LogLevelFilter; label: string }[] = [
  { id: "all", label: "全部" },
  { id: "DEBUG", label: "DEBUG" },
  { id: "INFO", label: "INFO" },
  { id: "WARNING", label: "WARNING" },
  { id: "ERROR", label: "ERROR" },
];

export const PREFERENCE_ROWS: {
  key: Exclude<keyof MemoryPreferences, "mailSendDelaySeconds" | "parkUnconfirmedActions">;
  label: string;
}[] = [
  { key: "name", label: "名称" },
  { key: "persona", label: "人设" },
  { key: "reply_length", label: "回复长度" },
  { key: "structure", label: "结构" },
  { key: "tone", label: "语气" },
  { key: "extra", label: "其他" },
];

/** 可编辑偏好字段：顺序即表单顺序，契约见 PATCH /api/preferences。 */
export type PreferenceField = "name" | "tone" | "persona" | "reply_length" | "structure";

export const PREFERENCE_FIELDS: PreferenceField[] = ["name", "tone", "persona", "reply_length", "structure"];

export interface PreferenceOption {
  value: string;
  label: string;
}

export const PERSONA_OPTIONS: PreferenceOption[] = [
  { value: "companion", label: "陪伴" },
  { value: "assistant", label: "助理" },
  { value: "analyst", label: "分析师" },
  { value: "coach", label: "教练" },
];

export const REPLY_LENGTH_OPTIONS: PreferenceOption[] = [
  { value: "concise", label: "简洁" },
  { value: "detailed", label: "详细" },
];

export const STRUCTURE_OPTIONS: PreferenceOption[] = [
  { value: "conclusion-first", label: "结论先行" },
  { value: "step-by-step", label: "分步说明" },
];

export type PreferenceDraft = Record<PreferenceField, string>;

export const EMPTY_PREFERENCE_DRAFT: PreferenceDraft = {
  name: "",
  tone: "",
  persona: "",
  reply_length: "",
  structure: "",
};

export function draftFromPreferences(prefs: MemoryPreferences): PreferenceDraft {
  return {
    name: prefs.name ?? "",
    tone: prefs.tone ?? "",
    persona: prefs.persona ?? "",
    reply_length: prefs.reply_length ?? "",
    structure: prefs.structure ?? "",
  };
}

/** 下拉选项：保留未知的当前值（如旧版人设），避免静默替换成第一个选项。 */
export function withCurrentOption(options: PreferenceOption[], current: string): PreferenceOption[] {
  if (!current) return [{ value: "", label: "未设置" }, ...options];
  if (options.some((option) => option.value === current)) return options;
  return [{ value: current, label: `${current}（当前）` }, ...options];
}

/** 只提交非空字段：空下拉值表示未设置，不写回 daemon。 */
export function buildPreferencesPatch(draft: PreferenceDraft): PreferencesPatch {
  const patch: PreferencesPatch = { name: draft.name, tone: draft.tone };
  if (draft.persona) patch.persona = draft.persona;
  if (draft.reply_length) patch.reply_length = draft.reply_length;
  if (draft.structure) patch.structure = draft.structure;
  return patch;
}

export function formatSeconds(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m${s.toString().padStart(2, "0")}s`;
}

/** Unix 秒 → 本地时区 YYYY-MM-DD HH:MM；缺失/非法时间显示 —。 */
export function formatDateTime(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

/** Unix 秒 → 本地时区 HH:MM:SS；缺失/非法时间显示 —。 */
export function formatClock(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

export const WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

export function localDateKey(date: Date): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 以周一为一周起点；offset 为相对本周的周数（-1 上一周，+1 下一周）。 */
export function buildWeek(offset: number): {
  mondayKey: string;
  sundayKey: string;
  label: string;
  days: { key: string; monthDay: string; weekday: string }[];
} {
  const now = new Date();
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  monday.setDate(monday.getDate() - ((monday.getDay() + 6) % 7) + offset * 7);
  const days = Array.from({ length: 7 }, (_, index) => {
    const day = new Date(monday);
    day.setDate(monday.getDate() + index);
    return {
      key: localDateKey(day),
      monthDay: `${day.getMonth() + 1}/${day.getDate()}`,
      weekday: WEEKDAY_LABELS[index],
    };
  });
  const sunday = new Date(monday);
  sunday.setDate(monday.getDate() + 6);
  return {
    mondayKey: localDateKey(monday),
    sundayKey: localDateKey(sunday),
    label: `${localDateKey(monday)} ~ ${localDateKey(sunday)}`,
    days,
  };
}

export function calendarEventDate(start: string): string {
  const match = /^(\d{4}-\d{2}-\d{2})/.exec(start.trim());
  return match ? match[1] : "";
}

export function calendarEventTime(event: { start: string; allDay: boolean }): string {
  if (event.allDay) return "全天";
  const match = /T(\d{2}:\d{2})/.exec(event.start);
  return match ? match[1] : "";
}

