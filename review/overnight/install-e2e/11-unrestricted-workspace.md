# 全盘工作区（unrestricted workspace）

日期：2026-12-10
触发：所有者实测发现工具被限制在「文档/Personal Agent」，无法访问其它盘符；期望与主 agent 对齐（全盘可访问）。

## 开关

- `config.json` → `{"workspace": "*"}`（**仅打包态**读取，且只读主数据目录那一份）
- 或环境变量 `AGENT_WORKSPACE=*`（开发态/打包态都生效）
- 通配值：`*` / `unrestricted` / `any` / `all`
- 显式设置具体目录的 `AGENT_WORKSPACE` 优先，并抑制 config.json 的同名开关

## 语义

| 项 | 受限模式（默认） | 全盘模式 |
|---|---|---|
| 可访问范围 | workspace 根内 | 整机 |
| `..` 穿越 | 拒绝 | **仍拒绝** |
| symlink / junction | 拒绝 | **仍拒绝** |
| 权限模式闸门（readonly/ask/auto） | 生效 | **仍生效** |
| shell cwd / UI 显示 | 工作区根 | 真实目录（`workspace_base()`），不是盘符根 |

## 实现要点

- `config.workspace_unrestricted()`：判定开关。
- `config.workspace_root()`：全盘模式下返回盘符根，供 containment 使用。
- `config.workspace_base()`：真实工作目录（shell cwd、UI、project rules）；受限模式下委托回 `workspace_root()`，保持既有语义。
- 六个工具（file_tools / file_reader / patch / ooxml / attachment / shell）在放开 inside 检查时，**先按词法逐级拒绝链接**再 `resolve()`。

## 探针发现并修复的漏洞

放开 `is_relative_to` 后，`resolve()` 会跟随 junction 把目标折叠到树外，导致「穿过 junction 写到任意位置」被放行。探针（mklink /J → 写外部）实证后，改为词法先行检查链接；修复后同一探针被拒绝且外部无文件。

## 验证

- CLI 全量：**1430 discovered / 1430 ran / 1429 passed / 1 skipped / 0 failures / 0 errors**
  （唯一 skip：`test_symlink_rejected`，Windows 无 symlink 权限）
- 新增用例 5 条：跨盘读、跨盘写、`..` 仍拒、junction 读写双拒、关闭开关后恢复受限
- Web 170/170、Electron 38/38、`node --check main.mjs` 通过
- 装好的日用版本实测（真实模型 + 真实工具）：
  `list_dir E:\AI` → 193 条；`read_file C:\Windows\win.ini` → 首行 `; for 16-bit app support`
- diagnostics：`source: unrestricted`、`writable: true`

## 候选

- 安装包 SHA-256：`f517315ec1c76dd896a1f9c5af7405aaddb06eb181f0849ad13afe3d0aacb3ca`
- size：112,994,995 bytes，NotSigned（所有者接受自用）
