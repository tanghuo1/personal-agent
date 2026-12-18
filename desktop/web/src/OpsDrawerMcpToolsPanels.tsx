// 运维抽屉 MCP 与工具页签组件（从 OpsDrawer.tsx 拆出）。

import { useMcpTab, useToolsTab } from "./OpsDrawerMcpToolsHooks";
import { MCP_STATUS_LABELS } from "./OpsDrawerParts";
import { redactSecrets } from "./markdown";

export function McpPanel({o}: { o: ReturnType<typeof useMcpTab> }) {
  const { mcp, mcpError, mcpLoading, reloading, mcpServers, mcpServersError, mcpServersLoading, mcpFormName, setMcpFormName, mcpFormTransport, setMcpFormTransport, mcpFormCommand, setMcpFormCommand, mcpFormArgs, setMcpFormArgs, mcpFormUrl, setMcpFormUrl, mcpFormError, mcpFormSaving, mcpTestResults, mcpTesting, handleReload, handleCreateMcpServer, handleDeleteMcpServer, handleTestMcpServer } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <span className="ops-meta">
                  {mcp
                    ? mcp.enabled
                      ? `已启用 · ${mcp.servers.length} 个 server · ${mcp.toolCount} 个工具 · ${mcp.promptCount} 个 prompt`
                      : "未配置 MCP server"
                    : mcpLoading
                      ? "加载中…"
                      : ""}
                </span>
                <button type="button" className="ops-btn" onClick={() => void handleReload()} disabled={reloading}>
                  {reloading ? "重载中…" : "重新加载"}
                </button>
              </div>
              {mcpError && (
                <div className="ops-error" role="alert">
                  {mcpError}
                </div>
              )}
              {mcp && mcp.errors.length > 0 && (
                <ul className="mcp-errors">
                  {mcp.errors.map((line) => (
                    <li key={line}>{redactSecrets(line)}</li>
                  ))}
                </ul>
              )}
              {mcp && mcp.servers.length === 0 && <div className="ops-empty">没有已配置的 MCP server。</div>}
              <ul className="mcp-list">
                {mcp?.servers.map((s) => (
                  <li key={s.name} className="mcp-item" data-status={s.status}>
                    <div className="mcp-head">
                      <span className="mcp-name">{s.name}</span>
                      <span className="mcp-status">{MCP_STATUS_LABELS[s.status] ?? s.status}</span>
                    </div>
                    <div className="mcp-meta">
                      工具 {s.tools.length} · Prompts {s.promptCount}
                    </div>
                    {s.tools.length > 0 && <div className="mcp-tools">工具：{s.tools.join("、")}</div>}
                    {s.prompts.length > 0 && <div className="mcp-tools">prompts：{s.prompts.join("、")}</div>}
                    {s.error && <div className="task-error">{redactSecrets(s.error)}</div>}
                  </li>
                ))}
              </ul>

              <section className="ops-group">
                <h3 className="ops-group-title">Server 配置（mcp.json）</h3>
                {mcpServersError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(mcpServersError)}
                  </div>
                )}
                {mcpServersLoading && !mcpServers && <div className="ops-meta">加载中…</div>}
                {mcpServers && mcpServers.servers.length === 0 && (
                  <div className="ops-empty">还没有配置 server。</div>
                )}
                <ul className="mcp-list">
                  {mcpServers?.servers.map((server) => {
                    const live = mcp?.servers.find((item) => item.name === server.name);
                    const tested = mcpTestResults[server.name];
                    const status = live?.status ?? tested?.status ?? "";
                    const toolCount = live ? live.tools.length : (tested?.toolCount ?? 0);
                    return (
                      <li
                        key={server.name}
                        className="mcp-item"
                        data-status={status}
                        data-server={server.name}
                      >
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(server.name)}</span>
                          <span className="mcp-meta">{server.transport}</span>
                          <span className="mcp-status">
                            {MCP_STATUS_LABELS[status] ?? (status || "未加载")}
                          </span>
                        </div>
                        <div className="mcp-meta">
                          工具 {toolCount}
                          {server.transport === "http" && server.url
                            ? ` · ${redactSecrets(server.url)}`
                            : server.command
                              ? ` · ${redactSecrets(server.command)}`
                              : ""}
                        </div>
                        <div className="checkpoint-form">
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`测试连接 ${server.name}`}
                            onClick={() => void handleTestMcpServer(server.name)}
                            disabled={mcpTesting !== null}
                          >
                            {mcpTesting === server.name ? "测试中…" : "测试连接"}
                          </button>
                          <button
                            type="button"
                            className="ops-btn"
                            aria-label={`删除 ${server.name}`}
                            onClick={() => void handleDeleteMcpServer(server.name)}
                          >
                            删除
                          </button>
                        </div>
                        {tested && (
                          <div
                            className={tested.status === "online" ? "pref-status" : "task-error"}
                            role="status"
                          >
                            {tested.status === "online"
                              ? `online · ${tested.toolCount} 个工具${
                                  tested.tools.length ? `：${tested.tools.join("、")}` : ""
                                }`
                              : `degraded · ${tested.error || "连接失败"}`}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
                <div className="checkpoint-form">
                  <input
                    type="text"
                    value={mcpFormName}
                    onChange={(event) => setMcpFormName(event.target.value)}
                    placeholder="server 名称"
                    aria-label="MCP server 名称"
                  />
                  <select
                    value={mcpFormTransport}
                    onChange={(event) =>
                      setMcpFormTransport(event.target.value === "http" ? "http" : "stdio")
                    }
                    aria-label="MCP transport"
                  >
                    <option value="stdio">stdio</option>
                    <option value="http">http</option>
                  </select>
                  {mcpFormTransport === "stdio" ? (
                    <>
                      <input
                        type="text"
                        value={mcpFormCommand}
                        onChange={(event) => setMcpFormCommand(event.target.value)}
                        placeholder="命令（如 npx）"
                        aria-label="MCP 命令"
                      />
                      <input
                        type="text"
                        value={mcpFormArgs}
                        onChange={(event) => setMcpFormArgs(event.target.value)}
                        placeholder="参数（空格分隔）"
                        aria-label="MCP 参数"
                      />
                    </>
                  ) : (
                    <input
                      type="text"
                      value={mcpFormUrl}
                      onChange={(event) => setMcpFormUrl(event.target.value)}
                      placeholder="https://example.com/mcp"
                      aria-label="MCP URL"
                    />
                  )}
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handleCreateMcpServer()}
                    disabled={mcpFormSaving}
                  >
                    {mcpFormSaving ? "添加中…" : "添加"}
                  </button>
                </div>
                {mcpFormError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(mcpFormError)}
                  </div>
                )}
                <div className="ops-meta">
                  保存后点「重新加载」使新配置生效；删除/新增不会自动重连。
                </div>
              </section>
            </div>
    </>
  );
}

