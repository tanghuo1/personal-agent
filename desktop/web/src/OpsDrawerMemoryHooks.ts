// 运维抽屉记忆/偏好/规则提议/检查点页签的状态与操作（从 OpsDrawer.tsx 拆出）。

import { useEffect, useRef, useState } from "react";
import {
  confirmMemoryFact, createCheckpoint, deleteMemoryFact, dismissRuleProposal, fetchCheckpoints, fetchMemory, fetchRuleProposals, restoreCheckpoint, savePreferences, saveRuleProposal,
  type Checkpoint, type MemoryFact, type MemoryPayload, type RuleProposal,
} from "./ops";
import { EMPTY_PREFERENCE_DRAFT, PREFERENCE_FIELDS, PREFERENCE_ROWS, buildPreferencesPatch, draftFromPreferences, type OpsTab, type PreferenceDraft, type PreferenceField } from "./OpsDrawerParts";
import type { ConnectionInfo } from "./protocol";

export function useMemoryTab({ conn, tab, sessionId, reloadPage }: { conn: ConnectionInfo, tab: OpsTab, sessionId: string | null | undefined, reloadPage: (() => void) | undefined }) {
  const [memory, setMemory] = useState<MemoryPayload | null>(null);
  const [memoryError, setMemoryError] = useState<string | null>(null);
  const [memoryLoading, setMemoryLoading] = useState(false);
  const memoryAbortRef = useRef<AbortController | null>(null);
  const [prefDraft, setPrefDraft] = useState<PreferenceDraft>(EMPTY_PREFERENCE_DRAFT);
  const [prefSaving, setPrefSaving] = useState(false);
  const [prefSaved, setPrefSaved] = useState(false);
  const [prefError, setPrefError] = useState<string | null>(null);
  // 保存期间到达的 GET /api/memory 不能重置表单，否则会覆盖用户输入。
  const prefSavingRef = useRef(false);
  // M13：记忆事实筛选（all / pending=仅 inferred 待确认）与操作中的事实 id。
  const [memoryFilter, setMemoryFilter] = useState<"all" | "pending">("all");
  const [memoryBusyId, setMemoryBusyId] = useState<string | null>(null);
  // F3：记忆搜索框与「忘掉…」关键词批量删除（二次确认后删除并再检索确认为空）。
  const [memoryQuery, setMemoryQuery] = useState("");
  const [memorySearch, setMemorySearch] = useState<{ query: string; facts: MemoryFact[] } | null>(
    null,
  );
  const [memorySearching, setMemorySearching] = useState(false);
  const [forgetQuery, setForgetQuery] = useState("");
  const [forgetMatches, setForgetMatches] = useState<{ query: string; facts: MemoryFact[] } | null>(
    null,
  );
  const [forgetting, setForgetting] = useState(false);
  const [forgetNotice, setForgetNotice] = useState<string | null>(null);
  // F5：边用边学产生的待确认规则（保存/忽略前绝不写规则文件）。
  const [ruleProposals, setRuleProposals] = useState<RuleProposal[] | null>(null);
  const [ruleProposalsError, setRuleProposalsError] = useState<string | null>(null);
  const [ruleProposalBusyId, setRuleProposalBusyId] = useState<string | null>(null);
  const ruleProposalsAbortRef = useRef<AbortController | null>(null);

  const [checkpoints, setCheckpoints] = useState<Checkpoint[] | null>(null);
  const [checkpointsError, setCheckpointsError] = useState<string | null>(null);
  const [checkpointsLoading, setCheckpointsLoading] = useState(false);
  const [checkpointLabel, setCheckpointLabel] = useState("");
  const [checkpointCreating, setCheckpointCreating] = useState(false);
  const [checkpointRestoring, setCheckpointRestoring] = useState<string | null>(null);
  const [checkpointNotice, setCheckpointNotice] = useState<string | null>(null);
  const checkpointAbortRef = useRef<AbortController | null>(null);

  const preferenceCount = memory
    ? PREFERENCE_ROWS.filter(({ key }) => memory.preferences[key]).length
    : 0;
  const memoryEmpty = memory ? memory.facts.length === 0 && preferenceCount === 0 : false;

  // 记忆页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab !== "memory") {
      memoryAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    memoryAbortRef.current = controller;
    setMemoryLoading(true);
    setPrefSaved(false);
    setPrefError(null);
    setMemorySearch(null);
    setForgetMatches(null);
    setForgetNotice(null);
    void fetchMemory(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setMemoryLoading(false);
      if (result.data) {
        setMemory(result.data);
        setMemoryError(null);
        // 保存过程中不重置表单，避免覆盖用户正在编辑的内容。
        if (!prefSavingRef.current) setPrefDraft(draftFromPreferences(result.data.preferences));
      } else if (result.error) {
        setMemoryError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // F5：记忆页签同时拉取待确认规则；离开时中止。
  useEffect(() => {
    if (tab !== "memory") {
      ruleProposalsAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    ruleProposalsAbortRef.current = controller;
    setRuleProposalsError(null);
    setRuleProposalBusyId(null);
    void fetchRuleProposals(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      if (result.data) {
        setRuleProposals(result.data.proposals);
      } else if (result.error) {
        setRuleProposalsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // 检查点依赖真实会话：没有 sessionId 时不发请求，只显示提示。
  useEffect(() => {
    if (tab !== "memory") {
      checkpointAbortRef.current?.abort();
      return;
    }
    if (!sessionId) {
      checkpointAbortRef.current?.abort();
      setCheckpoints(null);
      setCheckpointsError(null);
      setCheckpointsLoading(false);
      setCheckpointNotice(null);
      return;
    }
    const controller = new AbortController();
    checkpointAbortRef.current = controller;
    setCheckpoints(null);
    setCheckpointsError(null);
    setCheckpointsLoading(true);
    setCheckpointNotice(null);
    void fetchCheckpoints(conn, sessionId, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setCheckpointsLoading(false);
      if (result.data) {
        setCheckpoints(result.data.checkpoints);
      } else if (result.error) {
        setCheckpointsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn, sessionId]);

  const changePreference = (key: PreferenceField, value: string) => {
    setPrefSaved(false);
    setPrefDraft((prev) => ({ ...prev, [key]: value }));
  };

  // PATCH /api/preferences：成功时把返回值合并进记忆，并只回填用户没再改过的字段。
  // M13：确认推断事实（POST /api/memory/{id}/confirm）。
  const handleConfirmFact = async (fact: MemoryFact) => {
    if (memoryBusyId) return;
    setMemoryBusyId(fact.id);
    setMemoryError(null);
    const result = await confirmMemoryFact(conn, fact.id);
    setMemoryBusyId(null);
    if (result.data) {
      const updated = result.data.fact ?? { ...fact, inferred: false };
      setMemory((prev) =>
        prev
          ? { ...prev, facts: prev.facts.map((item) => (item.id === fact.id ? updated : item)) }
          : prev,
      );
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // M13：删除事实（DELETE /api/memory/{id}）。
  const handleDeleteFact = async (fact: MemoryFact) => {
    if (memoryBusyId) return;
    setMemoryBusyId(fact.id);
    setMemoryError(null);
    const result = await deleteMemoryFact(conn, fact.id);
    setMemoryBusyId(null);
    if (result.data) {
      setMemory((prev) =>
        prev ? { ...prev, facts: prev.facts.filter((item) => item.id !== fact.id) } : prev,
      );
      setMemorySearch((prev) =>
        prev ? { ...prev, facts: prev.facts.filter((item) => item.id !== fact.id) } : prev,
      );
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // F5：保存一条待确认规则（POST /api/rule-proposals/{id}/save）。
  const handleSaveRuleProposal = async (proposal: RuleProposal) => {
    if (ruleProposalBusyId) return;
    setRuleProposalBusyId(proposal.id);
    setRuleProposalsError(null);
    const result = await saveRuleProposal(conn, proposal.id);
    setRuleProposalBusyId(null);
    if (result.data?.ok) {
      setRuleProposals((prev) => (prev ? prev.filter((item) => item.id !== proposal.id) : prev));
    } else if (result.error) {
      setRuleProposalsError(result.error);
    }
  };

  // F5：忽略一条待确认规则（POST /api/rule-proposals/{id}/dismiss）。
  const handleDismissRuleProposal = async (proposal: RuleProposal) => {
    if (ruleProposalBusyId) return;
    setRuleProposalBusyId(proposal.id);
    setRuleProposalsError(null);
    const result = await dismissRuleProposal(conn, proposal.id);
    setRuleProposalBusyId(null);
    if (result.data?.ok) {
      setRuleProposals((prev) => (prev ? prev.filter((item) => item.id !== proposal.id) : prev));
    } else if (result.error) {
      setRuleProposalsError(result.error);
    }
  };

  // F3：按关键词搜索记忆（GET /api/memory?q=），命中结果替代事实列表展示。
  const runMemorySearch = async () => {
    const q = memoryQuery.trim();
    if (!q) {
      setMemorySearch(null);
      return;
    }
    setMemorySearching(true);
    setMemoryError(null);
    const result = await fetchMemory(conn, undefined, q);
    setMemorySearching(false);
    if (result.data) {
      setMemorySearch({ query: q, facts: result.data.facts });
    } else if (result.error) {
      setMemoryError(result.error);
    }
  };

  // F3：「忘掉…」第一步：只列出命中的全部事实，等待二次确认。
  const handleFindForgetMatches = async () => {
    const q = forgetQuery.trim();
    if (!q || forgetting) return;
    setMemoryError(null);
    setForgetNotice(null);
    const result = await fetchMemory(conn, undefined, q);
    if (result.data) {
      setForgetMatches({ query: q, facts: result.data.facts });
    } else if (result.error) {
      setForgetMatches(null);
      setMemoryError(result.error);
    }
  };

  // F3：「忘掉…」第二步：确认后逐条 DELETE，再按同一关键词检索确认为空。
  const handleConfirmForget = async () => {
    if (!forgetMatches || forgetting) return;
    const { query, facts: hits } = forgetMatches;
    if (hits.length === 0) return;
    setForgetting(true);
    setMemoryError(null);
    const deletedIds: string[] = [];
    for (const fact of hits) {
      const result = await deleteMemoryFact(conn, fact.id);
      if (result.data) deletedIds.push(fact.id);
      else if (result.error) setMemoryError(result.error);
    }
    if (deletedIds.length > 0) {
      setMemory((prev) =>
        prev
          ? { ...prev, facts: prev.facts.filter((item) => !deletedIds.includes(item.id)) }
          : prev,
      );
      setMemorySearch((prev) =>
        prev
          ? { ...prev, facts: prev.facts.filter((item) => !deletedIds.includes(item.id)) }
          : prev,
      );
    }
    const recheck = await fetchMemory(conn, undefined, query);
    setForgetting(false);
    if (recheck.data) {
      setForgetMatches({ query, facts: recheck.data.facts });
      if (recheck.data.facts.length === 0) {
        setForgetNotice(`已忘掉 ${deletedIds.length} 条事实，再检索为空。`);
      } else if (deletedIds.length > 0) {
        setForgetNotice(
          `已忘掉 ${deletedIds.length} 条，仍有 ${recheck.data.facts.length} 条命中。`,
        );
      }
    } else if (recheck.error) {
      setMemoryError(recheck.error);
    }
  };

  const handleSavePreferences = async () => {
    if (prefSaving) return;
    const snapshot = prefDraft;
    prefSavingRef.current = true;
    setPrefSaving(true);
    setPrefSaved(false);
    setPrefError(null);
    const result = await savePreferences(conn, buildPreferencesPatch(snapshot));
    prefSavingRef.current = false;
    setPrefSaving(false);
    if (result.data) {
      const saved = result.data;
      setMemory((prev) => (prev ? { ...prev, preferences: { ...prev.preferences, ...saved } } : prev));
      setPrefDraft((prev) => {
        const next = { ...prev };
        for (const key of PREFERENCE_FIELDS) {
          if (prev[key] !== snapshot[key]) continue;
          const value = saved[key];
          if (typeof value === "string") next[key] = value;
        }
        return next;
      });
      setPrefSaved(true);
    } else if (result.error) {
      setPrefError(result.error);
    }
  };

  const handleCreateCheckpoint = async () => {
    const label = checkpointLabel.trim();
    if (!label || checkpointCreating || !sessionId) return;
    setCheckpointCreating(true);
    setCheckpointsError(null);
    setCheckpointNotice(null);
    const result = await createCheckpoint(conn, sessionId, label);
    setCheckpointCreating(false);
    const created = result.data;
    if (created) {
      setCheckpoints((prev) => (prev ? [...prev, created] : [created]));
      setCheckpointLabel("");
      setCheckpointNotice("检查点已创建");
    } else if (result.error) {
      setCheckpointsError(result.error);
    }
  };

  // 恢复后由 daemon 截断事件日志；整页刷新才能据此重建对话与状态。
  const handleRestoreCheckpoint = async (checkpoint: Checkpoint) => {
    if (!sessionId || checkpointRestoring) return;
    const label = checkpoint.label || checkpoint.id;
    if (!window.confirm(`恢复到检查点「${label}」？当前对话将从该检查点重建。`)) return;
    setCheckpointRestoring(checkpoint.id);
    setCheckpointsError(null);
    setCheckpointNotice(null);
    const result = await restoreCheckpoint(conn, sessionId, checkpoint.id);
    if (result.error) {
      setCheckpointRestoring(null);
      setCheckpointsError(result.error);
      return;
    }
    setCheckpointRestoring(null);
    setCheckpointNotice(`已恢复到检查点「${label}」，正在刷新…`);
    (reloadPage ?? (() => window.location.reload()))();
  };

  useEffect(() => () => {
    memoryAbortRef.current?.abort();
    ruleProposalsAbortRef.current?.abort();
    checkpointAbortRef.current?.abort();
  }, []);

  return { memory, setMemory, memoryError, setMemoryError, memoryLoading, setMemoryLoading, memoryAbortRef, prefDraft, setPrefDraft, prefSaving, setPrefSaving, prefSaved, setPrefSaved, prefError, setPrefError, prefSavingRef, memoryFilter, setMemoryFilter, memoryBusyId, setMemoryBusyId, memoryQuery, setMemoryQuery, memorySearch, setMemorySearch, memorySearching, setMemorySearching, forgetQuery, setForgetQuery, forgetMatches, setForgetMatches, forgetting, setForgetting, forgetNotice, setForgetNotice, ruleProposals, setRuleProposals, ruleProposalsError, setRuleProposalsError, ruleProposalBusyId, setRuleProposalBusyId, ruleProposalsAbortRef, checkpoints, setCheckpoints, checkpointsError, setCheckpointsError, checkpointsLoading, setCheckpointsLoading, checkpointLabel, setCheckpointLabel, checkpointCreating, setCheckpointCreating, checkpointRestoring, setCheckpointRestoring, checkpointNotice, setCheckpointNotice, checkpointAbortRef, preferenceCount, memoryEmpty, changePreference, handleConfirmFact, handleDeleteFact, handleSaveRuleProposal, handleDismissRuleProposal, runMemorySearch, handleFindForgetMatches, handleConfirmForget, handleSavePreferences, handleCreateCheckpoint, handleRestoreCheckpoint };
}
