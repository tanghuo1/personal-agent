// 私人助理（personal-agent）作为 magpie 的 agent 插件。
//
// 契约（magpie 官方插件文档「Agent plugins」＋社区 packages/agent-agy、
// packages/opencodereview 两个实例）：package.json 用
// `"magpie": { "agent": "./personal-agent.agent.js" }` 声明本文件；本文件导出
// `agent` 描述对象，magpie 自己负责按 `config` + `format` + `model` 把选中的
// 模型写进配置文件，并在断开时还原原值。
//
// 本 CLI 的约定（对应 SPEC-CLI-v3 5.3）：
//   - 持久化模型文件是数据目录下的 config.json，字段 `default_model`；
//   - 优先级：.env 的 DEFAULT_MODEL（人工设置，最高）→ config.json 的
//     default_model（本插件写入）→ AGENT_MODEL（兼容回退）；
//   - `/model` 只改会话内存，不回写这个文件。
//
// 配置文件写在哪：固定写应用数据目录 `%APPDATA%\personal-agent\config.json`
// （写法 `~/AppData/Roaming/personal-agent/config.json`，与官方插件的 `~` 形式
// 一致）。这样开发态 CLI（DATA_DIR=仓库 data/）与打包好的 exe（DATA_DIR 就是
// 应用数据目录）都能读到同一份模型选择；CLI 侧读取顺序是
// `.env DEFAULT_MODEL` → `DATA_DIR/config.json` → `%APPDATA%/personal-agent/config.json`。
//
// 所以这里**不需要** `connect`：magpie 只会写 `model` 指向的 `default_model`
// 这一个键，而网关地址与调用方标识由 CLI 自己的 .env 提供（GET /models、
// /usage 都带 Authorization: Bearer magpie-<MAGPIE_CALLER_ID>）。
// 也不导出 `own`：config.json 里只有 magpie 写入的模型，没有“用户自己的模型”
// 需要在选择器里并列；省略 `own` 时选择器显示当前模型，正好符合预期。
//
// `dir` 不再写死本机路径（REVIEW-v7 P2-1）：判断“CLI 在位”以 `bin`（PATH 中的
// personal-agent）为主，`dir` 只作兜底目录。取值顺序：环境变量
// PERSONAL_AGENT_DIR → PATH 中 personal-agent 所在目录 → `~`（家目录占位）。
// 契约要求 `dir` 是绝对路径或 ~/$VAR 形式，所以兜底用 `~` 而不是空串。
import { existsSync } from "node:fs"
import { delimiter, join } from "node:path"

// 可执行文件名（与 package.json 的 magpie.agent 契约一致）。
const BIN_NAME = "personal-agent"
// Windows 上按 PATHEXT 常见后缀探测；其它平台只需无后缀一项。
const BIN_EXTENSIONS = ["", ".exe", ".cmd", ".bat"]

// 在 PATH 中找 personal-agent，返回它所在目录；找不到返回空串。
function resolveBinDir(bin) {
  const pathValue = process.env.PATH || process.env.Path || ""
  for (const rawEntry of pathValue.split(delimiter)) {
    // PATH 条目可能带引号（Windows 常见），去掉后再探测。
    const dir = rawEntry.trim().replace(/^"|"$/g, "")
    if (!dir) continue
    for (const ext of BIN_EXTENSIONS) {
      if (existsSync(join(dir, bin + ext))) return dir
    }
  }
  return ""
}

export const agent = {
  id: "personal-agent",
  name: "私人助理",
  // 命令与安装目录：`personal-agent` 由 `pip install -e .` 装进虚拟环境的
  // Scripts 目录（或直接跑打包好的 personal-agent.exe）。
  bin: BIN_NAME,
  dir: process.env.PERSONAL_AGENT_DIR || resolveBinDir(BIN_NAME) || "~",
  // magpie 只改这个文件；用 `~` 形式（官方插件同样用 `~`）指向应用数据目录，
  // 开发态与 exe 共用同一份模型选择。
  config: "~/AppData/Roaming/personal-agent/config.json",
  format: "json",
  // 点号路径：写成 "llm.model" 这类嵌套键也可以，本 CLI 读的是顶层键。
  model: "default_model",
  notice:
    "私人助理在启动时读取 %APPDATA%\\personal-agent\\config.json 的 default_model：重启 personal-agent 后生效；/model 仍可在会话内临时切换，不回写配置。",
}