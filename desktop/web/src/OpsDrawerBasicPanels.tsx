// 运维抽屉基础页签组件：任务 / 定时任务 / 操作记录 / 今日 / 收件箱（从 OpsDrawer.tsx 拆出）。

import { useRef, useState } from "react";
import type { ConnectionInfo } from "./protocol";
import type { ParkedFocusRequest } from "./parkedList";
import { useParkedFocusHighlight } from "./parkedList";
import { useActionsTab, useInboxTab, useParkedTab, useSchedulesTab, useTasksTab, useTodayTab } from "./OpsDrawerPanelsHooks";
import type { ParkedAction } from "./ops";
import { ParkedEditHistory, ParkedEditModal } from "./ParkedEditForm";
import { ACTION_RESULT_LABELS, PARKED_STATUS_LABELS, PARKED_TRIGGER_LABELS, RUN_STATUS_LABELS, RUN_TOOLS_ROW_STYLE, RUN_TOOL_MORE_STYLE, RUN_TOOL_PILL_LIMIT, RUN_TOOL_PILL_STYLE, TASK_STATUS_LABELS, formatClock, formatDateTime, formatSeconds } from "./OpsDrawerParts";
import { ApprovalPreviewView } from "./AppParts";
import { redactSecrets } from "./markdown";
import { toolLabel } from "./state";
import { ACTION_FILTERS, actionCapabilityLabels, buildDraftReplyPrompt, classifyRunOutcome, type ActionItem } from "./ops";

