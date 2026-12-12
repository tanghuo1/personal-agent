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
