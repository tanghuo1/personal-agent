// 转录区：消息列表、审批历史/待审批卡片、错误横幅与待确认规则（从 App.tsx 拆出）。

import { useState, type Dispatch, type RefObject, type SetStateAction } from "react";
import { APPROVAL_UI_DECISIONS } from "./protocol";
import { hasLiveTurn, toolLabel, type Action, type AppState, type SessionState } from "./state";
import { redactSecrets } from "./markdown";
import {
  capabilityTexts,
  describeApprovalReason,
  describeTaintSource,
} from "./taint";
import { editFileDiff } from "./diff";
import type { RuleProposal } from "./ops";
import type { WsClient } from "./ws";
import {
  ApprovalPreviewView,
  BlockView,
  DECISION_LABELS,
  DiffPreview,
  clipOneLine,
  type DictationState,
  type QueuedApprovalResponse,
} from "./AppParts";

export function AppTranscript({
  transcriptRef,
  handleTranscriptScroll,
  active,
  loadingEarlier,
  loadEarlierHistory,
  earlierError,
  retryFailedTurn,
  ws,
  dispatch,
  state,
  retryNotice,
  setRetryNotice,
  approvalNotice,
  setApprovalNotice,
  dictationError,
  setDictationError,
  setDictationState,
  ruleProposals,
  ruleProposalNotice,
  ruleProposalBusyId,
  handleSaveRuleProposal,
  handleDismissRuleProposal,
  queuedApprovalsRef,
  setApprovalQueueVersion,
}: {
  transcriptRef: RefObject<HTMLDivElement>;
  handleTranscriptScroll: () => void;
  active: SessionState | null;
  loadingEarlier: boolean;
  loadEarlierHistory: (session: SessionState) => Promise<void>;
  earlierError: string | null;
  retryFailedTurn: () => void;
  ws: WsClient;
  dispatch: Dispatch<Action>;
  state: AppState;
  retryNotice: string | null;
  setRetryNotice: Dispatch<SetStateAction<string | null>>;
  approvalNotice: string | null;
  setApprovalNotice: Dispatch<SetStateAction<string | null>>;
  dictationError: string | null;
  setDictationError: Dispatch<SetStateAction<string | null>>;
  setDictationState: Dispatch<SetStateAction<DictationState>>;
  ruleProposals: RuleProposal[];
  ruleProposalNotice: string | null;
  ruleProposalBusyId: string | null;
  handleSaveRuleProposal: (proposal: RuleProposal) => Promise<void>;
  handleDismissRuleProposal: (proposal: RuleProposal) => Promise<void>;
  queuedApprovalsRef: { current: Map<string, QueuedApprovalResponse> };
  setApprovalQueueVersion: Dispatch<SetStateAction<number>>;
}) {
  const [taintOpen, setTaintOpen] = useState(false);
  return (
    <>
        {active?.tainted && (
          <div className="taint-banner" role="status" data-tainted="true">
            <button
              type="button"
              className="taint-badge"
              aria-expanded={taintOpen}
              onClick={() => setTaintOpen((open) => !open)}
            >
              已读外部内容
            </button>
            {taintOpen && (
              <div className="taint-sources">
                <div className="taint-sources-title">本轮读过的外部内容来源：</div>
                {(active.taintSources ?? []).length > 0 ? (
                  <ul>
                    {(active.taintSources ?? []).map((source, index) => (
                      <li key={`${source.tool}-${source.source}-${index}`}>
                        <span>{describeTaintSource(source)}</span>
                        {source.tool && (
                          <span className="taint-source-tool">（{toolLabel(source.tool)}）</span>
                        )}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="taint-sources-empty">来源信息不可用</div>
                )}
              </div>
            )}
          </div>
        )}
        <div className="transcript" ref={transcriptRef} onScroll={handleTranscriptScroll}>
          {active?.historyTruncatedBefore != null && (
            <div
              className="history-gap"
              role="status"
              title={`seq < ${active.historyTruncatedBefore} 的历史事件本次未补发`}
            >
              更早的历史未加载（缺口）
              {loadingEarlier ? (
                <span> 正在加载…</span>
              ) : (
                <button
                  type="button"
                  className="history-load-earlier"
                  onClick={() => void loadEarlierHistory(active)}
                  disabled={active.historyTruncatedBefore <= 1}
                >
                  加载更早消息
                </button>
              )}
              {earlierError && (
                <span className="history-error" role="alert">
                  {" "}
                  {earlierError}
                </span>
              )}
            </div>
          )}
          {!active && (
            <div className="empty-state">
              <div>还没有对话</div>
              <div>新建会话并输入第一条消息开始。</div>
            </div>
          )}
          {active && active.blocks.map((b, i) => <BlockView key={`${b.kind}-${i}`} block={b} />)}
        </div>

        {active && active.approvalHistory.length > 0 && (
          <details className="approval-history">
            <summary>审批历史（{active.approvalHistory.length}）</summary>
            <div className="approval-history-list">
              {active.approvalHistory
                .slice()
                .reverse()
                .map((a) => (
                  <div className="approval-history-item" key={a.id}>
                    <span className="tool-name">{toolLabel(a.tool)}</span>
                    <span className="decision" data-decision={a.decision}>
                      {DECISION_LABELS[a.decision] ?? a.decision}
                    </span>
                    {Object.keys(a.params).length > 0 && (
                      <span className="params">{redactSecrets(JSON.stringify(a.params))}</span>
                    )}
                  </div>
                ))}
            </div>
          </details>
        )}

        {active?.failedTurn ? (
          <div className="error-banner" role="alert">
            <span>
              这一轮失败：{redactSecrets(clipOneLine(active.failedTurn.text, 40) || "（原始输入不可用）")}
              （错误码：{active.failedTurn.code}）
              {active.failedTurn.message
                ? ` — ${redactSecrets(clipOneLine(active.failedTurn.message, 160))}`
                : ""}
            </span>
            <button
              type="button"
              onClick={retryFailedTurn}
              disabled={!ws.ready || hasLiveTurn(active) || !active.failedTurn.text.trim()}
              title="重新发送这一轮的原始输入（沿用该轮的模型/权限/模式）"
            >
              重试这一轮
            </button>
          </div>
        ) : state.lastError ? (
          <div className="error-banner" role="alert">
            <span>{redactSecrets(state.lastError)}</span>
            <button type="button" onClick={() => dispatch({ type: "dismiss-error" })}>
              知道了
            </button>
          </div>
        ) : null}

        {retryNotice && (
          <div className="retry-notice" role="status">
            <span>{retryNotice}</span>
            <button type="button" onClick={() => setRetryNotice(null)}>
              知道了
            </button>
          </div>
        )}

        {approvalNotice && (
          <div className="retry-notice" role="status">
            <span>{approvalNotice}</span>
            <button type="button" onClick={() => setApprovalNotice(null)}>
              知道了
            </button>
          </div>
        )}

        {dictationError && (
          <div className="error-banner" role="alert">
            <span>{dictationError}</span>
            <button
              type="button"
              onClick={() => {
                setDictationError(null);
                setDictationState("idle");
              }}
            >
              知道了
            </button>
          </div>
        )}

        {ruleProposals.length > 0 && (
          <div className="rule-proposal-card" role="region" aria-label="待确认规则">
            <div className="rule-proposal-title">要不要把这条记成规则？</div>
            <ul className="rule-proposal-list">
              {ruleProposals.map((proposal) => (
                <li key={proposal.id} data-rule-proposal-id={proposal.id}>
                  <span className="rule-proposal-scope">
                    {proposal.scope === "user" ? "用户规则" : "项目规则"}
                  </span>
                  <span className="rule-proposal-text">{redactSecrets(proposal.rule)}</span>
                  {proposal.quote && (
                    <span className="rule-proposal-quote">
                      出自你的话：{redactSecrets(proposal.quote)}
                    </span>
                  )}
                  <button
                    type="button"
                    className="ops-btn"
                    aria-label={`保存规则 ${proposal.id}`}
                    disabled={ruleProposalBusyId !== null}
                    onClick={() => void handleSaveRuleProposal(proposal)}
                  >
                    保存为规则
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    aria-label={`忽略规则 ${proposal.id}`}
                    disabled={ruleProposalBusyId !== null}
                    onClick={() => void handleDismissRuleProposal(proposal)}
                  >
                    忽略
                  </button>
                </li>
              ))}
            </ul>
            {ruleProposalNotice && (
              <div className="rule-proposal-notice" role="status">
                {ruleProposalNotice}
              </div>
            )}
          </div>
        )}

        {active &&
          active.pendingApprovals.map((a) => {
            const diff = a.tool === "edit_file" ? editFileDiff(a.params) : null;
            const preview =
              a.tool === "apply_patch" || a.tool === "browser_click" || a.tool === "browser_fill"
                ? a.preview
                : undefined;
            const capabilityLabels = capabilityTexts(a.capabilities);
            const reasonText = describeApprovalReason(a);
            return (
              <div className="approval-bar" key={a.id}>
                <span>
                  请求批准执行 <span className="tool-name">{toolLabel(a.tool)}</span>
                  {toolLabel(a.tool) !== a.tool && (
                    <span className="tool-raw">（{a.tool}）</span>
                  )}
                </span>
                {capabilityLabels.length > 0 && (
                  <span className="approval-capabilities">
                    涉及能力：{capabilityLabels.join("、")}
                  </span>
                )}
                {reasonText && (
                  <span className="approval-reason">确认原因：{reasonText}</span>
                )}
                {preview ? (
                  <ApprovalPreviewView preview={preview} />
                ) : (
                  <span className="params">{redactSecrets(JSON.stringify(a.params))}</span>
                )}
                {diff && diff.length > 0 && <DiffPreview rows={diff} />}
                <span className="actions">
                  {APPROVAL_UI_DECISIONS.map((decision) => {
                    const label = DECISION_LABELS[decision] ?? decision;
                    const cls = decision === "allow_once" ? "allow" : "deny";
                    return (
                      <button
                        key={decision}
                        className={cls}
                        disabled={a.status !== "pending"}
                        onClick={() => {
                          const sent = ws.sendApproval(a.id, decision);
                          if (!sent) {
                            // 保持未决态并把决定排队；重连后由 effect 补发。
                            queuedApprovalsRef.current.set(a.id, {
                              sessionId: active.info.id,
                              decision,
                            });
                            setApprovalNotice("连接已断，审批将在重连后自动重发。");
                            setApprovalQueueVersion((version) => version + 1);
                            return;
                          }
                          dispatch({ type: "approval-decided", sessionId: active.info.id, id: a.id, decision });
                        }}
                      >
                        {a.status === "resolving" && a.decision === decision ? "已发送…" : label}
                      </button>
                    );
                  })}
                </span>
              </div>
            );
          })}
    </>
  );
}
