// C2：审批卡片与会话污染徽标的说明文案（只展示元数据，不含外部原文）。

import type { ApprovalPayload, TaintSource } from "./protocol";

/** 能力标签的中文说明（审批卡片展示）。 */
export const CAPABILITY_LABELS: Record<string, string> = {
  read_local: "读取本地文件与配置",
  read_external: "读取外部内容",
  write_workspace: "写入工作区文件",
  write_outside: "写入工作区外文件",
  execute: "执行命令或操作",
  send_external: "对外发送数据",
  persist: "修改长期生效的配置或数据",
  delete: "删除或不可逆修改数据",
};

export function capabilityTexts(capabilities?: string[]): string[] {
  if (!capabilities) return [];
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const capability of capabilities) {
    const label = CAPABILITY_LABELS[capability] ?? capability;
    if (!label || seen.has(label)) continue;
    seen.add(label);
    labels.push(label);
  }
  return labels;
}

/** 来源标识 → 人类可读来源（例如 mail:a@b.com → 来自邮件 a@b.com）。 */
export function describeTaintSource(entry: TaintSource | string): string {
  const source = typeof entry === "string" ? entry : entry.source;
  if (source.startsWith("mail:")) return `来自邮件 ${source.slice(5)}`;
  if (source.startsWith("url:")) return `来自网页 ${source.slice(4)}`;
  if (source.startsWith("web:")) return `来自网络搜索 ${source.slice(4)}`;
  if (source.startsWith("mcp:")) return `来自 MCP 服务 ${source.slice(4)}`;
  if (source.startsWith("tool:")) return `来自工具 ${source.slice(5)}`;
  return `来自 ${source}`;
}

/** 审批卡片上的确认原因文案；没有可识别原因时返回 null。 */
export function describeApprovalReason(
  approval: Pick<ApprovalPayload, "reason" | "taintSources" | "permissionMode">,
): string | null {
  const reason = approval.reason ?? "";
  if (reason === "tainted" || (!reason && approval.taintSources && approval.taintSources.length > 0)) {
    const parts = (approval.taintSources ?? []).map(describeTaintSource);
    if (parts.length > 0) {
      return `这一轮读过 ${parts.join("、")} 的内容，需要你确认。`;
    }
    return "这一轮读过外部内容，需要你确认。";
  }
  if (reason === "ask" || (!reason && approval.permissionMode === "ask")) {
    return "当前权限模式为询问模式，写操作需要你逐次确认。";
  }
  if (reason === "unknown_recipient") {
    return "收件人不在本地已发送地址簿中，需要你确认收件人。";
  }
  if (reason === "sensitive_attachment") {
    return "邮件附件要保存到敏感路径（项目规则文件 / .env / .git / .github/workflows），任何权限模式都需要确认。";
  }
  if (reason === "resume_reapproval") {
    return "上次中断在这一步，续做前需要重新确认。";
  }
  if (reason === "dangerous_command") {
    return "这是危险的 shell 命令，自动模式下也需要你确认。";
  }
  if (
    reason === "browser_act_origin_requires_confirmation" ||
    reason === "real_origin_requires_confirmation"
  ) {
    return "在真实网站上点击或填写表单需要你确认。";
  }
  return null;
}
