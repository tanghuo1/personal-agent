# Desktop

Electron 桌面端，由两层组成：

```
desktop/
├── app/     # Electron 主进程、托盘、自动更新、打包配置
└── web/     # Vite Web UI，由本地 daemon 提供静态文件
```

桌面端复用 `../cli/` 里的 Python Agent 与 daemon，但版本号、构建脚本和
GitHub Release 都独立：

- 版本：`app/package.json`
- 构建：`../.venv/Scripts/python.exe ../scripts/build_desktop.py`
- 发布标签：`desktop-v<version>`，见 [../RELEASES.md](../RELEASES.md)
- 详细说明：[app/README.md](app/README.md)

Web UI 单独构建和测试：

```powershell
cd web
npm install
npm run build
npm test
```
