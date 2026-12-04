# 私人助理 Agent CLI

命令行私人助理本体。桌面端在 `../desktop/`，它通过 `daemon/` 复用这里的
Agent 能力，但发布物和版本号独立。

## 安装

```powershell
cd D:\私人agent
.\.venv\Scripts\python.exe -m pip install -e cli
```

## 运行

```powershell
.\.venv\Scripts\python.exe cli\main.py
.\.venv\Scripts\python.exe cli\main.py "你好"
```

开发态配置从 `cli/.env` 读取，运行数据在 `cli/data/`；打包态数据在
`%APPDATA%\personal-agent\`。完整说明见仓库根 [README](../README.md)。

## 测试

```powershell
cd cli
..\.venv\Scripts\python.exe -m unittest discover -s tests -q
```
