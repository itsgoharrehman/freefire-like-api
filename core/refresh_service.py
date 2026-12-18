# -*- coding: utf-8 -*-
"""Single-flight, adaptive rate-controlled token refresh coordinator with dual cron modes."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
import aiohttp

from config.settings import SettingsManager, settings
from core.auth_client import (
    AuthOutcome,
    AuthResult,
    GarenaAuthClient,
    PERMANENT_OUTCOMES,
    RETRYABLE_OUTCOMES,
)
from core.notifier import Notifier, format_token_refresh_report, notifier
from core.rate_control import AdaptiveConcurrencyController, AsyncTokenBucket, backoff_delay
from core.token_store import TokenStore, token_store

logger = logging.getLogger("like_api.refresh")


class RefreshCoordinator:
    """Coordinates background (HTTP 202) and budgeted sync (<25s) token refreshes safely."""

    def __init__(
        self,
        store: Optional[TokenStore] = None,
        settings_mgr: Optional[SettingsManager] = None,
        notifier_inst: Optional[Notifier] = None,
    ) -> None:
        self._store = store or token_store
        self._settings = settings_mgr or settings
        self._notifier = notifier_inst or notifier
        self._state_lock = asyncio.Lock()
        self._active_task: Optional[asyncio.Task] = None
        self._scheduler_task: Optional[asyncio.Task] = None
        self._current_job: Optional[Dict[str, Any]] = None
        self._last_job: Optional[Dict[str, Any]] = None

    def get_status(self) -> Dict[str, Any]:
        return {
            "running": self._current_job is not None and self._current_job.get("state") == "running",
            "current_job": dict(self._current_job) if self._current_job else None,
            "last_job": dict(self._last_job) if self._last_job else None,
        }

    def start_auto_scheduler(self) -> None:
        if not self._settings.runtime.auto_refresh_enabled:
            return
        if self._scheduler_task and not self._scheduler_task.done():
            return
        self._scheduler_task = asyncio.create_task(self._auto_refresh_loop())

    async def stop(self) -> None:
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
            try:
                await self._active_task
            except asyncio.CancelledError:
                pass

    async def _auto_refresh_loop(self) -> None:
        while True:
            interval = self._settings.runtime.auto_refresh_interval_seconds
            await asyncio.sleep(interval)
            try:
                await self.trigger_background(force=False, include_quarantined=False)
            except Exception as exc:
                logger.error("Auto-refresh scheduler trigger failed: %s", exc)

    async def trigger_background(
        self,
        force: bool = False,
        include_quarantined: bool = False,
    ) -> Dict[str, Any]:
        """Starts a single-flight background refresh and returns immediately (<50ms)."""
        async with self._state_lock:
            if self._active_task and not self._active_task.done() and self._current_job:
                return {
                    "accepted": True,
                    "already_running": True,
                    "job": dict(self._current_job),
                }

            job = self._init_job(mode="background", force=force, include_quarantined=include_quarantined)
            self._current_job = job
            self._active_task = asyncio.create_task(
                self._execute_job(
                    job=job,
                    budget_seconds=None,
                    force=force,
                    include_quarantined=include_quarantined,
                )
            )
            return {
                "accepted": True,
                "already_running": False,
                "job": dict(job),
            }

    async def run_sync(
        self,
        budget_seconds: Optional[float] = None,
        force: bool = False,
        include_quarantined: bool = False,
        notify: bool = True,
    ) -> Dict[str, Any]:
        """Runs a single-flight refresh synchronously within an optional hard time budget."""
        async with self._state_lock:
            if self._active_task and not self._active_task.done() and self._current_job:
                return {
                    "already_running": True,
                    **dict(self._current_job),
                }
            job = self._init_job(mode="sync", force=force, include_quarantined=include_quarantined)
            self._current_job = job
            task = asyncio.create_task(
                self._execute_job(
                    job=job,
                    budget_seconds=budget_seconds,
                    force=force,
                    include_quarantined=include_quarantined,
                    notify=notify,
                )
            )
            self._active_task = task

        result = await task
        return {
            "already_running": False,
            **result,
        }

    def _init_job(self, mode: str, force: bool, include_quarantined: bool) -> Dict[str, Any]:
        return {
            "job_id": uuid.uuid4().hex[:12],
            "mode": mode,
            "force": force,
            "include_quarantined": include_quarantined,
            "state": "running",
            "started_at": int(time.time()),
            "finished_at": None,
            "total": len(self._store.accounts),
            "due": 0,
            "processed": 0,
            "remaining_due": 0,
            "skipped_fresh": 0,
            "skipped_quarantined": 0,
            "refreshed": 0,
            "active": 0,
            "failed": 0,
            "transient_failed": 0,
            "quarantined": 0,
            "rate_limited_429": 0,
            "error_breakdown": {},
            "duration": 0.0,
        }

    async def _authenticate_with_retry(
        self,
        client: GarenaAuthClient,
        session: aiohttp.ClientSession,
        acc: Dict[str, Any],
        bucket: AsyncTokenBucket,
        controller: AdaptiveConcurrencyController,
        max_retries: int,
        deadline: Optional[float],
    ) -> Tuple[Optional[AuthResult], int]:
        rate_limit_hits = 0
        last_result: Optional[AuthResult] = None

        for attempt in range(max_retries + 1):
            if attempt > 0:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                delay = backoff_delay(
                    attempt=attempt - 1,
                    base=0.35,
                    cap=4.0,
                    retry_after=last_result.retry_after if last_result else None,
                )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.15:
                        break
                    delay = min(delay, max(0.05, remaining - 0.1))
                await asyncio.sleep(delay)

            if deadline is not None and time.monotonic() >= deadline:
                break

            await bucket.acquire()
            if deadline is not None and time.monotonic() >= deadline:
                break

            async with controller.slot():
                res = await client.authenticate(
                    session=session,
                    uid=acc["uid"],
                    password=acc["password"],
                    account_region=acc["region"],
                )
            last_result = res

            if res.outcome == AuthOutcome.SUCCESS:
                await controller.on_success()
                return res, rate_limit_hits

            if res.outcome == AuthOutcome.RATE_LIMITED:
                rate_limit_hits += 1
                await controller.on_rate_limit(res.retry_after)
            elif res.outcome in RETRYABLE_OUTCOMES:
                await controller.on_transient_error()
            else:
                # Permanent failure (INVALID_CREDENTIALS / BANNED / MALFORMED_RESPONSE): stop immediately.
                return res, rate_limit_hits

        return last_result, rate_limit_hits

    async def _run_pass(
        self,
        accounts: List[Dict[str, Any]],
        client: GarenaAuthClient,
        session: aiohttp.ClientSession,
        bucket: AsyncTokenBucket,
        controller: AdaptiveConcurrencyController,
        worker_count: int,
        max_retries: int,
        deadline: Optional[float],
    ) -> Tuple[List[Tuple[Dict[str, Any], AuthResult]], List[Dict[str, Any]], int, str]:
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        for acc in accounts:
            queue.put_nowait(acc)

        completed: List[Tuple[Dict[str, Any], AuthResult]] = []
        aborted: List[Dict[str, Any]] = []
        total_rate_limits = 0
        success_count = 0
        systemic_fail_streak = 0
        abort_reason = ""
        breaker_threshold = 10

        async def _worker() -> None:
            nonlocal total_rate_limits, success_count, systemic_fail_streak, abort_reason
            while True:
                if abort_reason or (deadline is not None and time.monotonic() >= deadline):
                    return
                try:
                    acc = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    res, rl_hits = await self._authenticate_with_retry(
                        client=client,
                        session=session,
                        acc=acc,
                        bucket=bucket,
                        controller=controller,
                        max_retries=max_retries,
                        deadline=deadline,
                    )
                    total_rate_limits += rl_hits
                    if res is None:
                        aborted.append(acc)
                        continue

                    completed.append((acc, res))
                    if res.outcome == AuthOutcome.SUCCESS:
                        success_count += 1
                        systemic_fail_streak = 0
                    elif res.outcome == AuthOutcome.PROTOCOL_ERROR or (
                        res.http_status == 503 and "no server is available" in res.error_detail.lower()
                    ):
                        if success_count == 0:
                            systemic_fail_streak += 1
                            if systemic_fail_streak >= breaker_threshold and not abort_reason:
                                abort_reason = f"systemic_upstream_failure: {res.outcome.value} ({res.error_detail})"
                                logger.warning("Refresh circuit breaker tripped: %s", abort_reason)
                        else:
                            systemic_fail_streak = 0
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(_worker()) for _ in range(max(1, min(worker_count, len(accounts))))]
        await asyncio.gather(*workers)

        untouched: List[Dict[str, Any]] = list(aborted)
        while not queue.empty():
            try:
                untouched.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        return completed, untouched, total_rate_limits, abort_reason

    async def _execute_job(
        self,
        job: Dict[str, Any],
        budget_seconds: Optional[float],
        force: bool,
        include_quarantined: bool,
        notify: bool = True,
    ) -> Dict[str, Any]:
        start_mono = time.monotonic()
        rt = self._settings.runtime
        ob = self._settings.ob

        # Reserve time before hard sync budget so in-flight HTTP calls and atomic disk save finish cleanly.
        deadline: Optional[float] = None
        if budget_seconds is not None:
            reserve = min(2.0, max(0.3, budget_seconds * 0.12))
            deadline = start_mono + max(0.5, budget_seconds - reserve)

        try:
            await self._store.load_async()
            due_accounts, skipped_fresh, skipped_quarantined = self._store.select_due_accounts(
                expiry_buffer_seconds=rt.refresh_expiry_buffer_seconds,
                force=force,
                include_quarantined=include_quarantined,
            )

            job["total"] = len(self._store.accounts)
            job["due"] = len(due_accounts)
            job["skipped_fresh"] = skipped_fresh
            job["skipped_quarantined"] = skipped_quarantined

            error_counts: Counter[str] = Counter()
            refreshed_cnt = 0
            rate_limited_hits = 0
            remaining_due = 0
            abort_reason = ""

            if due_accounts:
                client = GarenaAuthClient(ob)
                connector = aiohttp.TCPConnector(
                    limit=max(20, rt.refresh_max_concurrency * 2),
                    limit_per_host=rt.refresh_max_concurrency,
                    keepalive_timeout=60.0,
                    enable_cleanup_closed=True,
                    ttl_dns_cache=300,
                    force_close=False,
                )
                req_timeout = rt.refresh_request_timeout
                if budget_seconds is not None:
                    req_timeout = min(req_timeout, max(1.5, budget_seconds * 0.45))
                timeout = aiohttp.ClientTimeout(
                    total=req_timeout,
                    connect=min(5.0, req_timeout),
                    sock_read=req_timeout,
                )

                bucket = AsyncTokenBucket(rate_per_sec=rt.refresh_rate_per_sec)
                controller = AdaptiveConcurrencyController(
                    min_concurrency=rt.refresh_min_concurrency,
                    max_concurrency=rt.refresh_max_concurrency,
                    initial_concurrency=rt.refresh_initial_concurrency,
                )

                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    pass1_results, untouched, rl1, abort_reason = await self._run_pass(
                        accounts=due_accounts,
                        client=client,
                        session=session,
                        bucket=bucket,
                        controller=controller,
                        worker_count=rt.refresh_max_concurrency,
                        max_retries=rt.refresh_max_retries,
                        deadline=deadline,
                    )
                    rate_limited_hits += rl1
                    remaining_due = len(untouched)

                    retry_candidates: List[Dict[str, Any]] = []
                    final_results: Dict[str, Tuple[Dict[str, Any], AuthResult]] = {}

                    for acc, res in pass1_results:
                        final_results[acc["uid"]] = (acc, res)
                        if res.outcome in RETRYABLE_OUTCOMES:
                            retry_candidates.append(acc)

                    # Pass 2: Cool-down recovery pass for any remaining transient/429 failures.
                    if (
                        not abort_reason
                        and rt.refresh_recovery_pass
                        and retry_candidates
                        and (deadline is None or (deadline - time.monotonic()) > 1.5)
                    ):
                        cooldown = 1.0 if deadline is None else min(1.0, (deadline - time.monotonic()) * 0.25)
                        await asyncio.sleep(cooldown)
                        recovery_bucket = AsyncTokenBucket(rate_per_sec=max(5.0, rt.refresh_rate_per_sec * 0.5))
                        recovery_ctrl = AdaptiveConcurrencyController(
                            min_concurrency=rt.refresh_min_concurrency,
                            max_concurrency=max(rt.refresh_min_concurrency, rt.refresh_initial_concurrency // 2),
                            initial_concurrency=rt.refresh_min_concurrency,
                        )
                        pass2_results, _untouched2, rl2, _abort2 = await self._run_pass(
                            accounts=retry_candidates,
                            client=client,
                            session=session,
                            bucket=recovery_bucket,
                            controller=recovery_ctrl,
                            worker_count=rt.refresh_min_concurrency,
                            max_retries=1,
                            deadline=deadline,
                        )
                        rate_limited_hits += rl2
                        for acc, res in pass2_results:
                            final_results[acc["uid"]] = (acc, res)

                    for acc, res in final_results.values():
                        self._store.apply_auth_result(acc, res)
                        if res.outcome == AuthOutcome.SUCCESS:
                            refreshed_cnt += 1
                        else:
                            error_counts[res.outcome.value] += 1

                    job["processed"] = len(final_results)

                await self._store.atomic_save()

            stats = self._store.get_stats()
            duration = round(time.monotonic() - start_mono, 2)

            job.update(
                {
                    "state": "completed",
                    "finished_at": int(time.time()),
                    "remaining_due": remaining_due,
                    "refreshed": refreshed_cnt,
                    "active": stats["active_tokens"],
                    "failed": max(0, stats["total_accounts"] - stats["active_tokens"]),
                    "transient_failed": stats["transient_failed_tokens"],
                    "quarantined": stats["quarantined_tokens"],
                    "rate_limited_429": rate_limited_hits,
                    "error_breakdown": dict(error_counts),
                    "duration": duration,
                }
            )
            if abort_reason:
                job["abort_reason"] = abort_reason

            logger.info(
                "Refresh %s completed in %.2fs: total=%d due=%d refreshed=%d active=%d remaining=%d 429=%d errors=%s",
                job["job_id"],
                duration,
                job["total"],
                job["due"],
                refreshed_cnt,
                job["active"],
                remaining_due,
                rate_limited_hits,
                dict(error_counts),
            )

            if notify:
                report = format_token_refresh_report(
                    total=job["total"],
                    active=job["active"],
                    failed=job["failed"],
                    duration=duration,
                    refreshed=refreshed_cnt,
                    skipped_fresh=skipped_fresh,
                    transient_failed=job["transient_failed"],
                    quarantined=job["quarantined"],
                    rate_limited=rate_limited_hits,
                    remaining_due=remaining_due,
                )
                self._notifier.schedule_report(report)

            return dict(job)

        except Exception as exc:
            duration = round(time.monotonic() - start_mono, 2)
            job.update(
                {
                    "state": "failed",
                    "finished_at": int(time.time()),
                    "error": f"{type(exc).__name__}: {exc}",
                    "duration": duration,
                }
            )
            logger.exception("Refresh job %s failed", job["job_id"])
            raise
        finally:
            async with self._state_lock:
                self._last_job = dict(job)
                self._current_job = None
                self._active_task = None


refresh_coordinator = RefreshCoordinator()
