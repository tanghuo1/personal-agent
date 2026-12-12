"""测试用端口分配：避开 Chrome 的不安全端口黑名单。

``port=0`` 让系统在动态端口范围内分配，Windows 上可能落在 1024-15000，
Chrome 会对其中一部分端口报 ``ERR_UNSAFE_PORT``（6000、6666 等）。
这里在 bind 成功后校验端口，命中黑名单就丢弃重试。

文件名不以 ``test`` 开头，``unittest discover`` 不会把它当测试收集。
"""

from __future__ import annotations

import logging
import socket

logger = logging.getLogger(__name__)

#: Chrome / urllib3 常见的不安全端口（简化版）。
#: 覆盖任务要求的 6000/6001/6566/6665-6669/6697/10080，并保留 urllib3 的
#: 主要低端口；不追求与某个版本完全一致，只用于测试端口避让。
CHROME_UNSAFE_PORTS: frozenset[int] = frozenset(
    {
        1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69,
        77, 79, 87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117,
        119, 123, 135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513,
        514, 515, 526, 530, 531, 532, 540, 548, 554, 556, 563, 587, 601,
        636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659, 4045,
        4190, 5060, 5061, 6000, 6001, 6566, 6665, 6666, 6667, 6668,
        6669, 6679, 6697, 10080,
    }
)


def is_chrome_unsafe_port(port: object) -> bool:
    """端口是否在 Chrome/urllib3 的不安全黑名单内（非 int 一律 False）。"""
    return (
        isinstance(port, int)
        and not isinstance(port, bool)
        and 1 <= port <= 65535
        and port in CHROME_UNSAFE_PORTS
    )


def pick_free_port(host: str = "127.0.0.1", max_attempts: int = 50) -> int:
    """分配一个本机空闲且不在 Chrome 黑名单内的端口。

    参数：
        host 为 bind 地址（测试默认回环）；
        max_attempts 为最大尝试次数（默认 50）。
    返回：可用端口；50 次都命中黑名单时回退首轮端口并记 WARNING。
    """
    attempts = max(1, int(max_attempts))
    fallback: int | None = None
    for _ in range(attempts):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, 0))
            port = int(sock.getsockname()[1])
        finally:
            sock.close()
        if fallback is None:
            fallback = port
        if not is_chrome_unsafe_port(port):
            return port
    logger.warning(
        "连续 %d 次分配到 Chrome 不安全端口，回退首轮端口 %s",
        attempts,
        fallback,
    )
    return int(fallback or 0)


__all__ = ["CHROME_UNSAFE_PORTS", "is_chrome_unsafe_port", "pick_free_port"]
