"""命令行交互层（规格 CLI v2 2.1 / 3.6）。

模块划分：
- ``cli.app``：程序入口、交互循环、一次性命令模式、异常兜底。
- ``cli.commands``：斜杠命令的具体处理。
- ``cli.render``：状态栏、工具结果摘要、颜色开关与文本格式化。

本包只负责收发、格式化与命令分发；模型调用、记忆读写、工具执行都留在
``agent`` / ``tools`` 内核层。
"""

from __future__ import annotations

__all__ = ["app", "commands", "render"]
