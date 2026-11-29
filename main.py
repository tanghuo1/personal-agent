"""命令行入口（规格 3.1.6）。

只负责收发：读取输入、调用内核 ``run_agent``、打印回复、处理退出命令。
不直接调用模型，也不直接操作记忆文件。
"""

from __future__ import annotations

import sys

from agent import config
from agent.logging_setup import get_logger, setup_logging

# 退出命令（忽略大小写；中文命令不受大小写影响）。
EXIT_COMMANDS = {"exit", "quit", "退出"}


def main(argv: list[str] | None = None) -> int:
    """启动命令行对话循环，返回进程退出码。"""
    setup_logging()
    logger = get_logger("main")
    settings = config.get_settings()

    # 未配置 Key：给出清晰提示后正常退出，不发起请求、不抛异常。
    if not settings.is_configured:
        print(config.CONFIG_HELP, end="")
        return 0

    # 延迟导入内核：避免无依赖/无 Key 的干跑在导入阶段失败。
    try:
        from agent.graph import run_agent
    except ImportError as exc:
        logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
        print("内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。")
        return 1

    print(
        f"私人助理已启动（模型：{settings.model}）。"
        "输入内容开始对话，输入 exit / quit / 退出 结束。"
    )

    while True:
        try:
            raw_input = input("你：")
        except (EOFError, KeyboardInterrupt):
            print("\n再见。")
            break
        except Exception as exc:  # 输入读取异常也不退出循环
            logger.error("读取输入失败：%s", exc, exc_info=True)
            print("读取输入失败，请重试。")
            continue

        text = raw_input.strip()
        if not text:
            continue
        if text.lower() in EXIT_COMMANDS:
            print("再见。")
            break

        try:
            reply = run_agent(text)
        except Exception as exc:  # 单轮异常被捕获，主循环继续
            logger.error("单轮处理异常：%s", exc, exc_info=True)
            print("助理：抱歉，这一轮处理出错，已记录日志，请再试一次。")
            continue

        print(f"助理：{reply}")

    return 0


if __name__ == "__main__":
    sys.exit(main())