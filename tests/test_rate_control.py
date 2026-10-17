# -*- coding: utf-8 -*-
"""Tests for AIMD adaptive concurrency controller and token-bucket rate limiter."""
from __future__ import annotations

import asyncio
import time
import pytest

from core.rate_control import AdaptiveConcurrencyController, AsyncTokenBucket, backoff_delay


@pytest.mark.asyncio
async def test_aimd_backoff_floor_and_additive_recovery():
    ctrl = AdaptiveConcurrencyController(
        min_concurrency=4,
        max_concurrency=20,
        initial_concurrency=16,
        increase_after=5,
        default_cooldown=0.05,
    )
    assert ctrl.current_limit == 16

    await ctrl.on_rate_limit(retry_after=0.05)
    assert ctrl.current_limit == 8
    assert ctrl.rate_limit_events == 1

    await ctrl.on_rate_limit(retry_after=0.05)
    assert ctrl.current_limit == 4

    # Must never drop below min_concurrency
    await ctrl.on_rate_limit(retry_after=0.05)
    assert ctrl.current_limit == 4

    # Additive recovery after 5 consecutive successes
    for _ in range(5):
        await ctrl.on_success()
    assert ctrl.current_limit == 5

    # Transient error gently reduces back down
    await ctrl.on_transient_error()
    assert ctrl.current_limit == 4


@pytest.mark.asyncio
async def test_token_bucket_smooth_pacing():
    bucket = AsyncTokenBucket(rate_per_sec=40.0, burst=2.0)
    start = time.monotonic()
    # 2 immediate burst + 6 paced tokens at 40/s => ~0.15s
    await asyncio.gather(*[bucket.acquire() for _ in range(8)])
    elapsed = time.monotonic() - start
    assert elapsed >= 0.12


def test_backoff_delay_respects_retry_after_and_cap():
    d = backoff_delay(attempt=0, base=0.5, cap=2.0, retry_after=1.0)
    assert 1.0 <= d <= 1.3
    capped = backoff_delay(attempt=10, base=1.0, cap=3.0, retry_after=25.0)
    assert capped == 3.0
