// 运维抽屉 MCP 与工具/技能/规则页签的状态与操作（从 OpsDrawer.tsx 拆出）。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  confirmSkillInstall, createMcpServer, deleteMcpServer, fetchMcp, fetchMcpServers, fetchRules, fetchTools, previewSkillInstall, reloadMcp, removeSkill, testMcpServer,
  type McpServerTestResult, type McpServersPayload, type McpStatus, type RulesPayload, type SkillInstallPreview, type ToolsPayload,
} from "./ops";
import { type OpsTab } from "./OpsDrawerParts";
import type { ConnectionInfo } from "./protocol";

export function useMcpTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [mcp, setMcp] = useState<McpStatus | null>(null);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [mcpLoading, setMcpLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const mcpAbortRef = useRef<AbortController | null>(null);

  // P4-4：mcp.json 的 server 配置管理与单 server 连接测试。
  const [mcpServers, setMcpServers] = useState<McpServersPayload | null>(null);
  const [mcpServersError, setMcpServersError] = useState<string | null>(null);
  const [mcpServersLoading, setMcpServersLoading] = useState(false);
  const mcpServersAbortRef = useRef<AbortController | null>(null);
  const [mcpFormName, setMcpFormName] = useState("");
  const [mcpFormTransport, setMcpFormTransport] = useState<"stdio" | "http">("stdio");
  const [mcpFormCommand, setMcpFormCommand] = useState("");
  const [mcpFormArgs, setMcpFormArgs] = useState("");
  const [mcpFormUrl, setMcpFormUrl] = useState("");
  const [mcpFormError, setMcpFormError] = useState<string | null>(null);
  const [mcpFormSaving, setMcpFormSaving] = useState(false);
  const [mcpTestResults, setMcpTestResults] = useState<Record<string, McpServerTestResult>>({});
  const [mcpTesting, setMcpTesting] = useState<string | null>(null);

  const loadMcp = useCallback(async () => {
    mcpAbortRef.current?.abort();
    const controller = new AbortController();
    mcpAbortRef.current = controller;
    setMcpLoading(true);
    const result = await fetchMcp(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMcpLoading(false);
    if (result.data) {
      setMcp(result.data);
      setMcpError(null);
    } else if (result.error) {
      setMcpError(result.error);
    }
  }, [conn]);

  const loadMcpServers = useCallback(async () => {
    mcpServersAbortRef.current?.abort();
    const controller = new AbortController();
    mcpServersAbortRef.current = controller;
    setMcpServersLoading(true);
    const result = await fetchMcpServers(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMcpServersLoading(false);
    if (result.data) {
      setMcpServers(result.data);
      setMcpServersError(null);
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  }, [conn]);

  // MCP 页签：每次切入拉一次状态与 mcp.json 配置。
  useEffect(() => {
    if (tab === "mcp") {
      void loadMcp();
      void loadMcpServers();
    } else {
      mcpAbortRef.current?.abort();
      mcpServersAbortRef.current?.abort();
    }
  }, [tab, loadMcp, loadMcpServers]);

  const handleReload = async () => {
    if (reloading) return;
    setReloading(true);
    const result = await reloadMcp(conn);
    setReloading(false);
    if (result.data) {
      setMcp(result.data);
      setMcpError(null);
    } else if (result.error) {
      setMcpError(result.error);
    }
  };

  const handleCreateMcpServer = async () => {
    if (mcpFormSaving) return;
    const name = mcpFormName.trim();
    if (!name) {
      setMcpFormError("请填写 server 名称");
      return;
    }
    const stdio = mcpFormTransport === "stdio";
    if (stdio && !mcpFormCommand.trim()) {
      setMcpFormError("请填写 stdio 命令");
      return;
    }
    if (!stdio && !mcpFormUrl.trim()) {
      setMcpFormError("请填写 http URL");
      return;
    }
    setMcpFormSaving(true);
    setMcpFormError(null);
    const result = await createMcpServer(
      conn,
      stdio
        ? {
            name,
            transport: "stdio",
            command: mcpFormCommand.trim(),
            args: mcpFormArgs.split(/\s+/).filter(Boolean),
          }
        : { name, transport: "http", url: mcpFormUrl.trim() },
    );
    setMcpFormSaving(false);
    if (result.data) {
      setMcpFormName("");
      setMcpFormCommand("");
      setMcpFormArgs("");
      setMcpFormUrl("");
      await loadMcpServers();
    } else if (result.error) {
      setMcpFormError(result.error);
    }
  };

  const handleDeleteMcpServer = async (name: string) => {
    const result = await deleteMcpServer(conn, name);
    if (result.data) {
      setMcpTestResults((prev) => {
        const next = { ...prev };
        delete next[name];
        return next;
      });
      await loadMcpServers();
      await loadMcp();
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  };

  const handleTestMcpServer = async (name: string) => {
    if (mcpTesting !== null) return;
    setMcpTesting(name);
    setMcpServersError(null);
    const result = await testMcpServer(conn, name);
    setMcpTesting(null);
    if (result.data) {
      setMcpTestResults((prev) => ({ ...prev, [name]: result.data! }));
    } else if (result.error) {
      setMcpServersError(result.error);
    }
  };

  useEffect(() => () => {
    mcpAbortRef.current?.abort();
    mcpServersAbortRef.current?.abort();
  }, []);

  return { mcp, setMcp, mcpError, setMcpError, mcpLoading, setMcpLoading, reloading, setReloading, mcpAbortRef, mcpServers, setMcpServers, mcpServersError, setMcpServersError, mcpServersLoading, setMcpServersLoading, mcpServersAbortRef, mcpFormName, setMcpFormName, mcpFormTransport, setMcpFormTransport, mcpFormCommand, setMcpFormCommand, mcpFormArgs, setMcpFormArgs, mcpFormUrl, setMcpFormUrl, mcpFormError, setMcpFormError, mcpFormSaving, setMcpFormSaving, mcpTestResults, setMcpTestResults, mcpTesting, setMcpTesting, loadMcp, loadMcpServers, handleReload, handleCreateMcpServer, handleDeleteMcpServer, handleTestMcpServer };
}

export function useToolsTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [tools, setTools] = useState<ToolsPayload | null>(null);
  const [toolsError, setToolsError] = useState<string | null>(null);
  const [toolsLoading, setToolsLoading] = useState(false);
  const [toolsQuery, setToolsQuery] = useState("");
  const toolsAbortRef = useRef<AbortController | null>(null);
  // F4：技能安装（预览 → 用户确认 → 落盘）与移除。
  const [skillInstallSource, setSkillInstallSource] = useState("");
  const [skillInstallPreview, setSkillInstallPreview] = useState<SkillInstallPreview | null>(null);
  const [skillInstallError, setSkillInstallError] = useState<string | null>(null);
  const [skillInstallNotice, setSkillInstallNotice] = useState<string | null>(null);
  const [skillInstallBusy, setSkillInstallBusy] = useState(false);
  const [skillRemoving, setSkillRemoving] = useState<string | null>(null);

  const [rules, setRules] = useState<RulesPayload | null>(null);
  const [rulesError, setRulesError] = useState<string | null>(null);
  const [rulesLoading, setRulesLoading] = useState(false);
  const rulesAbortRef = useRef<AbortController | null>(null);

  const visibleTools = useMemo(() => {
    if (!tools) return null;
    const query = toolsQuery.trim().toLowerCase();
    if (!query) return tools;
    const match = (name: string, description: string, source = "") =>
      `${name}\n${description}\n${source}`.toLowerCase().includes(query);
    return {
      tools: tools.tools.filter((tool) => match(tool.name, tool.description)),
      skills: tools.skills.filter((skill) => match(skill.name, skill.description, skill.source)),
      prompts: tools.prompts.filter((prompt) => match(prompt.name, prompt.description, prompt.source)),
      warnings: tools.warnings,
    };
  }, [tools, toolsQuery]);

  const hasAnyTools = tools
    ? tools.tools.length + tools.skills.length + tools.prompts.length > 0
    : false;

  // 工具页签：切入时并行拉取工具清单与项目规则；离开时中止。
  useEffect(() => {
    if (tab !== "tools") {
      toolsAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    toolsAbortRef.current = controller;
    setToolsLoading(true);
    void fetchTools(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setToolsLoading(false);
      if (result.data) {
        setTools(result.data);
        setToolsError(null);
      } else if (result.error) {
        setToolsError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  useEffect(() => {
    if (tab !== "tools") {
      rulesAbortRef.current?.abort();
      return;
    }
    const controller = new AbortController();
    rulesAbortRef.current = controller;
    setRulesLoading(true);
    void fetchRules(conn, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setRulesLoading(false);
      if (result.data) {
        setRules(result.data);
        setRulesError(null);
      } else if (result.error) {
        setRulesError(result.error);
      }
    });
    return () => controller.abort();
  }, [tab, conn]);

  // F4：预览技能安装（POST /api/skills/install；只读，不落盘）。
  const handlePreviewSkillInstall = async () => {
    const source = skillInstallSource.trim();
    if (!source || skillInstallBusy) return;
    setSkillInstallBusy(true);
    setSkillInstallError(null);
    setSkillInstallNotice(null);
    const result = await previewSkillInstall(conn, source);
    setSkillInstallBusy(false);
    if (result.data) {
      setSkillInstallPreview(result.data);
    } else {
      setSkillInstallPreview(null);
      if (result.error) setSkillInstallError(result.error);
    }
  };

  // F4：用户确认后才真正安装（POST /api/skills/install/confirm）。
  const handleConfirmSkillInstall = async () => {
    if (!skillInstallPreview || skillInstallBusy) return;
    setSkillInstallBusy(true);
    setSkillInstallError(null);
    const result = await confirmSkillInstall(conn, skillInstallPreview.token);
    setSkillInstallBusy(false);
    if (result.data?.ok) {
      setSkillInstallPreview(null);
      setSkillInstallSource("");
      setSkillInstallNotice(`已安装技能 ${result.data.name}`);
      const refreshed = await fetchTools(conn);
      if (refreshed.data) {
        setTools(refreshed.data);
        setToolsError(null);
      } else if (refreshed.error) {
        setToolsError(refreshed.error);
      }
    } else if (result.error) {
      setSkillInstallError(result.error);
    }
  };

  // F4：移除用户目录下已安装的技能（POST /api/skills/remove）。
  const handleRemoveSkill = async (name: string) => {
    if (skillRemoving) return;
    setSkillRemoving(name);
    setSkillInstallError(null);
    setSkillInstallNotice(null);
    const result = await removeSkill(conn, name);
    setSkillRemoving(null);
    if (result.data?.ok) {
      setSkillInstallNotice(`已移除技能 ${result.data.name}`);
      const refreshed = await fetchTools(conn);
      if (refreshed.data) {
        setTools(refreshed.data);
        setToolsError(null);
      } else if (refreshed.error) {
        setToolsError(refreshed.error);
      }
    } else if (result.error) {
      setSkillInstallError(result.error);
    }
  };

  useEffect(() => () => {
    toolsAbortRef.current?.abort();
    rulesAbortRef.current?.abort();
  }, []);

  return { tools, setTools, toolsError, setToolsError, toolsLoading, setToolsLoading, toolsQuery, setToolsQuery, toolsAbortRef, skillInstallSource, setSkillInstallSource, skillInstallPreview, setSkillInstallPreview, skillInstallError, setSkillInstallError, skillInstallNotice, setSkillInstallNotice, skillInstallBusy, setSkillInstallBusy, skillRemoving, setSkillRemoving, rules, setRules, rulesError, setRulesError, rulesLoading, setRulesLoading, rulesAbortRef, visibleTools, hasAnyTools, handlePreviewSkillInstall, handleConfirmSkillInstall, handleRemoveSkill };
}
