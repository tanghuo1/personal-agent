// 会话设置（模型 / 权限 / 计划模式）与前端控件之间的纯函数。

import type { PermissionMode, SessionMode, SessionSummary } from "./protocol";

export interface SessionControls {
  model: string;
  permission: PermissionMode;
  mode: SessionMode;
}

export const PERMISSION_MODES: PermissionMode[] = ["readonly", "ask", "auto"];
export const SESSION_MODES: SessionMode[] = ["normal", "plan"];

export function isPermissionMode(value: unknown): value is PermissionMode {
  return typeof value === "string" && (PERMISSION_MODES as string[]).includes(value);
}

export function isSessionMode(value: unknown): value is SessionMode {
  return typeof value === "string" && (SESSION_MODES as string[]).includes(value);
}

/**
 * 用会话摘要覆盖控件值；缺字段或非法值保留当前值。
 * 切换会话时调用，避免把上一个会话的模型/权限带过去。
 */
export function configFromSummary(
  summary: Pick<SessionSummary, "model" | "permissionMode" | "mode">,
  current: SessionControls,
): SessionControls {
  return {
    model: typeof summary.model === "string" && summary.model.trim() ? summary.model : current.model,
    permission: isPermissionMode(summary.permissionMode) ? summary.permissionMode : current.permission,
    mode: isSessionMode(summary.mode) ? summary.mode : current.mode,
  };
}
