# magpie-agent-personal-agent

把本仓库的 CLI（`personal-agent`，私人助理）作为一个 **agent 插件**接进
[Magpie](https://usemagpie.ai)：Agents 页多出一行「私人助理」，在那里选一个
Magpie 的模型，Magpie 会把模型 id 写进本项目的 `data/config.json`，CLI 下次启动
就按它工作。不改 Magpie 源码。

## 它是怎么工作的

插件只声明「模型存在哪里」，文件由 Magpie 写（官方插件文档「Agent plugins」的契约）：

| 字段 | 值 | 说明 |
| --- | --- | --- |
| `id` | `personal-agent` | Agents 页、`magpie ls`、用量归类里的名字 |
| `name` | `私人助理` | 页面上显示的名称 |
| `bin` / `dir` | `personal-agent` / `D:/私人agent` | 判断「已安装」用 |
| `config` | `D:/私人agent/data/config.json` | Magpie 唯一会改的文件（不存在则创建） |
| `format` | `json` | 配置文件格式 |
| `model` | `default_model` | 模型 id 写在哪个键 |

选中模型后 `data/config.json` 形如：

```json
{
  "default_model": "pdd/deepseek-v4.1-flash-1017"
}
```

CLI 侧的读取优先级（`SPEC-CLI-v3` 5.3，实现在 `agent/config.py: read_persisted_model`）：

1. `.env` / 环境变量 `DEFAULT_MODEL`（人工设置，最高）；
2. 否则 `data/config.json` 的 `default_model`（**本插件写入的值**）；
3. 否则回退 `AGENT_MODEL`。

`/model <id>` 只改当前会话，不回写任何文件；Magpie 断开或选回「自己的模型」时会把
`config.json` 里它写过的键还原。

### 为什么没有 `connect` / `own`

- **没有 `connect`**：按契约，没有 `connect` 的插件「只写模型」——正是这里需要的。
  网关地址、调用方标识（`Authorization: Bearer magpie-personal-agent`）由 CLI 自己的
  `.env` 提供，插件若再写一份会变成两处配置打架。
- **没有 `own`**：`config.json` 里只有 Magpie 写入的模型，没有「用户自己的模型」
  需要并列在选择器里；省略时选择器显示当前模型。

## 安装

Magpie 支持从文件夹或单个文件安装（`magpie plugin add <name | npm | git | path>`）：

```powershell
# 在仓库根目录
magpie plugin add ./magpie-plugin
magpie plugin list                 # 应出现 magpie-agent-personal-agent
magpie ls                          # Agents 列表应出现「私人助理」
```

也可以发布到 npm 后按包名安装（需要公开包名，例如
`@your-scope/magpie-agent-personal-agent`），或 `magpie plugin add ./magpie-plugin/personal-agent.agent.js`
直接指向插件文件。

装好后打开 Magpie 的 **Agents** 页，在「私人助理」一行选一个 Magpie 模型；等价的命令行：

```powershell
magpie personal-agent pdd/deepseek-v4.1-flash-1017
```

随后启动 CLI（`personal-agent`，或 `python main.py`）即按该模型工作；启动日志会出现
`使用持久化默认模型（来自 …\data\config.json）`。

## 卸载 / 还原

```powershell
magpie personal-agent default      # 选回 Agent 自己的模型：Magpie 还原它写过的键
magpie plugin rm magpie-agent-personal-agent
```

断开后 `data/config.json` 里 Magpie 写入的 `default_model` 会被移除（除非该键原本就有），
CLI 回到 `.env` 的 `DEFAULT_MODEL` 或 `AGENT_MODEL`。

## 注意

- `magpie ls` 里若显示 `CLI not found`，说明 `personal-agent` 不在 PATH：把虚拟环境的
  `Scripts` 目录加进 PATH，或直接用打包好的 `personal-agent.exe`。
- **打包态（exe）**：数据目录变成 `%APPDATA%\personal-agent\`，插件里的 `config` 需要改成 `$APPDATA/personal-agent/config.json`（`$VAR` 会被 Magpie 展开）后再安装。
  注意优先级：规格 5.3 规定 `.env` 的 `DEFAULT_MODEL` 高于 `config.json`，而 exe 首启生成的
  `%APPDATA%\personal-agent\.env` 里带 `DEFAULT_MODEL=group/never-stuck`，会盖住 Magpie
  写入的值。所以 exe 用户要先把那行 `DEFAULT_MODEL=` 留空（或删掉），Magpie 的选择才生效；
  这是当前实现的已知限制，未改首启生成逻辑（会变更已验收的 exe 默认行为，需单独决策）。
- 本项目一个数据目录只有一份 `config.json`，同时跑开发态与 exe 需要两份模型选择时，
  复制一份本插件目录、改 `config` 路径即可（`id` 不能重复，顺手改 `id`）。