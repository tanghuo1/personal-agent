// 模型目录：GET /api/models 的归一化与回退。
// 远端不可用（网络/RPC 失败、列表为空）时退回内置静态列表，并给出简短警告。

import type { ModelInfo } from "./protocol";

export interface ModelCatalog {
  models: ModelInfo[];
  /** daemon 表示来自 /api/models；fallback 表示内置回退列表。 */
  source: "daemon" | "fallback";
  /** 回退时的中文提示（成功为 undefined）。 */
  warning?: string;
}

/** 旧版硬编码列表：/api/models 不可用时的回退值。 */
const FALLBACK_MODEL_IDS = [
  "workbuddy/deepseek-v4.1-flash",
  "pdd/deepseek-v4.1-flash-1017",
  "maas-qianwenaiapi/deepseek-v4.1-flash-1017",
  "minimax-code/MiniMax-M3",
  "jet-hub-officeace/deepseek-v4.1-flash",
  "group/never-stuck",
];

export function fallbackModels(): ModelInfo[] {
  return FALLBACK_MODEL_IDS.map((id) => ({ id, displayName: id }));
}

export function initialCatalog(): ModelCatalog {
  return { models: fallbackModels(), source: "fallback" };
}

function normalizeModel(raw: unknown): ModelInfo | null {
  if (typeof raw !== "object" || raw === null) return null;
  const item = raw as Record<string, unknown>;
  if (typeof item.id !== "string" || item.id.trim().length === 0) return null;
  const id = item.id.trim();
  const displayName =
    typeof item.displayName === "string" && item.displayName.trim().length > 0
      ? item.displayName.trim()
      : id;
  return {
    id,
    displayName,
    contextWindow: typeof item.contextWindow === "number" ? item.contextWindow : undefined,
    maxOutputTokens: typeof item.maxOutputTokens === "number" ? item.maxOutputTokens : undefined,
    reasoning: typeof item.reasoning === "boolean" ? item.reasoning : undefined,
    toolCall: typeof item.toolCall === "boolean" ? item.toolCall : undefined,
  };
}

/** 归一化并去重（同 id 保留首条，顺序不变），丢弃没有 id 的条目。 */
export function mergeModels(raw: unknown): ModelInfo[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const out: ModelInfo[] = [];
  for (const item of raw) {
    const model = normalizeModel(item);
    if (!model || seen.has(model.id)) continue;
    seen.add(model.id);
    out.push(model);
  }
  return out;
}

/**
 * 把 /api/models 的响应折叠成目录视图。
 * @param models 响应里的 models 数组（未校验的线上数据）。
 * @param error 拉取失败的原因（HTTP 码或异常信息）；成功传 undefined。
 */
export function catalogFromFetch(models: unknown, error?: string): ModelCatalog {
  const merged = mergeModels(models);
  if (error) {
    return {
      models: fallbackModels(),
      source: "fallback",
      warning: `模型列表获取失败（${error}），已使用内置列表`,
    };
  }
  if (merged.length === 0) {
    return {
      models: fallbackModels(),
      source: "fallback",
      warning: "模型列表为空，已使用内置列表",
    };
  }
  return { models: merged, source: "daemon" };
}

/** 保证当前选中的模型一定出现在下拉里（切换到的会话可能引用旧模型）。 */
export function withSelectedModel(models: ModelInfo[], selected: string): ModelInfo[] {
  if (!selected || models.some((m) => m.id === selected)) return models;
  return [{ id: selected, displayName: selected }, ...models];
}

/** 下拉文案：显示名与 id 不同时同时展示。 */
export function modelLabel(model: ModelInfo): string {
  return model.displayName === model.id ? model.id : `${model.displayName} · ${model.id}`;
}
