"""命令行入口（规格 8.1 / 8.3）。

默认把参数交给 :func:`cli.app.run`；``serve`` 子命令启动桌面 daemon。
交互循环、一次性模式与命令分发都在 ``cli`` 包内完成。
"""

from __future__ import annotations

import argparse
import os
import sys


def _serve(argv: list[str]) -> int:
    """``personal-agent serve``：启动回环 WebSocket/HTTP daemon。"""
    parser = argparse.ArgumentParser(
        prog="personal-agent serve",
        description="启动桌面 daemon（仅监听 127.0.0.1）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，固定回环")
    parser.add_argument("--port", type=int, default=0, help="端口，0 表示随机")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认按配置派生）")
    parser.add_argument("--web-dir", default=None, help="前端构建目录（desktop/dist）")
    parser.add_argument(
        "--mobile",
        action="store_true",
        help="启用局域网只读手机端（等价 MOBILE_ENABLED=1）",
    )
    parser.add_argument(
        "--mobile-port",
        type=int,
        default=None,
        help="手机端端口（默认 MOBILE_PORT 或 8787）",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 的 --help 也走这里
        return int(exc.code or 0)

    if args.web_dir:
        os.environ["PERSONAL_AGENT_WEB_DIR"] = args.web_dir

    from daemon.server import serve

    serve(
        host=args.host,
        port=args.port,
        data_dir=args.data_dir,
        mobile=args.mobile,
        mobile_port=args.mobile_port,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """启动 CLI 或 daemon，返回进程退出码。

    参数：argv 为命令行参数（默认取 ``sys.argv[1:]``）。
    返回：0 正常结束；1 处理失败。
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "serve":
        return _serve(arguments[1:])

    from cli.app import run

    return run(arguments)


if __name__ == "__main__":
    sys.exit(main())
