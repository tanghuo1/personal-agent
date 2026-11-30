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

test("不写网关配置：本插件只让 magpie 写模型这一个键", () => {
  // 网关地址与调用方标识来自 CLI 自己的 .env，插件不覆盖它们。
  assert.equal(agent.config.includes(".env"), false)
  assert.equal(agent.model, "default_model")
})