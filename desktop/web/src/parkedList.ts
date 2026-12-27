// 第八轮 C2：通知「查看」直达待批准列表（从 App.tsx 内联 openParkedList 拆出）。
// 负责：打开待批准页签、携带目标 parkedId、定位单条行并滚动高亮 3 秒、已处理提示。

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { OpsTab } from "./OpsDrawer";
import { fetchParkedItem, type NotificationItem, type ParkedAction } from "./ops";
import type { ConnectionInfo } from "./protocol";

export const PARKED_HIGHLIGHT_MS = 3000;

export interface ParkedFocusRequest {
  parkedId: string;
  nonce: number;
}

/** 停放通知「查看」对应的待批准行 id（action_ref）；没有则返回 undefined。 */
export function parkedIdFromNotification(item: NotificationItem): string | undefined {
  if (item.source !== "parked") return undefined;
  const ref = typeof item.actionRef === "string" ? item.actionRef.trim() : "";
  return ref || undefined;
}

/** 系统通知点击 IPC payload 里携带的 parkedId（非停放通知为空串）。 */
export function notificationJumpParkedId(payload: unknown): string {
  if (typeof payload !== "object" || payload === null) return "";
  const value = (payload as Record<string, unknown>).parkedId;
  return typeof value === "string" ? value.trim() : "";
}

/** 行仍处于待批准（未被批准/拒绝/执行/过期）且未过截止时间。 */
export function isPendingParkedRow(row: ParkedAction, nowMs = Date.now()): boolean {
  if (row.status !== "pending") return false;
  return !(row.expiresAt > 0 && row.expiresAt * 1000 <= nowMs);
}

/** App 层：替代原先内联在 App.tsx 的 openParkedList。 */
export function useParkedListNavigation(
  setOpsOpen: (open: boolean | ((prev: boolean) => boolean)) => void,
) {
  const [opsInitialTab, setOpsInitialTab] = useState<OpsTab>("tasks");
  const [parkedFocus, setParkedFocus] = useState<ParkedFocusRequest | null>(null);
  const nonceRef = useRef(0);

  const openParkedList = useCallback(
    (parkedId?: string) => {
      setOpsInitialTab("parked");
      setOpsOpen(true);
      const target = parkedId?.trim() ?? "";
      if (!target) {
        setParkedFocus(null);
        return;
      }
      nonceRef.current += 1;
      setParkedFocus({ parkedId: target, nonce: nonceRef.current });
    },
    [setOpsOpen],
  );

  return { opsInitialTab, setOpsInitialTab, parkedFocus, openParkedList };
}

/** ParkedPanel 层：按通知跳转请求拉取单条最新状态，滚动并限时高亮。 */
export function useParkedFocusHighlight({
  conn,
  listRef,
  parked,
  focusRequest,
}: {
  conn: ConnectionInfo;
  listRef: RefObject<HTMLUListElement | null>;
  parked: { parked: ParkedAction[] } | null;
  focusRequest?: ParkedFocusRequest | null;
}) {
  const [highlightedId, setHighlightedId] = useState<string | null>(null);
  const [handledNotice, setHandledNotice] = useState<string | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  useEffect(() => {
    clearTimer();
    setHighlightedId(null);
    setHandledNotice(null);
    const targetId = focusRequest?.parkedId?.trim() ?? "";
    if (!targetId) return undefined;

    let cancelled = false;
    void fetchParkedItem(conn, targetId).then((result) => {
      if (cancelled) return;
      const row = result.data;
      if (!row || !isPendingParkedRow(row)) {
        setHighlightedId(null);
        setHandledNotice("该事项已处理");
        return;
      }
      // 目标行在列表里若已标为非 pending（列表刚刷新过），同样视为已处理。
      setHighlightedId(targetId);
      setHandledNotice(null);
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        setHighlightedId(null);
      }, PARKED_HIGHLIGHT_MS);
    });
    return () => {
      cancelled = true;
      clearTimer();
    };
  }, [conn, focusRequest?.nonce, clearTimer]);

  // highlightedId 设置后等列表渲染出对应 <li> 再滚动定位（每次定位请求只滚一次）。
  const scrolledKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (!highlightedId || !focusRequest) {
      scrolledKeyRef.current = null;
      return;
    }
    const current = parked?.parked.find((item) => item.id === highlightedId);
    if (current && !isPendingParkedRow(current)) {
      clearTimer();
      setHighlightedId(null);
      setHandledNotice("该事项已处理");
      return;
    }
    const scrollKey = `${focusRequest.nonce}:${highlightedId}`;
    if (scrolledKeyRef.current === scrollKey) return;
    const root = listRef.current;
    const node = root?.querySelector<HTMLElement>(
      `li[data-parked-id="${CSS.escape(highlightedId)}"]`,
    );
    if (node && typeof node.scrollIntoView === "function") {
      node.scrollIntoView({ block: "center" });
      scrolledKeyRef.current = scrollKey;
    }
  }, [highlightedId, parked, focusRequest, listRef, clearTimer]);

  return { highlightedId, handledNotice };
}
