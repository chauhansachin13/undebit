"""Hourly budgets: complaints per customer, lookups per client, and the public sandbox's shares per visitor.

A sliding-window estimate, not fixed clock hours: this hour's count plus the previous hour's count weighted
by the share of that hour still inside the last 60 minutes. With fixed hours a client could spend two
budgets in two minutes around the change of the hour. A refused request is not counted, so the budget is
"this many accepted per rolling hour". Counters live in Redis when it is there (shared by every process),
otherwise in this process.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

WINDOW_S = 3600
MEMORY_KEYS = 100_000  # bound for the in-memory counters


class SlidingWindowLimiter:
    def __init__(self, *, window_s: int = WINDOW_S, clock: Callable[[], float] = time.time) -> None:
        self.window_s = window_s
        self.clock = clock
        self._memory: dict[tuple[str, int], int] = {}

    async def take(self, redis: Any, bucket: str, limit: int, cost: int = 1) -> bool:
        """Count `cost` against `limit` per window. False, with nothing counted, if it does not fit."""
        window, elapsed = divmod(self.clock(), self.window_s)
        window = int(window)
        weight = 1 - elapsed / self.window_s  # share of the previous window still inside the last hour
        if redis is not None:
            key = f"{bucket}:{window}"
            async with redis.pipeline(transaction=False) as pipe:
                pipe.incrby(key, cost)
                pipe.expire(key, 2 * self.window_s)  # the next window still reads it
                pipe.get(f"{bucket}:{window - 1}")
                current, _, previous = await pipe.execute()
            if int(current) + int(previous or 0) * weight > limit:
                await redis.decrby(key, cost)
                return False
            return True
        current = self._memory.get((bucket, window), 0) + cost
        if current + self._memory.get((bucket, window - 1), 0) * weight > limit:
            return False
        if len(self._memory) >= MEMORY_KEYS:
            self._forget(before=window - 1)
        self._memory[(bucket, window)] = current
        return True

    def _forget(self, *, before: int) -> None:
        for key in [k for k in self._memory if k[1] < before]:
            del self._memory[key]
        if len(self._memory) >= MEMORY_KEYS:
            self._memory.clear()  # crude last resort for the in-memory fallback
