// 运维抽屉记忆与上下文页签组件（从 OpsDrawer.tsx 拆出）。

import type { ContextSnapshot } from "./state";
import { useMemoryTab } from "./OpsDrawerMemoryHooks";
import { PERSONA_OPTIONS, PREFERENCE_ROWS, REPLY_LENGTH_OPTIONS, STRUCTURE_OPTIONS, withCurrentOption } from "./OpsDrawerParts";
import { redactSecrets } from "./markdown";

export function MemoryPanel({o, sessionId}: { o: ReturnType<typeof useMemoryTab>, sessionId: string | null | undefined }) {
  const { memory, memoryError, memoryLoading, prefDraft, prefSaving, prefSaved, prefError, memoryFilter, setMemoryFilter, memoryBusyId, memoryQuery, setMemoryQuery, memorySearch, setMemorySearch, memorySearching, forgetQuery, setForgetQuery, forgetMatches, setForgetMatches, forgetting, forgetNotice, setForgetNotice, ruleProposals, ruleProposalsError, ruleProposalBusyId, checkpoints, checkpointsError, checkpointsLoading, checkpointLabel, setCheckpointLabel, checkpointCreating, checkpointRestoring, checkpointNotice, preferenceCount, memoryEmpty, changePreference, handleConfirmFact, handleDeleteFact, handleSaveRuleProposal, handleDismissRuleProposal, runMemorySearch, handleFindForgetMatches, handleConfirmForget, handleSavePreferences, handleCreateCheckpoint, handleRestoreCheckpoint } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {memory
                    ? `${memory.facts.length} 条事实 · ${preferenceCount} 项偏好`
                    : memoryLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  aria-pressed={memoryFilter === "all"}
                  onClick={() => setMemoryFilter("all")}
                >
                  全部
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  aria-pressed={memoryFilter === "pending"}
                  onClick={() => setMemoryFilter("pending")}
                >
                  待确认
                </button>
              </div>
              {memoryError && (
                <div className="ops-error" role="alert">
                  {memoryError}
                </div>
              )}
              {memory && memoryEmpty && <div className="ops-empty">暂无记忆数据。</div>}
              <section className="ops-group rule-proposals-section">
                <h3 className="ops-group-title">待确认规则</h3>
                {ruleProposalsError && (
                  <div className="ops-error" role="alert">
                    {ruleProposalsError}
                  </div>
                )}
                {ruleProposals && ruleProposals.length === 0 && (
                  <div className="ops-meta">暂无待确认规则。</div>
                )}
                {ruleProposals && ruleProposals.length > 0 && (
                  <ul className="task-list">
                    {ruleProposals.map((proposal) => (
                      <li
                        key={proposal.id}
                        className="mcp-item"
                        data-rule-proposal-id={proposal.id}
                      >
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(proposal.id)}</span>
                          <span className="ops-source">
                            {proposal.scope === "user" ? "用户规则" : "项目规则"}
                          </span>
                        </div>
                        <div className="memory-fact-text">{redactSecrets(proposal.rule)}</div>
                        {proposal.quote && (
                          <div className="ops-meta">
                            出自你的话：{redactSecrets(proposal.quote)}
                          </div>
                        )}
                        <div className="ops-toolbar">
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`保存规则 ${proposal.id}`}
                            onClick={() => void handleSaveRuleProposal(proposal)}
                            disabled={ruleProposalBusyId !== null}
                          >
                            保存为规则
                          </button>
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`忽略规则 ${proposal.id}`}
                            onClick={() => void handleDismissRuleProposal(proposal)}
                            disabled={ruleProposalBusyId !== null}
                          >
                            忽略
                          </button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
              <section className="ops-group memory-search-section">
                <h3 className="ops-group-title">搜索记忆</h3>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={memoryQuery}
                    onChange={(e) => setMemoryQuery(e.target.value)}
                    placeholder="输入关键词搜索记忆事实"
                    aria-label="搜索记忆"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void runMemorySearch()}
                    disabled={memorySearching}
                  >
                    {memorySearching ? "搜索中…" : "搜索"}
                  </button>
                  {memorySearch && (
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => {
                        setMemorySearch(null);
                        setMemoryQuery("");
                      }}
                    >
                      清除搜索
                    </button>
                  )}
                </div>
                {memorySearch && (
                  <div className="ops-meta" role="status">
                    {memorySearch.facts.length === 0
                      ? `未找到匹配“${memorySearch.query}”的事实。`
                      : `命中 ${memorySearch.facts.length} 条事实`}
                  </div>
                )}
              </section>
              <section className="ops-group memory-forget-section">
                <h3 className="ops-group-title">忘掉…</h3>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={forgetQuery}
                    onChange={(e) => setForgetQuery(e.target.value)}
                    placeholder="输入关键词，先列出命中的事实"
                    aria-label="忘掉关键词"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleFindForgetMatches()}
                    disabled={forgetting || !forgetQuery.trim()}
                  >
                    忘掉…
                  </button>
                </div>
                {forgetMatches && forgetMatches.facts.length > 0 && (
                  <div className="forget-confirm" role="group" aria-label="确认忘掉">
                    <div className="ops-meta">
                      命中 {forgetMatches.facts.length} 条事实，确认后将全部删除：
                    </div>
                    <ul className="task-list">
                      {forgetMatches.facts.map((fact) => (
                        <li key={fact.id} className="mcp-item">
                          <div className="mcp-head">
                            <span className="mcp-name">{redactSecrets(fact.id)}</span>
                          </div>
                          <div className="memory-fact-text">
                            {fact.text ? redactSecrets(fact.text) : "（空）"}
                          </div>
                        </li>
                      ))}
                    </ul>
                    <div className="ops-toolbar">
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleConfirmForget()}
                        disabled={forgetting}
                      >
                        {forgetting ? "删除中…" : "确认忘掉"}
                      </button>
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => {
                          setForgetMatches(null);
                          setForgetNotice(null);
                        }}
                        disabled={forgetting}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
                {forgetMatches && forgetMatches.facts.length === 0 && !forgetNotice && (
                  <div className="ops-meta">未找到匹配“{forgetMatches.query}”的事实。</div>
                )}
                {forgetNotice && (
                  <div className="pref-status" role="status">
                    {forgetNotice}
                  </div>
                )}
              </section>
              <section className="ops-group checkpoint-section">
                <h3 className="ops-group-title">检查点</h3>
                {!sessionId ? (
                  <div className="ops-empty">未选择会话；检查点需要真实会话。</div>
                ) : (
                  <>
                    <div className="checkpoint-form">
                      <input
                        type="text"
                        value={checkpointLabel}
                        onChange={(e) => setCheckpointLabel(e.target.value)}
                        placeholder="检查点标签"
                        aria-label="检查点标签"
                      />
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleCreateCheckpoint()}
                        disabled={checkpointCreating || !checkpointLabel.trim()}
                      >
                        {checkpointCreating ? "创建中…" : "创建检查点"}
                      </button>
                    </div>
                    {checkpointNotice && (
                      <div className="pref-status" role="status">
                        {checkpointNotice}
                      </div>
                    )}
                    {checkpointsError && (
                      <div className="ops-error" role="alert">
                        {checkpointsError}
                      </div>
                    )}
                    {checkpointsLoading && !checkpoints && <div className="ops-meta">加载中…</div>}
                    {checkpoints && checkpoints.length === 0 && (
                      <div className="ops-empty">暂无检查点。</div>
                    )}
                    {checkpoints && checkpoints.length > 0 && (
                      <ul className="task-list">
                        {checkpoints.map((checkpoint) => (
                          <li key={checkpoint.id} className="mcp-item">
                            <div className="mcp-head">
                              <span className="mcp-name" title={checkpoint.id}>
                                {redactSecrets(checkpoint.label || checkpoint.id)}
                              </span>
                              <span className="mcp-meta">
                                seq {checkpoint.lastSeq ?? "—"} ·{" "}
                                {checkpoint.createdAt ? redactSecrets(checkpoint.createdAt) : "—"}
                              </span>
                              <button
                                type="button"
                                className="ops-btn checkpoint-restore"
                                onClick={() => void handleRestoreCheckpoint(checkpoint)}
                                disabled={checkpointRestoring !== null}
                              >
                                {checkpointRestoring === checkpoint.id ? "恢复中…" : "恢复"}
                              </button>
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                  </>
                )}
              </section>
              {memory && (memorySearch !== null || memory.facts.length > 0) && (
                <section className="ops-group">
                  <h3 className="ops-group-title">记忆事实</h3>
                  {(() => {
                    const baseFacts = memorySearch ? memorySearch.facts : memory.facts;
                    const visibleFacts =
                      memoryFilter === "pending"
                        ? baseFacts.filter((fact) => fact.inferred === true)
                        : baseFacts;
                    if (visibleFacts.length === 0) {
                      if (memorySearch) {
                        return <div className="ops-empty">未找到匹配的事实。</div>;
                      }
                      return <div className="ops-empty">暂无待确认的推断事实。</div>;
                    }
                    return (
                      <ul className="task-list">
                        {visibleFacts.map((fact) => (
                          <li key={fact.id} className="mcp-item" data-inferred={fact.inferred === true}>
                            <div className="mcp-head">
                              <span className="mcp-name">{redactSecrets(fact.id)}</span>
                              {fact.inferred && (
                                <span className="ops-source">（推断，未确认）</span>
                              )}
                              <span className="mcp-meta">
                                {fact.created_at ? redactSecrets(fact.created_at) : "—"}
                              </span>
                              {fact.inferred && (
                                <button
                                  type="button"
                                  className="ops-btn"
                                  aria-label={`确认 ${fact.id}`}
                                  onClick={() => void handleConfirmFact(fact)}
                                  disabled={memoryBusyId !== null}
                                >
                                  确认
                                </button>
                              )}
                              <button
                                type="button"
                                className="ops-btn"
                                aria-label={`删除 ${fact.id}`}
                                onClick={() => void handleDeleteFact(fact)}
                                disabled={memoryBusyId !== null}
                              >
                                删除
                              </button>
                            </div>
                            <div className="memory-fact-text">
                              {fact.text ? redactSecrets(fact.text) : "（空）"}
                            </div>
                          </li>
                        ))}
                      </ul>
                    );
                  })()}
                </section>
              )}
              {memory && !memoryEmpty && (
                <section className="ops-group">
                  <h3 className="ops-group-title">偏好</h3>
                  <table className="context-table memory-prefs">
                    <tbody>
                      {PREFERENCE_ROWS.map(({ key, label }) => {
                        const value = memory.preferences[key];
                        return (
                          <tr key={key}>
                            <th>{label}</th>
                            <td>{value ? redactSecrets(value) : "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </section>
              )}
              {memory && (
                <section className="ops-group">
                  <h3 className="ops-group-title">修改偏好</h3>
                  <div className="pref-form">
                    <label className="pref-field">
                      <span>名称</span>
                      <input
                        type="text"
                        value={prefDraft.name}
                        onChange={(e) => changePreference("name", e.target.value)}
                        aria-label="偏好名称"
                      />
                    </label>
                    <label className="pref-field">
                      <span>语气</span>
                      <input
                        type="text"
                        value={prefDraft.tone}
                        onChange={(e) => changePreference("tone", e.target.value)}
                        aria-label="偏好语气"
                      />
                    </label>
                    <label className="pref-field">
                      <span>人设</span>
                      <select
                        value={prefDraft.persona}
                        onChange={(e) => changePreference("persona", e.target.value)}
                        aria-label="偏好人设"
                      >
                        {withCurrentOption(PERSONA_OPTIONS, prefDraft.persona).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="pref-field">
                      <span>回复长度</span>
                      <select
                        value={prefDraft.reply_length}
                        onChange={(e) => changePreference("reply_length", e.target.value)}
                        aria-label="偏好回复长度"
                      >
                        {withCurrentOption(REPLY_LENGTH_OPTIONS, prefDraft.reply_length).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="pref-field">
                      <span>结构</span>
                      <select
                        value={prefDraft.structure}
                        onChange={(e) => changePreference("structure", e.target.value)}
                        aria-label="偏好结构"
                      >
                        {withCurrentOption(STRUCTURE_OPTIONS, prefDraft.structure).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>
                  <div className="pref-actions">
                    <button
                      type="button"
                      className="ops-btn"
                      onClick={() => void handleSavePreferences()}
                      disabled={prefSaving}
                    >
                      {prefSaving ? "保存中…" : "保存偏好"}
                    </button>
                    {prefSaved && (
                      <span className="pref-status" role="status">
                        偏好已保存
                      </span>
                    )}
                  </div>
                  {prefError && (
                    <div className="ops-error" role="alert">
                      {prefError}
                    </div>
                  )}
                </section>
              )}
            </div>
    </>
  );
}

export function ContextPanel({ context }: { context?: ContextSnapshot }) {
  return (
    <>
            <div className="ops-section">
              {!context ? (
                <div className="ops-empty">暂无上下文数据；发送一轮消息后显示估算分类。</div>
              ) : (
                <>
                  <div className="ops-toolbar">
                    <span className="ops-meta">
                      估算总量 {context.totalEstimated} tokens · {context.messageCount} 条消息 ·{" "}
                      {context.toolCount} 个工具 schema
                    </span>
                    {context.estimated && <span className="ops-meta dim">字符估算，非精确 tokenizer</span>}
                  </div>
                  <table className="context-table">
                    <tbody>
                      {[
                        ["system prompt", context.categories.system],
                        ["消息历史", context.categories.messages],
                        ["工具 schema", context.categories.tools],
                        ["skills（并入 system）", context.categories.skills],
                        ["空闲窗口", context.categories.free],
                      ].map(([label, value]) => (
                        <tr key={String(label)}>
                          <th>{label}</th>
                          <td>{value == null ? "未知" : `${value} tokens`}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="ops-hint">
                    分类为字符数 / 4 的估算；skills 当前拼在 system prompt 内，无法独立计量。
                    {context.contextWindow == null && " 模型窗口未知，空闲窗口不计算。"}
                  </p>
                </>
              )}
            </div>
    </>
  );
}
