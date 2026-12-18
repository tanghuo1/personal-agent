// 状态机的纯工具函数（从 state.ts 拆出）。

import {
  parseCapabilities,
  parseTaintSources,
  type ApprovalPayload,
} from "./protocol";
import type { AppState, ApprovalHistoryItem, Block, SessionState, ToolCard } from "./stateTypes";

export type ApprovalMeta = Pick<
  ApprovalPayload,
  "capabilities" | "taintSources" | "reason" | "permissionMode"
>;

/** C2：从 approval 事件/快照 data 规范化能力、来源与原因字段。 */
export function approvalMetaFromData(data: Record<string, unknown>): ApprovalMeta {
  const meta: ApprovalMeta = {};
  const capabilities = parseCapabilities(data.capabilities);
  if (capabilities) meta.capabilities = capabilities;
  const taintSources = parseTaintSources(
    data.taintSources ?? data.taint_sources ?? data.sources,
  );
  if (taintSources) meta.taintSources = taintSources;
  if (typeof data.reason === "string" && data.reason) meta.reason = data.reason;
  if (typeof data.permissionMode === "string" && data.permissionMode) {
    meta.permissionMode = data.permissionMode;
  } else if (typeof data.permission_mode === "string" && data.permission_mode) {
    meta.permissionMode = data.permission_mode;
  }
  return meta;
}

/** C2：把审批元数据复制到历史条目（缺失字段不写入，保持旧形状）。 */
export function copyApprovalMeta(
  target: {
    capabilities?: string[];
    taintSources?: ApprovalPayload["taintSources"];
    reason?: string;
  },
  source:
    | {
        capabilities?: string[];
        taintSources?: ApprovalPayload["taintSources"];
        reason?: string;
      }
    | undefined,
): void {
  if (!source) return;
  if (source.capabilities) target.capabilities = [...source.capabilities];
  if (source.taintSources) {
    target.taintSources = source.taintSources.map((item) => ({ ...item }));
  }
  if (source.reason) target.reason = source.reason;
}

// ---------------------------------------------------------------------------
// 工具函数（纯函数，便于测试）
// ---------------------------------------------------------------------------

const TOOL_NAME: Record<string, string> = {
  run_shell: "执行命令",
  web_search: "联网搜索",
  read_file: "读取文件",
  write_file: "写入文件",
  write_office_document: "生成文档",
  download_url: "下载文件",
};

export function toolLabel(name: string): string {
  return TOOL_NAME[name] ?? name;
}

/** 会改变系统状态的工具：重试前必须确认它们没有执行过，或结果可判定。 */
const SIDE_EFFECT_TOOL_NAMES: Record<string, true> = {
  run_shell: true,
  write_file: true,
  edit_file: true,
  run_in_background: true,
  download_url: true,
  add_todo: true,
  complete_todo: true,
  browser_open: true,
  browser_click: true,
  browser_fill: true,
  apply_patch: true,
  write_office_document: true,
};

/** MCP 工具名统一带 ``mcp__`` 前缀；它们可能写外部系统，按副作用处理。 */
export function isSideEffectingTool(name: string): boolean {
  return SIDE_EFFECT_TOOL_NAMES[name] === true || name.startsWith("mcp__");
}

/** 重试时副作用的风险等级：已成功会重复执行，未知（超时/中断）可能已执行。 */
export type SideEffectRisk = "success" | "unknown";

/** 单张工具卡片的副作用风险；只读工具或明确无副作用时返回 undefined。 */
export function sideEffectRisk(tool: ToolCard): SideEffectRisk | undefined {
  if (!isSideEffectingTool(tool.name)) return undefined;
  if (tool.status === "success") return "success";
  return tool.errorData?.side_effect_state === "unknown" ? "unknown" : undefined;
}

/** 该助手块里最高的副作用风险；没有副作用调用或结果明确时为 undefined。 */
export function retrySideEffectRisk(block: Block): SideEffectRisk | undefined {
  if (block.kind !== "assistant") return undefined;
  let unknown = false;
  for (const tool of block.tools) {
    const risk = sideEffectRisk(tool);
    if (risk === "success") return "success";
    if (risk === "unknown") unknown = true;
  }
  return unknown ? "unknown" : undefined;
}

/** 该助手块里是否有已成功或结果未知的副作用调用（重试会重放/无法判定）。 */
export function hasSuccessfulSideEffect(block: Block): boolean {
  return retrySideEffectRisk(block) !== undefined;
}

/** 侧栏标题：daemon/本地标题 → 首条用户消息摘要 → 会话 id。 */
export function sessionTitle(session: SessionState): string {
  if (session.info.title && session.info.title.trim()) return session.info.title.trim();
  const firstUser = session.blocks.find((b) => b.kind === "user" && b.text.trim().length > 0);
  if (firstUser && firstUser.kind === "user") {
    const text = firstUser.text.replace(/\s+/g, " ").trim();
    return text.length > 24 ? `${text.slice(0, 24)}…` : text;
  }
  return `会话 ${session.info.id.length > 10 ? session.info.id.slice(0, 8) : session.info.id}`;
}

