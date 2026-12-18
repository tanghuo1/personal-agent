// 侧栏会话条目组件（从 App.tsx 拆出）。

import { useEffect, useState } from "react";
import { hasLiveTurn, isArchived, sessionTitle, type SessionState } from "./state";
import { redactSecrets } from "./markdown";
import { Spinner, activeUrgency, formatTime } from "./AppParts";

// 侧栏条目：点击切换、⋯ 菜单内联重命名/归档/删除；daemon 元数据 ＋ 本地状态标记。
export function SessionItem({
  session,
  active,
  onClick,
  onRename,
  onArchive,
  onDelete,
  onUndo,
}: {
  session: SessionState;
  active: boolean;
  onClick: () => void;
  onRename: (title: string) => Promise<boolean>;
  onArchive: () => void;
  onDelete: () => Promise<boolean>;
  onUndo: () => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [, setActiveTick] = useState(0);

  const activeRun = session.info.active ?? null;
  useEffect(() => {
    if (!activeRun?.turnId) return;
    // 只负责让“已运行秒数”每秒刷新；active 数据本身由 /api/sessions 轮询更新。
    const timer = window.setInterval(() => setActiveTick((tick) => tick + 1), 1000);
    return () => window.clearInterval(timer);
  }, [activeRun?.turnId]);

  const startedMs =
    activeRun?.startedAt != null ? activeRun.startedAt * 1000 : null;
  const elapsedMs = activeRun
    ? Math.max(
        Number(activeRun.elapsedMs) || 0,
        startedMs != null ? Date.now() - startedMs : 0,
      )
    : 0;
  const elapsedSec = Math.max(0, Math.floor(elapsedMs / 1000));
  const urgency = activeUrgency(elapsedSec);
  const urgencyColor =
    urgency === "danger"
      ? "var(--error)"
      : urgency === "warning"
        ? "var(--warning)"
        : "var(--success)";

  const metaParts: string[] = [];
  if (session.info.model) metaParts.push(session.info.model);
  const time = formatTime(session.info.updatedAt);
  if (time) metaParts.push(time);
  if (isArchived(session)) metaParts.push("已归档");
  if (!activeRun && hasLiveTurn(session)) metaParts.push("生成中");
  if (session.pendingApprovals.length > 0) metaParts.push("待批准");

  const startRename = () => {
    setMenuOpen(false);
    setConfirming(false);
    setTitleDraft(session.info.title ?? "");
    setRenaming(true);
  };

  const submitRename = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    const ok = await onRename(titleDraft);
    setBusy(false);
    if (ok) setRenaming(false);
  };

  const confirmDelete = async () => {
    if (busy) return;
    setBusy(true);
    const ok = await onDelete();
    setBusy(false);
    if (ok) setConfirming(false);
  };

  return (
    <div
      className={`session-item${active ? " active" : ""}`}
      data-archived={isArchived(session) ? "true" : undefined}
      data-session-id={session.info.id}
    >
      <div className="session-row">
        <button type="button" className="session-main" onClick={onClick} title={session.info.id}>
          <span className="title">{sessionTitle(session)}</span>
          <span className="meta">{metaParts.join(" · ")}</span>
          {activeRun && (
            <span
              className="session-active"
              data-urgency={urgency}
              data-elapsed={elapsedSec}
              title={`回合 ${activeRun.turnId} · ${activeRun.toolCount} 次工具调用`}
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
                marginTop: 2,
                fontSize: 11,
                color: urgencyColor,
              }}
            >
              <Spinner size={10} />
              <span>{redactSecrets(activeRun.currentTool ?? "运行中")}</span>
              <span>{elapsedSec}s</span>
            </span>
          )}
        </button>
        <button
          type="button"
          className="session-menu-btn"
          aria-label="会话操作"
          onClick={() => {
            setMenuOpen(!menuOpen);
            setRenaming(false);
            setConfirming(false);
          }}
        >
          ⋯
        </button>
      </div>

      {menuOpen && (
        <div className="session-menu">
          <button type="button" onClick={startRename}>
            重命名
          </button>
          <button
            type="button"
            onClick={() => {
              setMenuOpen(false);
              onUndo();
            }}
          >
            撤销本轮文件改动
          </button>
          {!session.local && (
            <button
              type="button"
              onClick={() => {
                setMenuOpen(false);
                onArchive();
              }}
            >
              {isArchived(session) ? "取消归档" : "归档"}
            </button>
          )}
          <button
            type="button"
            className="danger"
            onClick={() => {
              setMenuOpen(false);
              setConfirming(true);
            }}
          >
            删除
          </button>
        </div>
      )}

      {renaming && (
        <form className="session-rename" onSubmit={(e) => void submitRename(e)}>
          <input
            autoFocus
            maxLength={80}
            value={titleDraft}
            placeholder="会话标题"
            onChange={(e) => setTitleDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") setRenaming(false);
            }}
          />
          <button type="submit" disabled={busy}>
            保存
          </button>
          <button type="button" onClick={() => setRenaming(false)}>
            取消
          </button>
        </form>
      )}

      {confirming && (
        <div className="session-confirm">
          <span>删除该会话？</span>
          <button type="button" className="danger" disabled={busy} onClick={() => void confirmDelete()}>
            {busy ? "删除中…" : "确认删除"}
          </button>
          <button type="button" onClick={() => setConfirming(false)}>
            取消
          </button>
        </div>
      )}
    </div>
  );
}
