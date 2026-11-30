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
// 所以这里**不需要** `connect`：magpie 只会写 `model` 指向的 `default_model`
// 这一个键，而网关地址与调用方标识由 CLI 自己的 .env 提供（GET /models、
// /usage 都带 Authorization: Bearer magpie-<MAGPIE_CALLER_ID>）。
// 也不导出 `own`：config.json 里只有 magpie 写入的模型，没有“用户自己的模型”
// 需要在选择器里并列；省略 `own` 时选择器显示当前模型，正好符合预期。
export const agent = {
  id: "personal-agent",
  name: "私人助理",
  // 命令与安装目录：`personal-agent` 由 `pip install -e .` 装进虚拟环境的
  // Scripts 目录（或直接跑打包好的 personal-agent.exe）。
  bin: "personal-agent",
  dir: "D:/私人agent",
  // magpie 只改这个文件；开发态数据目录是仓库的 data/。
  config: "D:/私人agent/data/config.json",
  format: "json",
  // 点号路径：写成 "llm.model" 这类嵌套键也可以，本 CLI 读的是顶层键。
  model: "default_model",
  notice:
    "私人助理在启动时读取 data/config.json 的 default_model：重启 personal-agent 后生效；/model 仍可在会话内临时切换，不回写配置。",
}