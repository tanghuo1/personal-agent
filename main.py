"""命令行入口（规格 8.1 / 8.3）。

本文件只做转发：把参数交给 :func:`cli.app.run`，并把返回的退出码交给进程。
交互循环、一次性模式与命令分发都在 ``cli`` 包内完成。
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """启动 CLI，返回进程退出码。

    参数：argv 为命令行参数（默认取 ``sys.argv[1:]``）。
    返回：0 正常结束；1 处理失败。
    """
    from cli.app import run

    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
