# 发布约定

仓库里有两个独立发布物，标签、版本文件和 CI 都分开。

| 形态 | 版本文件 | 标签 | Release 资产 | 构建 |
|---|---|---|---|---|
| 桌面端 | `desktop/app/package.json` | `desktop-v<version>` | Setup、Portable、`.blockmap`、`latest.yml` | `.github/workflows/ci.yml` |
| CLI | `cli/pyproject.toml` | `cli-v<version>` | `PersonalAgent-CLI-cli-v<version>-windows-x64.zip` | `.github/workflows/cli.yml` |

## 桌面端

1. 修改 `desktop/app/package.json` 的 `version`。
2. 提交后打标签：`git tag desktop-v0.1.13 && git push origin desktop-v0.1.13`。
3. CI 构建 Electron 安装包并创建 Release，上传 `latest.yml`、安装包与 blockmap。
4. 已安装客户端靠 `latest.yml` 检查更新，只认**正式 Release**；预发布版本标签含 `-` 时会标为 prerelease。

## CLI

1. 修改 `cli/pyproject.toml` 的 `version`。
2. 提交后打标签：`git tag cli-v0.1.10 && git push origin cli-v0.1.10`。
3. CI 跑 CLI 测试和 PyInstaller，上传 Windows onedir zip。
4. CLI 不参与 electron-updater，也不会出现在桌面端的 `latest.yml` 里。

## 历史标签

`v0.1.0`、`v0.1.1`、`v0.1.2` 是拆分前的桌面端发布，保留不动。新版本不要再用
裸 `v*` 标签，避免和 CLI 版本混淆。

## 代码签名（L8，仅文档）

当前内部构建未签名，Windows SmartScreen 可能拦截；公开分发前应做代码签名。
仓库根目录已有 MIT 许可证（持续项 L10），满足下面两条路线的开源前提。CI 的
`desktop` job 已预留可选签名环境变量：未配置 secret 时按未签名构建，仍须成功。

### 路线一：SignPath Foundation（免费，适合开源项目）

1. 前提：仓库公开、带 OSI 认可的开源许可证（当前为根目录 `LICENSE`，MIT），
   并在仓库页面保留许可证可见。
2. 到 https://signpath.io 注册，申请 SignPath Foundation 免费方案；提交仓库
   URL、许可证与发布物说明，等待人工审核（通常需要数个工作日）。
3. 审核通过后安装 SignPath GitHub App，在 SignPath 创建 Project 与 Signing
   Policy；在 GitHub 仓库 Secrets/Variables 中保存
   `SIGNPATH_API_TOKEN`、`SIGNPATH_ORGANIZATION_ID`、`SIGNPATH_PROJECT_SLUG`、
   `SIGNPATH_SIGNING_POLICY_SLUG`（变量名可按实际配置调整）。
4. 在 `.github/workflows/ci.yml` 的 `desktop` job 构建安装包后增加
   `signpath/github-action-submit-signing-request` 步骤，对 `*.exe` 提交签名请求，
   再上传签名后的产物到 Release。该步骤目前在仓库中**尚未接入**，需人工按
   SignPath 控制台给出的最新模板配置。
5. 限制：仅开源项目可申请；私有仓库、商业分发或需要自定义时间戳策略时不适用。

### 路线二：Azure Trusted Signing（付费，适合任意仓库/正式发布）

1. 前提：拥有 Azure 订阅，在 Azure Portal 创建 Trusted Signing Account、
   Certificate Profile（需完成组织/个人身份验证），并注册 Entra ID 应用。
2. 在 GitHub 仓库 Secrets 中配置：
   - `AZURE_TENANT_ID`、`AZURE_CLIENT_ID`、`AZURE_CLIENT_SECRET`（或改用 OIDC 联邦凭据）；
   - `AZURE_CODE_SIGNING_ENDPOINT`（如 `https://weu.codesigning.azure.net`）；
   - `AZURE_CODE_SIGNING_ACCOUNT_NAME`、`AZURE_CERTIFICATE_PROFILE_NAME`。
3. `.github/workflows/ci.yml` 的 `desktop` job 已经把上述 secret 映射为
   `PA_AZURE_ENDPOINT`、`PA_AZURE_CODE_SIGNING_ACCOUNT`、
   `PA_AZURE_CERTIFICATE_PROFILE` 传给 `scripts/build_desktop.py`；脚本/打包链
   需人工确认已实际调用签名工具（Trusted Signing 的 `sign` CLI 或
   electron-builder 的 `signtoolOptions`）并在签名失败时让构建失败，而不是静默输出未签名包。
4. 也可沿用已有 OV/EV 证书路线：配置 `CSC_LINK` + `CSC_KEY_PASSWORD`
   后 electron-builder 直接签名。
5. 验证：下载 Release 安装包，右键属性「数字签名」应显示有效签名；或运行
   `Get-AuthenticodeSignature .\PersonalAgent-Setup-<version>.exe`。

## 待人工（L8 代码签名）

- [ ] 选择路线：SignPath Foundation（免费，仅开源）或 Azure Trusted Signing（付费，正式分发）。
- [ ] SignPath：注册账号、提交开源项目审核、安装 GitHub App、配置签名 secrets 与 workflow 步骤。
- [ ] Azure Trusted Signing：创建账号与证书配置、完成身份验证、写入 GitHub secrets、
      确认 `scripts/build_desktop.py` 实际执行签名并在失败时中断构建。
- [ ] 签一次 `desktop-v*` 预发布标签，人工在 Windows 上验证安装包签名与 SmartScreen 表现。

