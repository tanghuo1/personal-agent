"""手机端鉴权失败计数：按来源 IP 锁定，5 次失败锁 10 分钟。"""

from __future__ import annotations

import time

MAX_FAILURES = 5
LOCK_SECONDS = 10 * 60.0


class AuthTracker:
    """内存里的失败计数与锁定时间表。

    每个来源 IP 独立计数；达到 ``max_failures`` 次失败后锁定
    ``lock_seconds`` 秒。锁定期满后自动清零；成功鉴权调用 ``reset``。
    """

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        lock_seconds: float = LOCK_SECONDS,
        *,
        clock: object | None = None,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.lock_seconds = max(0.0, float(lock_seconds))
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def _now(self) -> float:
        if callable(self._clock):
            return float(self._clock())
        return float(time.time())

    def is_locked(self, ip: str) -> bool:
        """来源 IP 当前是否处于锁定期。"""
        key = str(ip or "")
        until = self._locked_until.get(key)
        if until is None:
            return False
        if self._now() >= until:
            self._locked_until.pop(key, None)
            self._failures.pop(key, None)
            return False
        return True

    def record_failure(self, ip: str) -> int:
        """记录一次鉴权失败，返回该 IP 累计失败次数（锁定期内不再增长）。"""
        key = str(ip or "")
        now = self._now()
        until = self._locked_until.get(key)
        if until is not None:
            if now >= until:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
            else:
                return self._failures.get(key, self.max_failures)
        failures = self._failures.get(key, 0) + 1
        self._failures[key] = failures
        if failures >= self.max_failures:
            self._locked_until[key] = now + self.lock_seconds
        return failures

    def reset(self, ip: str) -> None:
        """清除该 IP 的失败计数与锁定状态。"""
        key = str(ip or "")
        self._failures.pop(key, None)
        self._locked_until.pop(key, None)


__all__ = ["AuthTracker", "LOCK_SECONDS", "MAX_FAILURES"]
