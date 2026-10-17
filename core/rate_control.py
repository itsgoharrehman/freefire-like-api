# -*- coding: utf-8 -*-
"""Adaptive AIMD concurrency control, token-bucket pacing, and jittered backoff."""
from __future__ import annotations

import asyncio
import random
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Optional


def backoff_delay(
    attempt: int,
    base: float = 0.4,
    cap: float = 6.0,
    retry_after: Optional[float] = None,
) -> float:
    """Computes full-jitter exponential backoff, honoring Retry-After when present."""
    if retry_after is not None and retry_after > 0:
        return min(cap, float(retry_after) + random.uniform(0.05, 0.25))
    ceiling = min(cap, base * (2 ** max(0, attempt)))
    floor = min(ceiling, base * 0.5)
    return random.uniform(floor, ceiling)


class AsyncTokenBucket:
    """Lock-free-sleep token bucket that smoothly paces coroutine launch rates."""

    def __init__(self, rate_per_sec: float, burst: Optional[float] = None) -> None:
        self.rate = max(0.1, float(rate_per_sec))
        default_burst = min(10.0, self.rate)
        self.capacity = max(1.0, float(burst if burst is not None else default_burst))
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last)
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._last = now
            if self._tokens >= tokens:
                self._tokens -= tokens
                return
            deficit = tokens - self._tokens
            # Reserve future token debt while holding lock so waiting callers stagger cleanly.
            self._tokens -= tokens
            wait_time = deficit / self.rate
        if wait_time > 0:
            await asyncio.sleep(wait_time)


class AdaptiveConcurrencyController:
    """AIMD concurrency limiter that backs off immediately on 429/503 and recovers smoothly."""

    def __init__(
        self,
        min_concurrency: int,
        max_concurrency: int,
        initial_concurrency: int,
        increase_after: int = 15,
        default_cooldown: float = 0.75,
    ) -> None:
        self.min_concurrency = max(1, int(min_concurrency))
        self.max_concurrency = max(self.min_concurrency, int(max_concurrency))
        self._limit = min(self.max_concurrency, max(self.min_concurrency, int(initial_concurrency)))
        self._increase_after = max(1, int(increase_after))
        self._default_cooldown = max(0.05, float(default_cooldown))
        self._in_flight = 0
        self._success_streak = 0
        self._cooldown_until = 0.0
        self._rate_limit_events = 0
        self._cond = asyncio.Condition()

    @property
    def current_limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def rate_limit_events(self) -> int:
        return self._rate_limit_events

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        while True:
            now = time.monotonic()
            cooldown_wait = self._cooldown_until - now
            if cooldown_wait > 0:
                await asyncio.sleep(cooldown_wait)
                continue

            async with self._cond:
                while self._in_flight >= self._limit:
                    await self._cond.wait()
                now_after = time.monotonic()
                if now_after < self._cooldown_until:
                    continue
                self._in_flight += 1
                break
        try:
            yield
        finally:
            async with self._cond:
                self._in_flight -= 1
                self._cond.notify_all()

    async def on_success(self) -> None:
        async with self._cond:
            self._success_streak += 1
            if self._success_streak >= self._increase_after and self._limit < self.max_concurrency:
                self._limit += 1
                self._success_streak = 0
                self._cond.notify_all()

    async def on_rate_limit(self, retry_after: Optional[float] = None) -> None:
        pause = self._default_cooldown
        if retry_after is not None and retry_after > 0:
            pause = min(10.0, float(retry_after))
        async with self._cond:
            self._rate_limit_events += 1
            self._success_streak = 0
            self._limit = max(self.min_concurrency, self._limit // 2)
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + pause)

    async def on_transient_error(self) -> None:
        async with self._cond:
            self._success_streak = 0
            if self._limit > self.min_concurrency:
                reduced = max(self.min_concurrency, int(self._limit * 0.8))
                if reduced == self._limit:
                    reduced = max(self.min_concurrency, self._limit - 1)
                self._limit = reduced

    def snapshot(self) -> Dict[str, int]:
        return {
            "current_limit": self._limit,
            "min_concurrency": self.min_concurrency,
            "max_concurrency": self.max_concurrency,
            "in_flight": self._in_flight,
            "rate_limit_events": self._rate_limit_events,
        }