/** archived 在 SQLite 里是 INTEGER，在线协议里可能是 bool / 0 / 1。 */
export function isArchived(session: SessionState): boolean {
  const value = session.info.archived;
  return value === true || value === 1;
}

export function emptyAssistant(): Extract<Block, { kind: "assistant" }> {
  return { kind: "assistant", text: "", reasoning: "", streaming: true, tools: [] };
}

export function clonePreview(preview?: ApprovalPayload["preview"]): ApprovalPayload["preview"] | undefined {
  if (!preview) return undefined;
  return { ...preview, files: preview.files.map((file) => ({ ...file })) };
}

const MAX_RECEIPTS = 100;

/** 回执只用于确认当前/最近请求；保留最近 N 条，避免长会话无限增长。 */
export function trimReceipts(
  receipts: Record<string, "accepted" | "rejected">,
): Record<string, "accepted" | "rejected"> {
  const keys = Object.keys(receipts);
  if (keys.length <= MAX_RECEIPTS) return receipts;
  const kept: Record<string, "accepted" | "rejected"> = {};
  for (const key of keys.slice(-MAX_RECEIPTS)) kept[key] = receipts[key];
  return kept;
}

export function cloneApprovalMeta<T extends ApprovalPayload>(a: T): T {
  const out: T = { ...a, preview: clonePreview(a.preview) };
  if (a.capabilities) out.capabilities = [...a.capabilities];
  if (a.taintSources) out.taintSources = a.taintSources.map((item) => ({ ...item }));
  return out;
}

export function cloneSession(s: SessionState): SessionState {
  const out: SessionState = {
    ...s,
    info: { ...s.info },
    blocks: s.blocks.map((b) =>
      b.kind === "assistant" ? { ...b, tools: b.tools.map((t) => ({ ...t })) } : { ...b },
    ),
    pendingApprovals: s.pendingApprovals.map((a) => cloneApprovalMeta(a)),
    approvalHistory: s.approvalHistory.map((a) => {
      const copy: ApprovalHistoryItem = {
        ...a,
        params: { ...a.params },
        preview: clonePreview(a.preview),
      };
      if (a.capabilities) copy.capabilities = [...a.capabilities];
      if (a.taintSources) copy.taintSources = a.taintSources.map((item) => ({ ...item }));
      return copy;
    }),
  };
  if (s.taintSources) out.taintSources = s.taintSources.map((item) => ({ ...item }));
  return out;
}

export function findSession(state: AppState, id: string): SessionState | undefined {
  return state.sessions.find((s) => s.info.id === id);
}

export function upsertSession(state: AppState, id: string): SessionState {
  const existing = findSession(state, id);
  if (existing) return existing;
  const fresh: SessionState = {
    info: { id },
    blocks: [],
    lastSeq: 0,
    isStreaming: false,
    pendingApprovals: [],
    approvalHistory: [],
  };
  state.sessions.push(fresh);
  return fresh;
}

export function currentAssistant(s: SessionState): Extract<Block, { kind: "assistant" }> {
  const last = s.blocks[s.blocks.length - 1];
  if (last && last.kind === "assistant") return last;
  const fresh = emptyAssistant();
  s.blocks.push(fresh);
  return fresh;
}

export function lastTool(s: SessionState): ToolCard | undefined {
  const a = currentAssistant(s);
  return a.tools[a.tools.length - 1];
}

/** 失败轮对应的用户块：优先按 turnId 精确匹配，旧数据退到最后一条非空用户消息。 */
export function turnUserBlock(s: SessionState, turnId: string): Extract<Block, { kind: "user" }> | undefined {
  const users: Extract<Block, { kind: "user" }>[] = [];
  for (const block of s.blocks) {
    if (block.kind === "user" && block.text.trim().length > 0) users.push(block);
  }
  return [...users].reverse().find((block) => block.turnId === turnId) ?? users[users.length - 1];
}

export function resultToString(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 从工具失败信封（{ok:false,data,message}）里取出结构化证据。 */
export function structuredErrorData(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  const data = record.data;
  if (data && typeof data === "object" && !Array.isArray(data)) {
    const entries = Object.entries(data as Record<string, unknown>);
    if (entries.length > 0) return data as Record<string, unknown>;
  }
  // 兼容直接带证据字段的失败对象（没有外层 data 信封）。
  const evidenceKeys = [
    "exit_code",
    "timed_out",
    "error_code",
    "retryable",
    "cwd",
    "side_effect_state",
  ];
  if (evidenceKeys.some((key) => record[key] !== undefined)) return record;
  return undefined;
}

/** 失败原因优先用可读 message，避免把整个信封当字符串塞进错误卡片。 */
export function errorMessage(value: unknown): string {
  if (typeof value === "string") return value;
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const message = (value as Record<string, unknown>).message;
    if (typeof message === "string" && message) return message;
  }
  return resultToString(value);
}

/** usage 字段兼容 camelCase / snake_case；只接受有限数字，其余留 undefined。 */
export function usageNumber(data: Record<string, unknown>, ...keys: string[]): number | undefined {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === "number" && Number.isFinite(value)) return value;
  }
  return undefined;
}
