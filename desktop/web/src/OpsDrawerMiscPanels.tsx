// 运维抽屉日志 / 诊断 / 设置页签组件（从 OpsDrawer.tsx 拆出）。

import { useDiagnosticsTab, useLogsTab, useSettingsTab } from "./OpsDrawerMiscHooks";
import { DIAGNOSTIC_STATUS_LABELS, LOG_LEVELS, SECURITY_STATUS_LABELS } from "./OpsDrawerParts";
import { redactSecrets } from "./markdown";
import { LOG_LABELS, LOG_LINES, LOG_NAMES } from "./ops";

export function LogsPanel({o}: { o: ReturnType<typeof useLogsTab> }) {
  const { logName, logLevel, setLogLevel, logs, logsError, logsLoading, logEntries, visibleLogEntries, loadLogs, changeLogName } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <select
                  value={logName}
                  onChange={(e) => changeLogName(e.target.value === "shell" ? "shell" : "agent")}
                  aria-label="日志类型"
                >
                  {LOG_NAMES.map((name) => (
                    <option key={name} value={name}>
                      {LOG_LABELS[name]}
                    </option>
                  ))}
                </select>
                <select
                  value={logLevel}
                  onChange={(e) => {
                    const next = LOG_LEVELS.find((item) => item.id === e.target.value);
                    setLogLevel(next ? next.id : "all");
                  }}
                  aria-label="日志级别"
                >
                  {LOG_LEVELS.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </select>
                <button type="button" className="ops-btn" onClick={() => void loadLogs(logName)} disabled={logsLoading}>
                  {logsLoading ? "刷新中…" : "刷新"}
                </button>
                {logs?.path && (
                  <span className="ops-path" title={logs.path}>
                    {logs.path}
                  </span>
                )}
              </div>
              {logsError && (
                <div className="ops-error" role="alert">
                  {logsError}
                </div>
              )}
              {logs && logEntries.length > 0 ? (
                visibleLogEntries.length > 0 ? (
                  <div className="ops-log" role="log">
                    {visibleLogEntries.map((entry, index) => (
                      <div
                        key={`${index}:${entry.raw}`}
                        className="ops-log-row"
                        data-level={entry.level || "raw"}
                      >
                        {entry.level ? (
                          <>
                            <span className="ops-log-time">{entry.at}</span>{" "}
                            <span className="ops-log-level" data-level={entry.level}>
                              {entry.level}
                            </span>{" "}
                            <span className="ops-log-logger">{entry.logger}</span>{" "}
                            <span className="ops-log-message">{redactSecrets(entry.message)}</span>
                          </>
                        ) : (
                          <span className="ops-log-message">{redactSecrets(entry.message)}</span>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="ops-log">当前级别暂无日志。</div>
                )
              ) : (
                <pre className="ops-log">
                  {logs
                    ? logs.lines.length > 0
                      ? redactSecrets(logs.lines.join("\n"))
                      : "（日志为空）"
                    : logsLoading
                      ? "加载中…"
                      : `最近 ${LOG_LINES} 行`}
                </pre>
              )}
            </div>
    </>
  );
}

export function DiagnosticsPanel({o}: { o: ReturnType<typeof useDiagnosticsTab> }) {
  const { diagnostics, diagnosticsError, diagnosticsLoading, diagnosticsStatus, loadDiagnostics } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {diagnostics
                    ? `${diagnostics.checks.length} 项检查`
                    : diagnosticsLoading
                      ? "加载中…"
                      : ""}
                </span>
                {diagnostics?.generatedAt && (
                  <span className="ops-meta dim">生成于 {redactSecrets(diagnostics.generatedAt)}</span>
                )}
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadDiagnostics()}
                  disabled={diagnosticsLoading}
                >
                  {diagnosticsLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {diagnosticsError && (
                <div className="ops-error" role="alert">
                  {diagnosticsError}
                </div>
              )}
              {diagnosticsStatus && (
                <div className="diag-overall" data-status={diagnosticsStatus}>
                  <span className="ops-meta">整体状态</span>
                  <span className="diag-status" data-status={diagnosticsStatus}>
                    {DIAGNOSTIC_STATUS_LABELS[diagnosticsStatus]}
                  </span>
                </div>
              )}
              {diagnostics && diagnostics.checks.length === 0 && (
                <div className="ops-empty">暂无诊断项。</div>
              )}
              <ul className="diag-list">
                {diagnostics?.checks.map((check) => (
                  <li key={check.id} className="diag-item" data-status={check.status}>
                    <div className="diag-head">
                      <span className="diag-id" title={redactSecrets(check.id)}>
                        {redactSecrets(check.id)}
                      </span>
                      <span className="diag-status" data-status={check.status}>
                        {DIAGNOSTIC_STATUS_LABELS[check.status]}
                      </span>
                    </div>
                    <div className="diag-summary">{redactSecrets(check.summary)}</div>
                    {check.detail && <pre className="diag-detail">{redactSecrets(check.detail)}</pre>}
                  </li>
                ))}
              </ul>
            </div>
    </>
  );
}

export function SettingsPanel({o, security}: { o: ReturnType<typeof useSettingsTab>; security?: ReturnType<typeof useDiagnosticsTab> }) {
  const { notifPrefs, notifSaved, updateNotifPrefs, briefingPreset, briefingError, briefingSaved, usage, usageError, usageLoading, browserProfile, browserProfileError, browserProfileCleared, handleClearBrowserProfile, updateBriefingPreset, mailDelayInput, setMailDelayInput, mailDelaySaving, mailDelaySaved, mailDelayError, handleSaveMailDelay, handleResetMailDelay, parkUnconfirmed, parkUnconfirmedSaving, parkUnconfirmedSaved, parkUnconfirmedError, handleToggleParkUnconfirmed } = o;
  const securityItems = security?.diagnostics?.security;
  return (
    <>
            <div className="ops-section">
              <section className="ops-group security-settings">
                <h3 className="ops-group-title">安全体检</h3>
                <div className="ops-meta dim">
                  只读检查，不会自动修改设置；完整说明可在对话里运行 /doctor。
                </div>
                {security?.diagnosticsError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(security.diagnosticsError)}
                  </div>
                )}
                {security?.diagnosticsLoading && !securityItems && (
                  <div className="ops-meta">加载中…</div>
                )}
                {securityItems && securityItems.length === 0 && (
                  <div className="ops-empty">暂无安全体检项。</div>
                )}
                {securityItems && securityItems.length > 0 && (
                  <ul className="security-list">
                    {securityItems.map((item) => (
                      <li key={item.id} className="security-item" data-status={item.status}>
                        <div className="diag-head">
                          <span className="diag-id" title={redactSecrets(item.id)}>
                            {redactSecrets(item.title || item.id)}
                          </span>
                          <span className="diag-status" data-status={item.status}>
                            {SECURITY_STATUS_LABELS[item.status]}
                          </span>
                        </div>
                        <div className="diag-summary">{redactSecrets(item.summary)}</div>
                        <div className="security-why">为什么：{redactSecrets(item.why)}</div>
                        <div className="security-fix">怎么改：{redactSecrets(item.howToFix)}</div>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
              <section className="ops-group notification-settings">
                <h3 className="ops-group-title">系统通知</h3>
                <label className="notif-toggle">
                  <input
                    type="checkbox"
                    aria-label="系统通知"
                    checked={notifPrefs.enabled}
                    onChange={(event) => updateNotifPrefs({ enabled: event.target.checked })}
                  />
                  <span>启用 Windows 系统通知（默认开）</span>
                </label>
                <div className="notif-quiet">
                  <label>
                    免打扰开始{" "}
                    <input
                      type="time"
                      aria-label="免打扰开始"
                      value={notifPrefs.quietStart}
                      onChange={(event) => updateNotifPrefs({ quietStart: event.target.value })}
                    />
                  </label>
                  <label>
                    免打扰结束{" "}
                    <input
                      type="time"
                      aria-label="免打扰结束"
                      value={notifPrefs.quietEnd}
                      onChange={(event) => updateNotifPrefs({ quietEnd: event.target.value })}
                    />
                  </label>
                </div>
                <div className="ops-meta dim">
                  免打扰时段内不弹系统通知（默认 23:00–08:00）；窗口在前台时也不会弹出。
                </div>
                {notifSaved && (
                  <div className="pref-status" role="status">
                    通知设置已保存
                  </div>
                )}
              </section>
              <section className="ops-group briefing-preset-settings">
                <h3 className="ops-group-title">每日早报</h3>
                <label className="notif-toggle">
                  <input
                    type="checkbox"
                    aria-label="每日早报"
                    checked={briefingPreset.enabled}
                    onChange={(event) =>
                      updateBriefingPreset({ enabled: event.target.checked })
                    }
                  />
                  <span>每天定时生成早报（默认 08:00）</span>
                </label>
                <div className="notif-quiet">
                  <label>
                    早报时间{" "}
                    <input
                      type="time"
                      aria-label="每日早报时间"
                      value={briefingPreset.time}
                      onChange={(event) =>
                        updateBriefingPreset({ time: event.target.value })
                      }
                    />
                  </label>
                </div>
                <div className="ops-meta dim">
                  开启后由后台每天调用 daily_briefing 并按「有事才说」推送；今日无事时只记入通知中心，不弹系统通知。关闭即删除该定时任务。
                </div>
                {briefingError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(briefingError)}
                  </div>
                )}
                {briefingSaved && (
                  <div className="pref-status" role="status">
                    每日早报设置已保存
                  </div>
                )}
              </section>
              <section className="ops-group mail-delay-settings">
                <h3 className="ops-group-title">发信撤回窗口</h3>
                <label className="pref-field">
                  <span>发信撤回窗口（秒）</span>
                  <input
                    type="number"
                    min={0}
                    step={1}
                    aria-label="发信撤回窗口（秒）"
                    placeholder="推荐 30"
                    value={mailDelayInput}
                    onChange={(event) => setMailDelayInput(event.target.value)}
                  />
                </label>
                <div className="ops-meta dim">
                  大于 0 时审批通过后进入发送队列，窗口内可撤回；0 表示立即发送。推荐 30 秒，上限 600 秒；优先级：此处设置 &gt; 环境变量 MAIL_SEND_DELAY_SECONDS &gt; 0。点「恢复默认」清除此处设置，改为跟随环境变量。
                </div>
                {mailDelayError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(mailDelayError)}
                  </div>
                )}
                <div className="pref-actions">
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleSaveMailDelay()}
                    disabled={mailDelaySaving}
                  >
                    {mailDelaySaving ? "保存中…" : "保存发信撤回窗口"}
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleResetMailDelay()}
                    disabled={mailDelaySaving}
                  >
                    恢复默认
                  </button>
                  {mailDelaySaved && (
                    <span className="pref-status" role="status">
                      发信撤回窗口已保存（或已恢复默认）
                    </span>
                  )}
                </div>
              </section>
              <section className="ops-group parked-settings">
                <h3 className="ops-group-title">离线待批</h3>
                <label className="notif-toggle">
                  <input
                    type="checkbox"
                    aria-label="未确认操作转为待批准"
                    checked={parkUnconfirmed}
                    disabled={parkUnconfirmedSaving}
                    onChange={(event) => void handleToggleParkUnconfirmed(event.target.checked)}
                  />
                  <span>审批超时或污染守卫拦截时，把发邮件/加日程存为待批准操作（默认开）</span>
                </label>
                <div className="ops-meta dim">
                  开启后：ask 模式审批超时、auto 模式被污染守卫拦下的 mail_send / calendar_add 会存为待批准操作，稍后在「待批准」里批准或拒绝；关闭后恢复原来的拒绝行为。
                </div>
                {parkUnconfirmedError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(parkUnconfirmedError)}
                  </div>
                )}
                {parkUnconfirmedSaved && (
                  <div className="pref-status" role="status">
                    离线待批设置已保存
                  </div>
                )}
              </section>
              <section className="ops-group browser-profile-settings">
                <h3 className="ops-group-title">浏览器持久资料</h3>
                <div className="ops-meta dim">
                  {browserProfile?.persistent
                    ? "已开启 BROWSER_PERSISTENT_PROFILE：使用 DATA_DIR/browser-profile/ 保留登录态（仅当前用户可读）。"
                    : "未开启 BROWSER_PERSISTENT_PROFILE：每次使用临时 profile，退出即删除。"}
                </div>
                {browserProfile?.profileDir && (
                  <div className="ops-meta dim" data-browser-profile-dir>
                    {redactSecrets(browserProfile.profileDir)}
                  </div>
                )}
                <button
                  type="button"
                  onClick={handleClearBrowserProfile}
                  aria-label="清除浏览器持久资料"
                >
                  清除浏览器持久资料
                </button>
                {browserProfileError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(browserProfileError)}
                  </div>
                )}
                {browserProfileCleared && (
                  <div className="pref-status" role="status">
                    浏览器持久资料已清除
                  </div>
                )}
              </section>
              <section className="ops-group usage-settings">
                <h3 className="ops-group-title">用量</h3>
                {usageError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(usageError)}
                  </div>
                )}
                {usage ? (
                  <>
                    {(
                      [
                        {
                          key: "daily",
                          label: "今日",
                          used: usage.dailyUsed,
                          limit: usage.dailyLimit,
                          ratio: usage.dailyRatio,
                        },
                        {
                          key: "monthly",
                          label: "本月",
                          used: usage.monthlyUsed,
                          limit: usage.monthlyLimit,
                          ratio: usage.monthlyRatio,
                        },
                      ] as const
                    ).map((row) => {
                      const pct =
                        row.limit != null
                          ? Math.round((row.used / row.limit) * 100)
                          : row.ratio != null
                            ? Math.round(row.ratio * 100)
                            : null;
                      const width = pct != null ? Math.max(0, Math.min(100, pct)) : 0;
                      return (
                        <div
                          className="usage-row"
                          data-usage-bar={row.key}
                          key={row.key}
                        >
                          <div className="usage-head">
                            <span>{row.label}</span>
                            <span className="usage-numbers">
                              {row.used} / {row.limit != null ? row.limit : "未设置上限"}
                              {pct != null ? `（${pct}%）` : ""}
                            </span>
                          </div>
                          <div
                            className="usage-progress"
                            role="progressbar"
                            aria-label={`${row.label}用量`}
                            aria-valuenow={pct ?? 0}
                            aria-valuemin={0}
                            aria-valuemax={100}
                          >
                            <div
                              className="usage-progress-fill"
                              style={{ width: `${width}%` }}
                              data-level={pct != null && pct >= 80 ? "warn" : "ok"}
                            />
                          </div>
                        </div>
                      );
                    })}
                    <div className="usage-models">
                      {usage.models.length === 0 ? (
                        <div className="ops-meta dim">暂无按模型用量记录。</div>
                      ) : (
                        <table className="usage-model-table">
                          <thead>
                            <tr>
                              <th>模型</th>
                              <th>今日</th>
                              <th>本月</th>
                            </tr>
                          </thead>
                          <tbody>
                            {usage.models.map((row) => (
                              <tr key={row.model}>
                                <td>{redactSecrets(row.model)}</td>
                                <td>{row.dailyUsed}</td>
                                <td>{row.monthlyUsed}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      )}
                    </div>
                    <div className="ops-meta dim">
                      上限通过 .env 的 USAGE_DAILY_LIMIT / USAGE_MONTHLY_LIMIT 配置；达到 80% 时发送一次通知（每天最多一次）。
                    </div>
                  </>
                ) : usageLoading ? (
                  <div className="ops-meta">加载中…</div>
                ) : null}
              </section>
            </div>
    </>
  );
}
