"""桌面 daemon：本地 WebSocket 服务与协议层（与 ``cli`` 平级）。

依赖方向：``daemon → agent``；daemon 不导入 ``cli``，避免把 TUI 假设带进
无窗口进程。协议定义见 :mod:`daemon.protocol`。
"""
