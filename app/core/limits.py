"""多用户限流 + 有界并发排队。"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

from app.core.exceptions import QueueFullError, RateLimitError


class TokenBucketRateLimiter:
    """按用户维度的令牌桶限流，进程内实现（多实例部署时可替换为 Redis）。"""

    def __init__(self, rpm: int, burst: int):
        self.rate = max(rpm, 1) / 60.0  # 每秒补充令牌数
        self.burst = max(burst, rpm, 1)
        self._buckets: dict[str, tuple[float, float]] = {}  # user -> (tokens, last_ts)
        self._lock = asyncio.Lock()

    async def acquire(self, user_id: str) -> None:
        now = time.monotonic()
        async with self._lock:
            tokens, last = self._buckets.get(user_id, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens < 1.0:
                retry_after = max(1, int((1.0 - tokens) / self.rate) + 1)
                self._buckets[user_id] = (tokens, now)
                raise RateLimitError(
                    f"请求过于频繁，请 {retry_after} 秒后重试", retry_after=retry_after
                )
            self._buckets[user_id] = (tokens - 1.0, now)
            # 简单清理，避免长期运行后字典无限增长
            if len(self._buckets) > 10_000:
                cutoff = now - 3600
                self._buckets = {k: v for k, v in self._buckets.items() if v[1] >= cutoff}

    def snapshot(self) -> dict[str, int]:
        return {"users": len(self._buckets)}


class AsyncRWLock:
    """异步读写锁：写独占，读共享；写者优先，避免写饥饿。

    仅锁数据库实际访问段，不锁 LLM 调用，因此不会显著降低并发。
    """

    def __init__(self, max_waiting_writers: int = 8, write_timeout: float = 30.0):
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self.max_waiting_writers = max(1, max_waiting_writers)
        self.write_timeout = max(0.1, write_timeout)

    @property
    def readers(self) -> int:
        return self._readers

    @property
    def waiting_writers(self) -> int:
        return self._waiting_writers

    @property
    def writer_active(self) -> bool:
        return self._writer

    async def _acquire_read(self) -> None:
        async with self._condition:
            while self._writer or self._waiting_writers > 0:
                await self._condition.wait()
            self._readers += 1

    async def _release_read(self) -> None:
        async with self._condition:
            self._readers = max(0, self._readers - 1)
            if self._readers == 0:
                self._condition.notify_all()

    async def _acquire_write(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, timeout)
        async with self._condition:
            if self._waiting_writers >= self.max_waiting_writers:
                raise QueueFullError("写操作排队已满，请稍后重试")
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise QueueFullError("写操作排队超时，请稍后重试")
                    try:
                        await asyncio.wait_for(self._condition.wait(), remaining)
                    except asyncio.TimeoutError as exc:
                        raise QueueFullError("写操作排队超时，请稍后重试") from exc
                self._writer = True
            finally:
                self._waiting_writers = max(0, self._waiting_writers - 1)

    async def _release_write(self) -> None:
        async with self._condition:
            self._writer = False
            self._condition.notify_all()

    @asynccontextmanager
    async def read(self):
        await self._acquire_read()
        try:
            yield
        finally:
            await self._release_read()

    @asynccontextmanager
    async def write(self, timeout: float | None = None):
        await self._acquire_write(
            self.write_timeout if timeout is None else timeout
        )
        try:
            yield
        finally:
            await self._release_write()

    def snapshot(self) -> dict[str, int]:
        return {
            "readers": self._readers,
            "waiting_writers": self._waiting_writers,
            "writer_active": int(self._writer),
        }


class ConcurrencyGate:
    """限制同时进行的重任务（LLM + DB），超出排队，队列满则快速失败。"""

    def __init__(self, max_concurrency: int, max_queue: int, queue_timeout: float):
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self.max_queue = max(0, max_queue)
        self.queue_timeout = max(0.1, queue_timeout)
        self.active = 0
        self.waiting = 0
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> "ConcurrencyGate":
        async with self._lock:
            if self.waiting >= self.max_queue:
                raise QueueFullError("服务繁忙，请稍后重试")
            self.waiting += 1
        acquired = False
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self.queue_timeout)
            acquired = True
        except asyncio.TimeoutError as exc:
            raise QueueFullError("排队超时，请稍后重试") from exc
        finally:
            async with self._lock:
                self.waiting -= 1
        async with self._lock:
            self.active += 1
        self._acquired = acquired
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if getattr(self, "_acquired", False):
            async with self._lock:
                self.active = max(0, self.active - 1)
            self._sem.release()

    def snapshot(self) -> dict[str, int]:
        return {"active": self.active, "waiting": self.waiting}