export function TasksPanel({o, sessionId}: { o: ReturnType<typeof useTasksTab>, sessionId: string | null | undefined }) {
  const { tasks, tasksError, runs, runsError, expandedRunTools, toggleRunTools } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {tasks ? `${tasks.tasks.length} 条 · ${tasks.active} 个进行中` : "加载中…"}
                </span>
                <span className="ops-meta dim">每 2 秒刷新</span>
              </div>
              {tasksError && (
                <div className="ops-error" role="alert">
                  {tasksError}
                </div>
              )}
              {tasks && tasks.tasks.length === 0 && <div className="ops-empty">暂无后台任务。</div>}
              <ul className="task-list">
                {tasks?.tasks.map((t) => (
                  <li key={t.id} className="task-item" data-status={t.status}>
                    <div className="task-head">
                      <span className="task-id" title={t.id}>
                        {t.id}
                      </span>
                      <span className="task-status">{TASK_STATUS_LABELS[t.status] ?? t.status}</span>
                      <span className="task-duration">{formatSeconds(t.durationS)}</span>
                      {t.exitCode != null && <span className="task-exit">exit {t.exitCode}</span>}
                    </div>
                    <div className="task-command" title={t.command}>
                      {redactSecrets(t.command)}
                    </div>
                    {t.error && <div className="task-error">{redactSecrets(t.error)}</div>}
                    {t.output && <pre className="task-output">{redactSecrets(t.output)}</pre>}
                  </li>
                ))}
              </ul>

              {sessionId && (
                <section className="ops-group">
                  <h3 className="ops-group-title">最近运行</h3>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      {runs ? `${runs.runs.length} 条（最新在前）` : "加载中…"}
                    </span>
                    <span className="ops-meta dim">turns 持久化</span>
                  </div>
                  {runsError && (
                    <div className="ops-error" role="alert">
                      {runsError}
                    </div>
                  )}
                  {runs && runs.runs.length === 0 && (
                    <div className="ops-empty">暂无运行记录。</div>
                  )}
                  <ul className="task-list">
                    {runs?.runs.map((run) => {
                      const outcome = classifyRunOutcome(run);
                      const expanded = expandedRunTools.has(run.id);
                      const visibleTools = expanded
                        ? run.tools
                        : run.tools.slice(0, RUN_TOOL_PILL_LIMIT);
                      const hiddenTools = Math.max(
                        0,
                        run.tools.length - RUN_TOOL_PILL_LIMIT,
                      );
                      const startedAt =
                        run.startedAt != null && run.startedAt > 0
                          ? run.startedAt
                          : null;
                      const duration =
                        run.finishedAt != null && run.startedAt != null
                          ? run.finishedAt - run.startedAt
                          : null;
                      return (
                        <li
                          key={run.id}
                          className="task-item run-item"
                          data-status={run.status}
                          data-run-id={run.id}
                        >
                          <div className="task-head">
                            <span className="task-id" title={run.id}>
                              {run.id}
                            </span>
                            {!run.fingerprintKnown && (
                              <span
                                className="task-exit"
                                title="该回合没有请求指纹，无法核对请求内容；同一 requestId 的重发按幂等返回旧回合"
                              >
                                旧记录（无法核对请求内容）
                              </span>
                            )}
                            <span className="task-status">
                              {RUN_STATUS_LABELS[run.status] ?? run.status}
                            </span>
                            <span
                              className="task-duration"
                              title={`开始时间 ${formatClock(startedAt)}（本地时区）`}
                            >
                              {formatClock(startedAt)} · {formatSeconds(duration)}
                            </span>
                            <span
                              className="task-exit"
                              data-outcome={outcome}
                              title="运行结果分类"
                            >
                              {outcome}
                            </span>
                            <span className="task-exit">
                              工具 {run.budget.used}
                              {run.budget.limit != null ? `/${run.budget.limit}` : ""}
                            </span>
                          </div>
                          <div className="task-command" title={run.prompt}>
                            {redactSecrets(run.prompt)}
                          </div>
                          <div
                            className="run-tools"
                            data-run-tools={run.id}
                            style={RUN_TOOLS_ROW_STYLE}
                            title={
                              run.tools.length > 0
                                ? `工具序列：${run.tools.join(" → ")}`
                                : "无工具调用"
                            }
                          >
                            {run.tools.length === 0 ? (
                              <span className="ops-meta dim">无工具</span>
                            ) : (
                              <>
                                {visibleTools.map((name, index) => (
                                  <span
                                    key={`${name}-${index}`}
                                    className="run-tool-pill"
                                    style={RUN_TOOL_PILL_STYLE}
                                    title={name}
                                  >
                                    {redactSecrets(name)}
                                  </span>
                                ))}
                                {hiddenTools > 0 && (
                                  <button
                                    type="button"
                                    className="ops-btn"
                                    style={RUN_TOOL_MORE_STYLE}
                                    onClick={() => toggleRunTools(run.id)}
                                    title={
                                      expanded
                                        ? "收起工具序列"
                                        : `展开其余 ${hiddenTools} 个工具`
                                    }
                                  >
                                    {expanded ? "收起" : `+${hiddenTools}`}
                                  </button>
                                )}
                              </>
                            )}
                          </div>
                          {run.error && (
                            <div className="task-error">{redactSecrets(run.error)}</div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              )}
            </div>
    </>
  );
}

export function SchedulesPanel({o}: { o: ReturnType<typeof useSchedulesTab> }) {
  const { schedules, schedulesError, schedulesLoading, scheduleDeleting, loadSchedules, handleDeleteSchedule } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {schedules
                    ? `${schedules.schedules.length} 个定时任务`
                    : schedulesLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadSchedules()}
                  disabled={schedulesLoading}
                >
                  {schedulesLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {schedulesError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(schedulesError)}
                </div>
              )}
              {schedules && schedules.schedules.length === 0 && (
                <div className="ops-empty">暂无定时任务。</div>
              )}
              <ul className="task-list">
                {schedules?.schedules.map((item) => {
                  const label = item.name.trim() || item.prompt.trim() || item.id;
                  const result = item.lastResult ? redactSecrets(item.lastResult) : "暂无结果";
                  return (
                    <li
                      key={item.id}
                      className="task-item schedule-item"
                      data-schedule-id={item.id}
                      data-enabled={item.enabled ? "true" : "false"}
                    >
                      <div className="task-head">
                        <span className="task-command" title={item.prompt}>
                          {redactSecrets(label)}
                        </span>
                        {item.createdBy === "agent" && (
                          <span
                            className="task-badge schedule-agent-badge"
                            data-created-by="agent"
                          >
                            由助手创建
                          </span>
                        )}
                        <span className="task-status">{item.enabled ? "已启用" : "已停用"}</span>
                        <button
                          type="button"
                          className="ops-btn"
                          aria-label={`删除定时任务 ${label}`}
                          disabled={scheduleDeleting === item.id}
                          onClick={() => void handleDeleteSchedule(item)}
                        >
                          {scheduleDeleting === item.id ? "删除中…" : "删除"}
                        </button>
                      </div>
                      <div className="ops-meta">Cron：{item.cron}</div>
                      <div className="ops-meta">下次运行：{formatDateTime(item.nextRunAt)}</div>
                      <div className="ops-meta">
                        最近结果：{result}
                        {item.lastResultAt != null
                          ? `（${formatDateTime(item.lastResultAt)}）`
                          : ""}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
    </>
  );
}

export function ActionsPanel({o, onSelectSession}: { o: ReturnType<typeof useActionsTab>, onSelectSession: ((sessionId: string) => void) | undefined }) {
  const { actions, actionsError, actionsLoading, actionsClearing, actionWithdrawing, actionFilter, setActionFilter, loadActions, handleWithdrawAction, handleClearActions, visibleActionGroups } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {actions
                    ? `${actions.actions.length} 条操作记录 · 保留 90 天`
                    : actionsLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadActions()}
                  disabled={actionsLoading}
                >
                  {actionsLoading ? "刷新中…" : "刷新"}
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleClearActions()}
                  disabled={actionsClearing}
                >
                  {actionsClearing ? "清空中…" : "清空操作记录"}
                </button>
              </div>
              <div className="action-filters" role="group" aria-label="按类型筛选">
                {ACTION_FILTERS.map((filter) => (
                  <button
                    key={filter.id}
                    type="button"
                    className={`ops-btn${actionFilter === filter.id ? " active" : ""}`}
                    data-capability={filter.id}
                    aria-pressed={actionFilter === filter.id}
                    onClick={() => setActionFilter(filter.id)}
                  >
                    {filter.label}
                  </button>
                ))}
              </div>
              {actionsError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(actionsError)}
                </div>
              )}
              {actions && actions.actions.length === 0 && (
                <div className="ops-empty">暂无操作记录。</div>
              )}
              {actions && actions.actions.length > 0 && visibleActionGroups.length === 0 && (
                <div className="ops-empty">该类型下暂无操作记录。</div>
              )}
              {visibleActionGroups.map((group) => (
                <section className="action-day" data-day={group.day} key={group.day}>
                  <h3 className="ops-group-title">
                    {group.day}（{group.items.length} 条）
                  </h3>
                  <ul className="task-list">
                    {group.items.map((item: ActionItem) => {
                      const caps = actionCapabilityLabels(item);
                      return (
                        <li
                          key={item.id}
                          className="task-item action-item"
                          data-action-id={item.id}
                          data-result={item.result}
                        >
                          <div className="task-head">
                            <span className="task-duration">{formatClock(item.ts)}</span>
                            <span className="task-status">{item.tool}</span>
                            {caps.length > 0 && (
                              <span className="task-exit">{caps.join("/")}</span>
                            )}
                            <span className="task-status">
                              {ACTION_RESULT_LABELS[item.result] ?? "失败"}
                            </span>
                            {item.approvedBy === "user" && (
                              <span className="task-exit">已批准</span>
                            )}
                            {item.queueId && (
                              <button
                                type="button"
                                className="ops-btn action-withdraw"
                                disabled={actionWithdrawing === item.queueId}
                                onClick={() => void handleWithdrawAction(item)}
                              >
                                {actionWithdrawing === item.queueId ? "撤回中…" : "撤回"}
                              </button>
                            )}
                            {item.sessionId && onSelectSession && (
                              <button
                                type="button"
                                className="ops-btn action-jump"
                                onClick={() => onSelectSession(item.sessionId as string)}
                              >
                                跳到会话
                              </button>
                            )}
                          </div>
                          <div className="task-command">{redactSecrets(item.summary)}</div>
                          {item.target && (
                            <div className="ops-meta">目标：{redactSecrets(item.target)}</div>
                          )}
                          {item.sessionId && (
                            <div className="ops-meta dim">会话：{item.sessionId}</div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ))}
            </div>
    </>
  );
}

/** C1 待批准列表：预览、来源、时间、修改与批准/拒绝。 */
export function ParkedPanel({ o, conn, focusRequest }: { o: ReturnType<typeof useParkedTab>; conn?: ConnectionInfo; focusRequest?: ParkedFocusRequest | null }) {
  const { parked, parkedError, parkedLoading, parkedBusyId, parkedNotice, loadParked, handleApproveParked, handleRejectParked, handleEditParked } = o;
  const [editingItem, setEditingItem] = useState<ParkedAction | null>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const highlight = useParkedFocusHighlight({ conn: conn ?? { wsUrl: "", token: "", source: "env", configured: false }, listRef, parked, focusRequest: conn ? focusRequest : null });
  return (
    <>
      <div className="ops-section">
        <div className="ops-toolbar">
          <span className="ops-meta">
            {parked
              ? focusRequest
                ? `${parked.parked.filter((item) => item.status === "pending").length} 条待批准操作`
                : `${parked.parked.length} 条待批准操作`
              : parkedLoading
                ? "加载中…"
                : ""}
          </span>
          <button
            type="button"
            className="ops-btn"
            onClick={() => void loadParked()}
            disabled={parkedLoading}
          >
            {parkedLoading ? "刷新中…" : "刷新"}
          </button>
        </div>
        {parkedError && (
          <div className="ops-error" role="alert">
            {redactSecrets(parkedError)}
          </div>
        )}
        {highlight.handledNotice && (
          <div className="pref-status parked-handled-notice" role="status">
            {highlight.handledNotice}
          </div>
        )}
        {parkedNotice && (
          <div className="pref-status" role="status">
            {redactSecrets(parkedNotice)}
          </div>
        )}
        {parked && parked.parked.length === 0 && (
          <div className="ops-empty">暂无待批准操作。</div>
        )}
        <ul className="task-list parked-list" ref={listRef}>
          {parked?.parked.map((item) => {
            const sources = item.taintSources
              .map((source) => (source.tool ? `${source.tool}：${source.source}` : source.source))
              .join("、");
            const pending = item.status === "pending";
            const isHighlighted = highlight.highlightedId === item.id;
            return (
              <li
                key={item.id}
                className={`task-item parked-item${isHighlighted ? " parked-highlight" : ""}`}
                data-parked-id={item.id}
                data-status={item.status}
                data-highlighted={isHighlighted ? "true" : undefined}
              >
                <div className="task-head">
                  <span className="tool-name">{toolLabel(item.tool)}</span>
                  <span className="task-status">{PARKED_STATUS_LABELS[item.status] ?? item.status}</span>
                  <span className="task-exit">
                    {PARKED_TRIGGER_LABELS[item.trigger] ?? item.trigger}
                  </span>
                </div>
                {item.sessionDeleted && (
                  <div className="ops-meta parked-session-deleted">原会话已删除</div>
                )}
                {item.preview ? (
                  <ApprovalPreviewView preview={item.preview} />
                ) : (
                  <div className="ops-meta dim">（无预览）</div>
                )}
                <div className="ops-meta parked-sources">
                  来源：
                  {item.trigger === "draft"
                    ? `来自读过外部内容的会话${sources ? `（${redactSecrets(sources)}）` : ""}`
                    : sources
                      ? redactSecrets(sources)
                      : "无外部内容"}
                </div>
                <div className="ops-meta parked-times">
                  创建时间：{formatDateTime(item.createdAt)} · 过期时间：{formatDateTime(item.expiresAt)}
                </div>
                {item.preview && <ParkedEditHistory preview={item.preview} />}
                {item.result && (
                  <div className="ops-meta parked-result">
                    结果：{redactSecrets(item.result)}
                  </div>
                )}
                {pending && (
                  <div className="pref-actions parked-actions">
                    <button
                      type="button"
                      className="ops-btn"
                      aria-label={`批准 ${item.id}`}
                      disabled={parkedBusyId !== null}
                      onClick={() => void handleApproveParked(item)}
                    >
                      {parkedBusyId === item.id ? "处理中…" : "批准"}
                    </button>
                    <button
                      type="button"
                      className="ops-btn"
                      aria-label={`拒绝 ${item.id}`}
                      disabled={parkedBusyId !== null}
                      onClick={() => void handleRejectParked(item)}
                    >
                      拒绝
                    </button>
                    <button
                      type="button"
                      className="ops-btn"
                      aria-label={`修改 ${item.id}`}
                      disabled={parkedBusyId !== null}
                      onClick={() => setEditingItem(item)}
                    >
                      修改
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
        {editingItem && (() => {
          const current = parked?.parked.find((p) => p.id === editingItem.id) ?? editingItem;
          return (
            <ParkedEditModal
              key={`${current.id}:${current.preview?.editCount ?? 0}`}
              item={current}
              busy={parkedBusyId !== null}
              onClose={() => setEditingItem(null)}
              onSubmit={async (edit) => handleEditParked(current, edit)}
            />
          );
        })()}
      </div>
    </>
  );
}

export function TodayPanel({o}: { o: ReturnType<typeof useTodayTab> }) {
  const { today, todayError, todayLoading, loadToday } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {today
                    ? `${today.date} · 待办 ${today.counts.todos} · 日程 ${today.counts.events} · 未读 ${today.counts.unread}`
                    : todayLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadToday()}
                  disabled={todayLoading}
                >
                  {todayLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {todayError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(todayError)}
                </div>
              )}
              {today && today.topActions.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">今天最该做</h3>
                  <ul className="task-list" data-today-actions>
                    {today.topActions.map((action, index) => (
                      <li key={`${index}-${action}`} className="task-item">
                        {redactSecrets(action)}
                      </li>
                    ))}
                  </ul>
                </section>
              )}
              {today && (
                <pre className="readonly-text" data-today-text>
                  {redactSecrets(today.narrative || today.text || "暂无今日摘要。")}
                </pre>
              )}
            </div>
    </>
  );
}

export function InboxPanel({o, onDraftReply}: { o: ReturnType<typeof useInboxTab>, onDraftReply: ((prompt: string) => void) | undefined }) {
  const { inbox, inboxError, inboxLoading, mailMessage, mailError, mailLoadingUid, loadInbox, loadMail } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {inbox
                    ? `${inbox.account || "邮箱"} · ${inbox.folder} · ${inbox.messages.length} 封`
                    : inboxLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadInbox()}
                  disabled={inboxLoading}
                >
                  {inboxLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {inboxError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(inboxError)}
                </div>
              )}
              {inbox && inbox.messages.length === 0 && (
                <div className="ops-empty">收件箱为空。</div>
              )}
              <ul className="task-list">
                {inbox?.messages.map((message) => (
                  <li key={message.uid} className="task-item" data-uid={message.uid}>
                    <div className="task-head">
                      <span className="task-command">
                        {redactSecrets(message.subject || "（无主题）")}
                      </span>
                      <span className="task-status">{message.seen ? "已读" : "未读"}</span>
                      <button
                        type="button"
                        className="ops-btn"
                        disabled={mailLoadingUid === message.uid}
                        onClick={() =>
                          void loadMail(message.uid, inbox.folder, inbox.account)
                        }
                      >
                        {mailLoadingUid === message.uid ? "读取中…" : "读信"}
                      </button>
                    </div>
                    <div className="ops-meta">
                      发件人：{redactSecrets(message.from)} · {message.date}
                    </div>
                  </li>
                ))}
              </ul>
              {mailError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailError)}
                </div>
              )}
              {mailMessage && (
                <section className="ops-group" data-mail-read>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      邮件 uid={mailMessage.uid} · 只读
                    </span>
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => onDraftReply?.(buildDraftReplyPrompt(mailMessage))}
                    >
                      让 agent 起草回复
                    </button>
                  </div>
                  <div className="task-head">
                    <span className="task-command">
                      {redactSecrets(mailMessage.subject || "（无主题）")}
                    </span>
                  </div>
                  <div className="ops-meta">
                    发件人：{redactSecrets(mailMessage.from)}
                    {mailMessage.to ? ` · 收件人：${redactSecrets(mailMessage.to)}` : ""}
                  </div>
                  <div className="ops-meta">日期：{redactSecrets(mailMessage.date)}</div>
                  <pre className="readonly-text">
                    {redactSecrets(mailMessage.text || "（无正文）")}
                  </pre>
                  {mailMessage.truncated && (
                    <div className="ops-meta dim">正文过长，已截断。</div>
                  )}
                </section>
              )}
            </div>
    </>
  );
}
