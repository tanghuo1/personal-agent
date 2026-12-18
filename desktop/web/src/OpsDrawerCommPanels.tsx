// 运维抽屉通信与日期页签组件：邮箱 / 手机端 / 日历 / 监控（从 OpsDrawer.tsx 拆出）。

import { useCalendarTab, useMailTab, useMobileTab, useWatchesTab } from "./OpsDrawerPanelsHooks";
import { MAIL_PROVIDER_LABELS, calendarEventDate, calendarEventTime } from "./OpsDrawerParts";
import { redactSecrets } from "./markdown";

export function MailPanel({o}: { o: ReturnType<typeof useMailTab> }) {
  const { mailPresets, mailPresetsError, mailPresetsLoading, mailName, setMailName, mailProvider, mailUser, setMailUser, mailPass, setMailPass, mailImapHost, setMailImapHost, mailImapPort, setMailImapPort, mailSmtpHost, setMailSmtpHost, mailSmtpPort, setMailSmtpPort, mailSsl, setMailSsl, mailTesting, mailSaving, mailNotice, mailFormError, handleMailProviderChange, handleTestMail, handleSaveMail } = o;
  return (
    <>
            <div className="ops-section" data-mail-wizard>
              <div className="ops-toolbar">
                <span className="ops-meta">
                  添加邮箱账号：授权码只存入系统凭据库，配置里只保存 secret:// 引用。
                </span>
              </div>
              <div className="ops-hint" data-mail-delay-hint>
                发信撤回窗口：环境变量 MAIL_SEND_DELAY_SECONDS（桌面端推荐 30 秒，默认 0 = 立即发送）；
                大于 0 时可在通知和操作记录中撤回待发邮件。
              </div>
              {mailPresetsError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailPresetsError)}
                </div>
              )}
              <div className="ops-group">
                <label className="ops-meta">
                  账号名称
                  <input
                    name="name"
                    className="ops-search"
                    value={mailName}
                    placeholder="例如 163 工作邮箱"
                    onChange={(e) => setMailName(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  服务商
                  <select
                    name="provider"
                    className="ops-search"
                    value={mailProvider}
                    onChange={(e) => handleMailProviderChange(e.target.value)}
                  >
                    <option value="">{mailPresetsLoading ? "加载中…" : "请选择服务商"}</option>
                    {Object.keys(mailPresets ?? {}).map((key) => (
                      <option key={key} value={key}>
                        {MAIL_PROVIDER_LABELS[key] ?? key}
                      </option>
                    ))}
                    <option value="other">其他</option>
                  </select>
                </label>
                {mailProvider && (
                  <div className="ops-hint" data-mail-hint>
                    {mailProvider === "other"
                      ? "填写 IMAP / SMTP 服务器与端口（常用 993 / 465，STARTTLS 用 587）"
                      : mailPresets?.[mailProvider]?.hint ?? ""}
                  </div>
                )}
                <label className="ops-meta">
                  邮箱地址
                  <input
                    name="user"
                    className="ops-search"
                    value={mailUser}
                    placeholder="name@example.com"
                    onChange={(e) => setMailUser(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  授权码
                  <input
                    name="pass"
                    className="ops-search"
                    type="password"
                    value={mailPass}
                    autoComplete="off"
                    onChange={(e) => setMailPass(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  IMAP 服务器
                  <input
                    name="imap_host"
                    className="ops-search"
                    value={mailImapHost}
                    onChange={(e) => setMailImapHost(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  IMAP 端口
                  <input
                    name="imap_port"
                    className="ops-search"
                    value={mailImapPort}
                    onChange={(e) => setMailImapPort(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  SMTP 服务器
                  <input
                    name="smtp_host"
                    className="ops-search"
                    value={mailSmtpHost}
                    onChange={(e) => setMailSmtpHost(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  SMTP 端口
                  <input
                    name="smtp_port"
                    className="ops-search"
                    value={mailSmtpPort}
                    onChange={(e) => setMailSmtpPort(e.target.value)}
                  />
                </label>
                <label className="ops-meta">
                  <input
                    name="ssl"
                    type="checkbox"
                    checked={mailSsl}
                    onChange={(e) => setMailSsl(e.target.checked)}
                  />
                  使用 SSL/TLS
                </label>
              </div>
              <div className="ops-toolbar">
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleTestMail()}
                  disabled={mailTesting}
                >
                  {mailTesting ? "测试中…" : "测试连接"}
                </button>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void handleSaveMail()}
                  disabled={mailSaving}
                >
                  {mailSaving ? "保存中…" : "保存"}
                </button>
              </div>
              {mailFormError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(mailFormError)}
                </div>
              )}
              {mailNotice && (
                <div className="ops-meta" data-mail-notice>
                  {redactSecrets(mailNotice)}
                </div>
              )}
            </div>
    </>
  );
}

export function MobilePanel({o}: { o: ReturnType<typeof useMobileTab> }) {
  const { mobilePair, mobileError, mobileLoading, mobileQr, loadMobilePair } = o;
  return (
    <>
            <div className="ops-section" data-mobile-pair>
              <div className="ops-toolbar">
                <span className="ops-meta">
                  手机端是局域网只读页面：需设置 MOBILE_ENABLED=1 并确保手机与电脑在同一 Tailscale 网络。
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadMobilePair()}
                  disabled={mobileLoading}
                >
                  {mobileLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {mobileError && (
                <div className="ops-error" role="alert" data-mobile-error>
                  {redactSecrets(mobileError)}
                </div>
              )}
              {mobileLoading && !mobilePair && !mobileError && (
                <div className="ops-empty">加载中…</div>
              )}
              {mobilePair && mobileQr && (
                <div className="ops-group">
                  <div className="ops-meta" data-mobile-address>
                    {mobilePair.isTailscale ? "Tailscale 地址" : "访问地址"}：
                    {mobilePair.address}
                  </div>
                  <div className="mobile-qr" data-mobile-qr>
                    <svg
                      role="img"
                      aria-label="手机端配对二维码"
                      data-qr-url={mobilePair.url}
                      viewBox={mobileQr.viewBox}
                      width={220}
                      height={220}
                      shapeRendering="crispEdges"
                    >
                      <rect width="100%" height="100%" fill="#ffffff" />
                      <path d={mobileQr.path} fill="#000000" />
                    </svg>
                  </div>
                  <div className="ops-hint">
                    用手机扫描二维码打开只读手机端（审批仍在手机上操作，敏感信息只在配对链接内）。
                  </div>
                </div>
              )}
            </div>
    </>
  );
}

export function CalendarPanel({o}: { o: ReturnType<typeof useCalendarTab> }) {
  const { calendar, calendarError, calendarLoading, setCalendarWeekOffset, calendarWeek, loadCalendar } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {calendarWeek.label}
                  {calendar
                    ? ` · ${calendar.events.length} 条日程`
                    : calendarLoading
                      ? " · 加载中…"
                      : ""}
                </span>
                <span className="ops-btn-row">
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset((offset) => offset - 1)}
                  >
                    上一周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset(0)}
                  >
                    本周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => setCalendarWeekOffset((offset) => offset + 1)}
                  >
                    下一周
                  </button>
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void loadCalendar()}
                    disabled={calendarLoading}
                  >
                    {calendarLoading ? "刷新中…" : "刷新"}
                  </button>
                </span>
              </div>
              {calendarError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(calendarError)}
                </div>
              )}
              <div className="week-grid">
                {calendarWeek.days.map((day) => {
                  const dayEvents = (calendar?.events ?? []).filter(
                    (event) => calendarEventDate(event.start) === day.key,
                  );
                  return (
                    <section
                      key={day.key}
                      className="week-day"
                      data-calendar-date={day.key}
                    >
                      <h3 className="week-day-title">
                        {day.monthDay} {day.weekday}
                      </h3>
                      {dayEvents.length === 0 ? (
                        <div className="ops-meta dim">无日程</div>
                      ) : (
                        <ul className="task-list">
                          {dayEvents.map((event, index) => (
                            <li
                              key={`${day.key}-${event.id || index}`}
                              className="task-item"
                              data-event-id={event.id}
                            >
                              <div className="task-head">
                                <span className="task-command">
                                  {redactSecrets(event.title || "（无标题）")}
                                </span>
                                <span className="task-status">
                                  {calendarEventTime(event) || "时间未知"}
                                </span>
                              </div>
                              {event.location && (
                                <div className="ops-meta">
                                  {redactSecrets(event.location)}
                                </div>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </section>
                  );
                })}
              </div>
            </div>
    </>
  );
}

export function WatchesPanel({o}: { o: ReturnType<typeof useWatchesTab> }) {
  const { watches, watchesError, watchesLoading, loadWatches } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {watches
                    ? `${watches.watches.length} 个监控项`
                    : watchesLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button
                  type="button"
                  className="ops-btn"
                  onClick={() => void loadWatches()}
                  disabled={watchesLoading}
                >
                  {watchesLoading ? "刷新中…" : "刷新"}
                </button>
              </div>
              {watchesError && (
                <div className="ops-error" role="alert">
                  {redactSecrets(watchesError)}
                </div>
              )}
              {watches && watches.watches.length === 0 && (
                <div className="ops-empty">暂无监控项。</div>
              )}
              <ul className="task-list">
                {watches?.watches.map((item) => (
                  <li key={item.id} className="task-item" data-watch-id={item.id}>
                    <div className="task-head">
                      <span className="task-command">{redactSecrets(item.kind)}</span>
                      <span className="task-status">{item.enabled ? "已启用" : "已停用"}</span>
                    </div>
                    <div className="ops-meta">目标：{redactSecrets(item.target)}</div>
                    {item.note && (
                      <div className="ops-meta">备注：{redactSecrets(item.note)}</div>
                    )}
                    <div className="ops-meta">
                      最近状态：{redactSecrets(item.lastState || "—")}
                      {item.lastChanged ? `（${redactSecrets(item.lastChanged)}）` : ""}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
    </>
  );
}
