// 运维抽屉：任务 / MCP / 工具 / 记忆 / 上下文 / 日志 / 诊断页签。关闭即卸载，轮询随 effect 清理停止。
// 所有请求带 X-PA-Token；失败只在面板内提示，不阻塞对话与审批。
// 页签组件与数据 hooks 拆到 OpsDrawerParts / OpsDrawer*Hooks / OpsDrawer*Panels，此处保留默认导出。

import { useEffect, useState } from "react";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";
import { TABS, type OpsTab } from "./OpsDrawerParts";
import type { ParkedFocusRequest } from "./parkedList";
import {
  useActionsTab,
  useCalendarTab,
  useInboxTab,
  useMailTab,
  useMobileTab,
  useParkedTab,
  useSchedulesTab,
  useTasksTab,
  useTodayTab,
  useWatchesTab,
} from "./OpsDrawerPanelsHooks";
import { useMcpTab, useToolsTab } from "./OpsDrawerMcpToolsHooks";
import { useMemoryTab } from "./OpsDrawerMemoryHooks";
import { useDiagnosticsTab, useLogsTab, useSettingsTab } from "./OpsDrawerMiscHooks";
import { ActionsPanel, InboxPanel, ParkedPanel, SchedulesPanel, TasksPanel, TodayPanel } from "./OpsDrawerBasicPanels";
import { CalendarPanel, MailPanel, MobilePanel, WatchesPanel } from "./OpsDrawerCommPanels";
import { McpPanel, ToolsPanel } from "./OpsDrawerMcpToolsPanels";
import { ContextPanel, MemoryPanel } from "./OpsDrawerMemoryPanels";
import { DiagnosticsPanel, LogsPanel, SettingsPanel } from "./OpsDrawerMiscPanels";

export type { OpsTab } from "./OpsDrawerParts";

export default function OpsDrawer({
  conn,
  onClose,
  context,
  sessionId,
  reloadPage,
  onDraftReply,
  onSelectSession,
  initialTab,
  parkedFocus,
}: {
  conn: ConnectionInfo;
  onClose: () => void;
  context?: ContextSnapshot;
  sessionId?: string | null;
  /** 恢复检查点后重建页面；测试注入桩函数，避免触发真实 reload。 */
  reloadPage?: () => void;
  /** R14：收件箱「让 agent 起草回复」→ 新建会话并发送首条用户消息。 */
  onDraftReply?: (prompt: string) => void;
  /** R21：操作记录每行「跳到会话」回调。 */
  onSelectSession?: (sessionId: string) => void;
  /** C1：通知中心「查看」可直接打开「待批准」页签。 */
  initialTab?: OpsTab;
  /** C2：通知「查看」定位到的待批准行与高亮请求。 */
  parkedFocus?: ParkedFocusRequest | null;
}) {
  const [tab, setTab] = useState<OpsTab>(initialTab ?? "tasks");
  const tasks = useTasksTab({ conn, sessionId, tab });
  const schedules = useSchedulesTab({ conn, tab });
  const parked = useParkedTab({ conn, tab });
  const actions = useActionsTab({ conn, tab });
  const today = useTodayTab({ conn, tab });
  const inbox = useInboxTab({ conn, tab });
  const mail = useMailTab({ conn, tab });
  const mobile = useMobileTab({ conn, tab });
  const calendar = useCalendarTab({ conn, tab });
  const watches = useWatchesTab({ conn, tab });
  const mcp = useMcpTab({ conn, tab });
  const tools = useToolsTab({ conn, tab });
  const memory = useMemoryTab({ conn, tab, sessionId, reloadPage });
  const logs = useLogsTab({ conn, tab });
  const diagnostics = useDiagnosticsTab({ conn, tab });
  const settings = useSettingsTab({ conn, tab });

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="ops-overlay" onMouseDown={onClose}>
      <section
        className="ops-drawer"
        role="dialog"
        aria-label="运维面板"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <header className="ops-head">
          <h2>运维面板</h2>
          <button type="button" className="ops-close" onClick={onClose} aria-label="关闭运维面板">
            ×
          </button>
        </header>

        <nav className="ops-tabs" role="tablist">
          {TABS.map((item) => (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={tab === item.id}
              className={tab === item.id ? "active" : ""}
              onClick={() => setTab(item.id)}
            >
              {item.label}
            </button>
          ))}
        </nav>

        <div className="ops-body">
          {tab === "tasks" && <TasksPanel o={tasks} sessionId={sessionId} />}
          {tab === "schedules" && <SchedulesPanel o={schedules} />}
          {tab === "parked" && <ParkedPanel o={parked} conn={conn} focusRequest={parkedFocus} />}
          {tab === "actions" && (
            <ActionsPanel o={actions} onSelectSession={onSelectSession} />
          )}
          {tab === "today" && <TodayPanel o={today} />}
          {tab === "inbox" && <InboxPanel o={inbox} onDraftReply={onDraftReply} />}
          {tab === "mail" && <MailPanel o={mail} />}
          {tab === "mobile" && <MobilePanel o={mobile} />}
          {tab === "calendar" && <CalendarPanel o={calendar} />}
          {tab === "watches" && <WatchesPanel o={watches} />}
          {tab === "mcp" && <McpPanel o={mcp} />}
          {tab === "tools" && <ToolsPanel o={tools} />}
          {tab === "memory" && <MemoryPanel o={memory} sessionId={sessionId} />}
          {tab === "context" && <ContextPanel context={context} />}
          {tab === "logs" && <LogsPanel o={logs} />}
          {tab === "diagnostics" && <DiagnosticsPanel o={diagnostics} />}
          {tab === "settings" && <SettingsPanel o={settings} security={diagnostics} />}
        </div>
      </section>
    </div>
  );
}
