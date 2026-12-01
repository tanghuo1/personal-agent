// 插件自检：不依赖 magpie，纯 node 运行。
//   node --test personal-agent.test.mjs
import assert from "node:assert/strict"
import { test } from "node:test"
import { existsSync, readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"

import { agent } from "./personal-agent.agent.js"

const here = dirname(fileURLToPath(import.meta.url))

test("package.json 声明了 magpie.agent，且文件存在", () => {
  const pkg = JSON.parse(readFileSync(resolve(here, "package.json"), "utf8"))
  assert.equal(pkg.type, "module")
  assert.equal(typeof pkg.magpie?.agent, "string")
  assert.ok(existsSync(resolve(here, pkg.magpie.agent)), "package.json 指向的 agent 文件不存在")
})

test("agent 描述满足 magpie 的 agent 字段要求", () => {
  assert.equal(agent.id, "personal-agent")
  // id 只能是这些字符（magpie 的规则）
  assert.match(agent.id, /^[a-z0-9._-]+$/)
  assert.equal(agent.name, "私人助理")
  assert.equal(agent.bin, "personal-agent")
  assert.equal(agent.format, "json")
  assert.equal(agent.model, "default_model")
  // 必须是绝对路径或 ~/$VAR 形式，magpie 才会去写
  assert.match(agent.config, /^([A-Za-z]:[\\/]|~|\$)/)
  assert.ok(agent.config.endsWith("config.json"))
  assert.match(agent.dir, /^([A-Za-z]:[\\/]|~|\$)/)
})

test("沙箱契约：agent 文件不 import 任何外部模块（含 node: 内置模块）", () => {
  // magpie 把 agent 文件当 moejs 模块跑：只能引用同目录的文件。
  // 出现 `import ... from "node:fs"` 或 require() 会让整个插件加载失败：
  //   agent plugin ... didn't load: cannot resolve module "node:fs"
  // 注释里可以提到 node:fs（那是说明文字），所以要先去注释再扫代码。
  const source = readFileSync(resolve(here, "personal-agent.agent.js"), "utf8")
  const code = source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "")
  assert.equal(code.includes("node:"), false, "agent 插件不能引用 node: 内置模块")
  const offenders = [...code.matchAll(/\b(?:require\s*\(|import\s*[\s\S]{0,80}?from\s+["'][^"']+["']|import\s*\()/g)].map(
    (m) => m[0],
  )
  assert.deepEqual(offenders, [], `agent 插件里只允许直接导出对象、不能有 import/require：${offenders.join(", ")}`)
  // 沙箱里也没有 process（裸写 process.env.X 会 ReferenceError），
  // 所以用到 process 就必须先用 typeof 探测。
  if (code.includes("process.env")) {
    assert.ok(
      code.includes("typeof process"),
      "沙箱里没有 process：读环境变量前必须用 typeof process 探测",
    )
  }
})

test("dir 只由 PERSONAL_AGENT_DIR 覆盖，默认写死本机安装目录", () => {
  // 沙箱里拿不到 node:path，所以不做 PATH 探测：默认值必须是字面量绝对路径。
  assert.equal(agent.dir, process.env.PERSONAL_AGENT_DIR || "D:/私人agent")
  assert.match(agent.dir, /^([A-Za-z]:[\\/]|\$)/, "dir 应为盘符绝对路径或 $VAR")
})

test("不写网关配置：本插件只让 magpie 写模型这一个键", () => {
  // 网关地址与调用方标识来自 CLI 自己的 .env，插件不覆盖它们。
  assert.equal(agent.config.includes(".env"), false)
  assert.equal(agent.model, "default_model")
})