export function ToolsPanel({o}: { o: ReturnType<typeof useToolsTab> }) {
  const { tools, toolsError, toolsLoading, toolsQuery, setToolsQuery, skillInstallSource, setSkillInstallSource, skillInstallPreview, setSkillInstallPreview, skillInstallError, skillInstallNotice, skillInstallBusy, skillRemoving, rules, rulesError, rulesLoading, visibleTools, hasAnyTools, handlePreviewSkillInstall, handleConfirmSkillInstall, handleRemoveSkill } = o;
  return (
    <>
            <div className="ops-section">
              <div className="ops-toolbar">
                <input
                  type="search"
                  className="ops-search"
                  value={toolsQuery}
                  onChange={(e) => setToolsQuery(e.target.value)}
                  placeholder="搜索工具 / skills / prompts"
                  aria-label="搜索工具"
                />
                <span className="ops-meta">
                  {visibleTools
                    ? `${visibleTools.tools.length} 个工具 · ${visibleTools.skills.length} 个 skill · ${visibleTools.prompts.length} 个 prompt`
                    : toolsLoading
                      ? "加载中…"
                      : ""}
                </span>
              </div>
              {toolsError && (
                <div className="ops-error" role="alert">
                  {toolsError}
                </div>
              )}
              {tools && tools.warnings.length > 0 && (
                <ul className="mcp-errors">
                  {tools.warnings.map((line) => (
                    <li key={line}>{redactSecrets(line)}</li>
                  ))}
                </ul>
              )}
              {visibleTools &&
                visibleTools.tools.length + visibleTools.skills.length + visibleTools.prompts.length === 0 && (
                  <div className="ops-empty">
                    {hasAnyTools ? "没有匹配的工具、skills 或 prompts。" : "暂无可用的工具、skills 或 prompts。"}
                  </div>
                )}

              {visibleTools && visibleTools.tools.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">工具</h3>
                  <ul className="task-list">
                    {visibleTools.tools.map((tool) => (
                      <li key={tool.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(tool.name)}</span>
                        </div>
                        {tool.description && (
                          <div className="mcp-tools">{redactSecrets(tool.description)}</div>
                        )}
                        {tool.parameters != null && (
                          <details className="ops-params">
                            <summary>参数 schema</summary>
                            <pre className="ops-rule-body">
                              {redactSecrets(JSON.stringify(tool.parameters, null, 2) ?? "")}
                            </pre>
                          </details>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              <section className="ops-group">
                <h3 className="ops-group-title">Skills</h3>
                <div className="ops-toolbar">
                  <input
                    type="text"
                    className="ops-search"
                    aria-label="技能安装来源"
                    value={skillInstallSource}
                    onChange={(e) => setSkillInstallSource(e.target.value)}
                    placeholder="本地技能文件夹或 https://github.com/owner/repo[/tree/ref/path]"
                  />
                  <button
                    type="button"
                    className="ops-btn"
                    onClick={() => void handlePreviewSkillInstall()}
                    disabled={skillInstallBusy || !skillInstallSource.trim()}
                  >
                    {skillInstallBusy && !skillInstallPreview ? "预览中…" : "预览安装"}
                  </button>
                </div>
                {skillInstallError && (
                  <div className="ops-error" role="alert">
                    {redactSecrets(skillInstallError)}
                  </div>
                )}
                {skillInstallNotice && (
                  <div className="ops-meta">{redactSecrets(skillInstallNotice)}</div>
                )}
                {skillInstallPreview && (
                  <div className="ops-skill-preview">
                    <div className="ops-meta">
                      技能名：{redactSecrets(skillInstallPreview.name)}
                      {skillInstallPreview.description
                        ? ` · 描述：${redactSecrets(skillInstallPreview.description)}`
                        : ""}
                    </div>
                    <div className="ops-meta dim">
                      来源：{redactSecrets(skillInstallPreview.source)}
                      {skillInstallPreview.ref ? ` @ ${skillInstallPreview.ref}` : ""}
                      {` · 共 ${skillInstallPreview.totalSize} 字节`}
                    </div>
                    <ul className="mcp-tools">
                      {skillInstallPreview.files.map((file) => (
                        <li key={file.path}>
                          {redactSecrets(file.path)}（{file.size} 字节）
                        </li>
                      ))}
                    </ul>
                    {skillInstallPreview.overwrite && skillInstallPreview.diff && (
                      <pre className="ops-rule-body">{redactSecrets(skillInstallPreview.diff)}</pre>
                    )}
                    <details className="ops-params" open>
                      <summary>SKILL.md 全文</summary>
                      <pre className="ops-rule-body">{redactSecrets(skillInstallPreview.skillMd)}</pre>
                    </details>
                    <div className="ops-toolbar">
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => void handleConfirmSkillInstall()}
                        disabled={skillInstallBusy}
                      >
                        {skillInstallBusy
                          ? "安装中…"
                          : skillInstallPreview.overwrite
                            ? "确认覆盖安装"
                            : "确认安装"}
                      </button>
                      <button
                        type="button"
                        className="ops-btn"
                        onClick={() => setSkillInstallPreview(null)}
                        disabled={skillInstallBusy}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
                {visibleTools && visibleTools.skills.length > 0 && (
                  <ul className="task-list">
                    {visibleTools.skills.map((skill) => (
                      <li key={skill.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(skill.name)}</span>
                          {skill.source && (
                            <span className="ops-source">来源：{redactSecrets(skill.source)}</span>
                          )}
                          {skill.origin && (
                            <span className="ops-meta dim">
                              安装来源：{redactSecrets(skill.origin)}
                              {skill.ref ? ` @ ${skill.ref}` : ""}
                            </span>
                          )}
                          {skill.source === "user" && (
                            <button
                              type="button"
                              className="ops-btn"
                              onClick={() => void handleRemoveSkill(skill.name)}
                              disabled={skillRemoving === skill.name}
                            >
                              {skillRemoving === skill.name ? "移除中…" : "移除"}
                            </button>
                          )}
                        </div>
                        {skill.description && (
                          <div className="mcp-tools">{redactSecrets(skill.description)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {visibleTools && visibleTools.prompts.length > 0 && (
                <section className="ops-group">
                  <h3 className="ops-group-title">Prompts</h3>
                  <ul className="task-list">
                    {visibleTools.prompts.map((prompt) => (
                      <li key={prompt.name} className="mcp-item">
                        <div className="mcp-head">
                          <span className="mcp-name">{redactSecrets(prompt.name)}</span>
                          {prompt.source && (
                            <span className="ops-source">来源：{redactSecrets(prompt.source)}</span>
                          )}
                        </div>
                        {prompt.description && (
                          <div className="mcp-tools">{redactSecrets(prompt.description)}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              <section className="ops-group">
                <details className="ops-rules">
                  <summary>项目规则{rules ? `（${rules.files.length}）` : ""}</summary>
                  {rulesError && (
                    <div className="ops-error" role="alert">
                      {rulesError}
                    </div>
                  )}
                  {rulesLoading && !rules && <div className="ops-meta">加载中…</div>}
                  {rules && rules.warnings.length > 0 && (
                    <ul className="mcp-errors">
                      {rules.warnings.map((line) => (
                        <li key={line}>{redactSecrets(line)}</li>
                      ))}
                    </ul>
                  )}
                  {rules && rules.files.length === 0 && (
                    <div className="ops-empty">未发现项目规则文件。</div>
                  )}
                  {rules?.files.map((file) => (
                    <article key={file.path || file.name} className="ops-rule">
                      <div className="ops-rule-head">
                        <span className="mcp-name">{redactSecrets(file.name)}</span>
                        {file.path && (
                          <span className="ops-path" title={file.path}>
                            {redactSecrets(file.path)}
                          </span>
                        )}
                      </div>
                      <pre className="ops-rule-body">
                        {file.content ? redactSecrets(file.content) : "（空文件）"}
                      </pre>
                    </article>
                  ))}
                </details>
              </section>
            </div>
    </>
  );
}
