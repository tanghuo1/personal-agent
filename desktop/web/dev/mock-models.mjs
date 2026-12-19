// mock-ws 的 /api/models 固定目录（P1 契约的 camelCase 形状）。

export const MODELS = [
  {
    id: "workbuddy/deepseek-v4.1-flash",
    displayName: "DeepSeek V4.1 Flash (Workbuddy)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "pdd/deepseek-v4.1-flash-1017",
    displayName: "DeepSeek V4.1 Flash (PDD)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "maas-qianwenaiapi/deepseek-v4.1-flash-1017",
    displayName: "DeepSeek V4.1 Flash (Qianwen API)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "minimax-code/MiniMax-M3",
    displayName: "MiniMax M3 (Code)",
    contextWindow: 200000,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "jet-hub-officeace/deepseek-v4.1-flash",
    displayName: "DeepSeek V4.1 Flash (Jet Hub)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "group/never-stuck",
    displayName: "Never Stuck (Group)",
    contextWindow: 65536,
    maxOutputTokens: 4096,
    reasoning: false,
    toolCall: true,
  },
];
