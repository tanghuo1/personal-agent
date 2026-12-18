// F5 待确认规则卡片：拉取、保存与忽略（从 App.tsx 拆出）。

import { useCallback, useEffect, useRef, useState } from "react";
import { dismissRuleProposal, fetchRuleProposals, saveRuleProposal, type RuleProposal } from "./ops";
import type { ConnectionInfo } from "./protocol";

export function useRuleProposals({
  conn,
  ready,
  notificationEventVersion,
}: {
  conn: ConnectionInfo;
  ready: boolean;
  notificationEventVersion: number;
}) {
    /** F5：待确认规则卡片（会话末尾）；保存/忽略后才写规则文件。 */
  const [ruleProposals, setRuleProposals] = useState<RuleProposal[]>([]);
  const [ruleProposalNotice, setRuleProposalNotice] = useState<string | null>(null);
  const [ruleProposalBusyId, setRuleProposalBusyId] = useState<string | null>(null);
  const ruleProposalsSeqRef = useRef(0);

    const refreshRuleProposals = useCallback(async () => {
      if (!conn.configured) return;
      const seq = ++ruleProposalsSeqRef.current;
      const result = await fetchRuleProposals(conn);
      if (seq !== ruleProposalsSeqRef.current) return;
      if (result.data) setRuleProposals(result.data.proposals);
    }, [conn.configured, conn.wsUrl, conn.token]);

    // 连接就绪与每轮结束（turn.end）后拉取待确认规则；另延迟一次兜底，
    // 覆盖后台事实提炼线程在 turn.end 之后才写入提议的场景。
    useEffect(() => {
      if (!ready) return;
      void refreshRuleProposals();
      const timer = window.setTimeout(() => void refreshRuleProposals(), 1200);
      return () => window.clearTimeout(timer);
    }, [ready, notificationEventVersion, refreshRuleProposals]);

    const handleSaveRuleProposal = useCallback(
      async (proposal: RuleProposal) => {
        if (ruleProposalBusyId) return;
        setRuleProposalBusyId(proposal.id);
        setRuleProposalNotice(null);
        const result = await saveRuleProposal(conn, proposal.id);
        setRuleProposalBusyId(null);
        if (result.data?.ok) {
          setRuleProposals((prev) => prev.filter((item) => item.id !== proposal.id));
          setRuleProposalNotice("规则已保存，下一轮生效。");
        } else if (result.error) {
          setRuleProposalNotice(result.error);
        }
      },
      [ruleProposalBusyId, conn],
    );

    const handleDismissRuleProposal = useCallback(
      async (proposal: RuleProposal) => {
        if (ruleProposalBusyId) return;
        setRuleProposalBusyId(proposal.id);
        setRuleProposalNotice(null);
        const result = await dismissRuleProposal(conn, proposal.id);
        setRuleProposalBusyId(null);
        if (result.data?.ok) {
          setRuleProposals((prev) => prev.filter((item) => item.id !== proposal.id));
        } else if (result.error) {
          setRuleProposalNotice(result.error);
        }
      },
      [ruleProposalBusyId, conn],
    );

  return {
    ruleProposals,
    ruleProposalNotice,
    ruleProposalBusyId,
    handleSaveRuleProposal,
    handleDismissRuleProposal,
  };
}
