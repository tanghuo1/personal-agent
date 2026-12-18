// 断路审批队列：断线时暂存决定、重连后补发、过期条目清理（从 App.tsx 拆出）。

import { useEffect, useRef, useState, type Dispatch } from "react";
import type { Action, AppState } from "./state";
import type { WsClient } from "./ws";
import type { QueuedApprovalResponse } from "./AppParts";

export function useApprovalQueue({
  ws,
  dispatch,
  state,
}: {
  ws: WsClient;
  dispatch: Dispatch<Action>;
  state: AppState;
}) {
    /** 断线时点过、尚未发出去的审批决定；重连后自动补发。 */
    const queuedApprovalsRef = useRef(new Map<string, QueuedApprovalResponse>());
    const [approvalNotice, setApprovalNotice] = useState<string | null>(null);
    /** 队列变化时触发重发 effect（socket 仍开着但 send 失败的竞态也能重试）。 */
    const [approvalQueueVersion, setApprovalQueueVersion] = useState(0);

    // 审批若已在别处解决（超时/另一窗口），重连后不要再补发一个过期决定。
    useEffect(() => {
      let dropped = false;
      for (const id of Array.from(queuedApprovalsRef.current.keys())) {
        const alive = state.sessions.some((s) =>
          s.pendingApprovals.some((approval) => approval.id === id),
        );
        if (!alive) {
          queuedApprovalsRef.current.delete(id);
          dropped = true;
        }
      }
      if (dropped && queuedApprovalsRef.current.size === 0) setApprovalNotice(null);
    }, [state.sessions]);
  
    // 重连成功后补发断线期间点下的审批；卡片在此前保持未决态。
    useEffect(() => {
      if (!ws.ready || queuedApprovalsRef.current.size === 0) return;
      for (const [id, queued] of Array.from(queuedApprovalsRef.current)) {
        if (!ws.sendApproval(id, queued.decision)) continue;
        queuedApprovalsRef.current.delete(id);
        dispatch({
          type: "approval-decided",
          sessionId: queued.sessionId,
          id,
          decision: queued.decision,
        });
      }
      if (queuedApprovalsRef.current.size === 0) setApprovalNotice(null);
    }, [ws.ready, ws.sendApproval, approvalQueueVersion]);

  return { queuedApprovalsRef, approvalNotice, setApprovalNotice, setApprovalQueueVersion };
}
