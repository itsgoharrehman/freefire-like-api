# -*- coding: utf-8 -*-
"""High-throughput keep-alive like dispatcher and rotating player profile client."""
from __future__ import annotations

import asyncio
from collections import Counter
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
import aiohttp

from config.settings import ClusterConfig, SettingsManager, settings
from core.notifier import Notifier, format_like_delivery_report, notifier
from core.protocol import create_like_payload, create_profile_payload, parse_profile_response
from core.rate_control import AdaptiveConcurrencyController, backoff_delay
from core.token_store import TokenStore, token_store

logger = logging.getLogger("like_api.dispatcher")


def _parse_retry_after(headers: aiohttp.typedefs.LooseHeaders) -> Optional[float]:
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        return val if val > 0 else None
    except ValueError:
        return None


class LikeDispatcher:
    """Dispatches encrypted LikeProfile requests with warm keep-alive reuse and AIMD protection."""

    def __init__(
        self,
        store: Optional[TokenStore] = None,
        settings_mgr: Optional[SettingsManager] = None,
        notifier_inst: Optional[Notifier] = None,
    ) -> None:
        self._store = store or token_store
        self._settings = settings_mgr or settings
        self._notifier = notifier_inst or notifier
        self.session: Optional[aiohttp.ClientSession] = None
        self.last_dispatch_stats: Optional[Dict[str, Any]] = None

    async def init_session(self) -> None:
        """Initializes persistent TCP keep-alive session sized from runtime config."""
        if self.session is None or self.session.closed:
            rt = self._settings.runtime
            connector = aiohttp.TCPConnector(
                limit=rt.like_max_connections,
                limit_per_host=rt.like_max_connections,
                keepalive_timeout=75.0,
                enable_cleanup_closed=True,
                ttl_dns_cache=300,
                force_close=False,
            )
            timeout = aiohttp.ClientTimeout(
                total=rt.like_request_timeout,
                connect=min(4.0, rt.like_request_timeout),
            )
            self.session = aiohttp.ClientSession(connector=connector, timeout=timeout)

    async def close_session(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
            self.session = None

    async def reload_session(self) -> None:
        await self.close_session()
        await self.init_session()

    def resolve_cluster(self, region: str) -> ClusterConfig:
        return self._settings.ob.resolve_cluster(region)

    async def query_player_profile(
        self,
        target_uid: int,
        region: str,
        retries: int = 3,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        Queries GetPlayerPersonalShow with rotating token failover and full response reads.
        Returns (profile_dict, None) on success or (None, error_code_and_detail) on failure.
        """
        await self.init_session()
        assert self.session is not None

        ob = self._settings.ob
        cluster = ob.resolve_cluster(region)
        url = f"{cluster.gateway_url}{ob.player_profile_path}"
        enc_payload = create_profile_payload(target_uid, profile=ob)

        token_candidates = self._store.get_profile_tokens(cluster.name, limit=max(1, retries))
        if not token_candidates:
            return (
                None,
                f"NO_CLUSTER_TOKENS: No active sender tokens available for cluster {cluster.name} (region {region})",
            )

        base_headers = ob.like_headers()
        last_error = "UPSTREAM_ERROR: Profile query failed"
        evicted_any = False

        for idx, tok_entry in enumerate(token_candidates):
            headers = dict(base_headers)
            headers["Authorization"] = f"Bearer {tok_entry['token']}"
            try:
                async with self.session.post(url, data=enc_payload, headers=headers) as resp:
                    body = await resp.read()
                    status = resp.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = f"UPSTREAM_ERROR: {type(exc).__name__}: {exc}"
                if idx < len(token_candidates) - 1:
                    await asyncio.sleep(0.15)
                continue

            if status == 200:
                parsed = parse_profile_response(body)
                if parsed:
                    if evicted_any:
                        await self._store.atomic_save()
                    return parsed, None
                if evicted_any:
                    await self._store.atomic_save()
                return None, "PLAYER_NOT_FOUND"

            if status in (401, 403):
                self._store.mark_token_expired(tok_entry["uid"], f"Profile query HTTP {status}")
                evicted_any = True
                last_error = f"UPSTREAM_AUTH_ERROR: Token rejected with HTTP {status}"
                continue

            if status == 404:
                if evicted_any:
                    await self._store.atomic_save()
                return None, "PLAYER_NOT_FOUND"

            last_error = f"UPSTREAM_ERROR: Profile query HTTP {status}"
            if idx < len(token_candidates) - 1:
                await asyncio.sleep(0.2)

        if evicted_any:
            await self._store.atomic_save()
        return None, last_error

    async def _send_like_with_retry(
        self,
        url: str,
        enc_payload: bytes,
        base_headers: Dict[str, str],
        token_entry: Dict[str, Any],
        target_uid: int,
        controller: AdaptiveConcurrencyController,
        max_retries: int,
        stats: Dict[str, int],
        other_reasons: Counter[str],
    ) -> bool:
        assert self.session is not None
        uid = token_entry["uid"]
        headers = dict(base_headers)
        headers["Authorization"] = f"Bearer {token_entry['token']}"

        for attempt in range(max_retries + 1):
            if attempt > 0:
                stats["retried"] += 1

            async with controller.slot():
                try:
                    async with self.session.post(url, data=enc_payload, headers=headers) as resp:
                        # Always read full response body so aiohttp returns the socket to the keep-alive pool.
                        body = await resp.read()
                        status = resp.status
                        retry_after = _parse_retry_after(resp.headers)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    stats["network_errors"] += 1
                    await controller.on_transient_error()
                    if attempt < max_retries:
                        await asyncio.sleep(backoff_delay(attempt, base=0.15, cap=1.5))
                        continue
                    return False

            if status == 200:
                stats["http_200"] += 1
                self._store.record_like_sent(uid, target_uid)
                await controller.on_success()
                return True

            if status == 401:
                stats["http_401"] += 1
                stats["quarantined_401"] += 1
                self._store.mark_token_expired(uid, "LikeProfile HTTP 401")
                return False

            if status == 403:
                stats["http_403"] += 1
                stats["quarantined_401"] += 1
                self._store.mark_token_expired(uid, "LikeProfile HTTP 403")
                return False

            if status == 429:
                stats["http_429"] += 1
                await controller.on_rate_limit(retry_after)
                if attempt < max_retries:
                    await asyncio.sleep(backoff_delay(attempt, base=0.25, cap=2.0, retry_after=retry_after))
                    continue
                return False

            if status >= 500:
                stats["http_5xx"] += 1
                await controller.on_transient_error()
                if attempt < max_retries:
                    await asyncio.sleep(backoff_delay(attempt, base=0.2, cap=1.5))
                    continue
                return False

            stats["http_other"] += 1
            body_text = body[:120].decode("utf-8", errors="replace").strip() if body else ""
            reason_key = f"{status}:{body_text or 'empty'}"
            other_reasons[reason_key] += 1
            if status == 400 and "DAILY_LIKE_PROFILE_LIMIT" in body_text:
                stats["http_400_daily_limit"] += 1
                self._store.mark_sender_daily_limited(uid, reason=body_text)
            return False

        return False

    async def _poll_settled_profile(
        self,
        target_uid: int,
        resolved_region: str,
        likes_before: int,
    ) -> Optional[Dict[str, Any]]:
        """Polls GetPlayerPersonalShow until like commits stabilize or max settle window elapses."""
        rt = self._settings.runtime
        deadline = time.monotonic() + rt.settle_max_wait
        await asyncio.sleep(min(rt.settle_initial_wait, rt.settle_max_wait))

        best_profile: Optional[Dict[str, Any]] = None
        last_likes: Optional[int] = None

        while True:
            prof, _err = await self.query_player_profile(target_uid, resolved_region, retries=2)
            if prof:
                if best_profile is None or prof["likes"] >= best_profile["likes"]:
                    best_profile = prof
                current_likes = prof["likes"]
                # Stabilized when two consecutive probes agree above the initial like count.
                if last_likes is not None and current_likes == last_likes and current_likes > likes_before:
                    return best_profile
                last_likes = current_likes

            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                return best_profile
            await asyncio.sleep(min(rt.settle_poll_interval, remaining))

    async def dispatch_likes(
        self,
        target_uid: int,
        region: str,
        requested_count: int,
    ) -> Dict[str, Any]:
        """Dispatches likes using rotated tokens, warm keep-alive sockets, and AIMD protection."""
        start_mono = time.monotonic()
        await self.init_session()

        ob = self._settings.ob
        rt = self._settings.runtime
        target_reg = (region or "GLOBAL").strip().upper()
        cluster = ob.resolve_cluster(target_reg)

        if self._store.get_active_count_for_cluster(cluster.name) == 0:
            return {
                "status": "error",
                "http_status": 503,
                "error": (
                    f"No active sender tokens available for cluster {cluster.name} "
                    f"(region {target_reg}). Add accounts for this cluster or refresh tokens."
                ),
                "likes_added": 0,
            }

        # 1. Authoritative initial profile check
        before_profile, prof_err = await self.query_player_profile(target_uid, target_reg)
        if not before_profile:
            if prof_err == "PLAYER_NOT_FOUND":
                return {
                    "status": "error",
                    "http_status": 404,
                    "error": (
                        f"Account UID {target_uid} was not found on {cluster.name} servers "
                        f"(region {target_reg}). Verify UID and region."
                    ),
                    "likes_added": 0,
                }
            return {
                "status": "error",
                "http_status": 503,
                "error": f"Failed to query player profile before dispatch ({prof_err})",
                "likes_added": 0,
            }

        likes_before = before_profile["likes"]
        nickname = before_profile["nickname"]
        level = before_profile["level"]
        resolved_region = (before_profile["region"] or target_reg).strip().upper()
        resolved_cluster = ob.resolve_cluster(resolved_region)

        # 2. Acquire rotated, non-expired, deduplicated sender tokens
        tokens = self._store.acquire_tokens(
            cluster=resolved_cluster.name,
            target_uid=target_uid,
            count=requested_count,
        )
        if not tokens:
            return {
                "status": "error",
                "http_status": 429,
                "error": (
                    f"No eligible unused sender tokens left today for UID {target_uid} "
                    f"in cluster {resolved_cluster.name}."
                ),
                "likes_added": 0,
            }

        # 3. Pre-build encrypted payload and headers once for the entire wave
        like_url = f"{resolved_cluster.gateway_url}{ob.like_profile_path}"
        enc_payload = create_like_payload(target_uid, resolved_region, profile=ob)
        base_headers = ob.like_headers()

        # 4. Sliding-window worker pool (zero barrier stalls; AIMD backs off only on real 429/5xx)
        dispatch_start = time.monotonic()
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        for tok in tokens:
            queue.put_nowait(tok)

        controller = AdaptiveConcurrencyController(
            min_concurrency=rt.like_min_concurrency,
            max_concurrency=rt.like_max_concurrency,
            initial_concurrency=rt.like_max_concurrency,
            increase_after=25,
            default_cooldown=0.4,
        )
        stats: Dict[str, int] = {
            "http_200": 0,
            "http_401": 0,
            "http_403": 0,
            "http_429": 0,
            "http_5xx": 0,
            "http_other": 0,
            "http_400_daily_limit": 0,
            "network_errors": 0,
            "retried": 0,
            "quarantined_401": 0,
        }
        other_reasons: Counter[str] = Counter()

        async def _worker() -> None:
            while True:
                try:
                    tok_entry = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    await self._send_like_with_retry(
                        url=like_url,
                        enc_payload=enc_payload,
                        base_headers=base_headers,
                        token_entry=tok_entry,
                        target_uid=target_uid,
                        controller=controller,
                        max_retries=rt.like_retry_max,
                        stats=stats,
                        other_reasons=other_reasons,
                    )
                finally:
                    queue.task_done()

        worker_count = max(1, min(len(tokens), rt.like_max_concurrency))
        workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        await asyncio.gather(*workers)
        dispatch_seconds = round(time.monotonic() - dispatch_start, 3)

        if stats["quarantined_401"] > 0 or stats["http_400_daily_limit"] > 0:
            await self._store.atomic_save()

        # 5. Adaptive settle polling
        after_profile = await self._poll_settled_profile(target_uid, resolved_region, likes_before)
        if after_profile:
            likes_after = after_profile["likes"]
            likes_added = max(0, likes_after - likes_before)
            nickname = after_profile["nickname"] or nickname
            level = after_profile["level"] or level
        else:
            likes_after = likes_before
            likes_added = 0

        total_duration = round(time.monotonic() - start_mono, 2)
        delivery_stats = {
            **stats,
            "other_reasons": dict(other_reasons),
            "dispatch_seconds": dispatch_seconds,
            "cluster": resolved_cluster.name,
            "final_concurrency_limit": controller.current_limit,
        }
        self.last_dispatch_stats = {
            "timestamp": int(time.time()),
            "target_uid": target_uid,
            "region": resolved_region,
            "likes_added": likes_added,
            "tokens_dispatched": len(tokens),
            **delivery_stats,
        }

        logger.info(
            "Like dispatch uid=%d region=%s cluster=%s dispatched=%d added=+%d in %.2fs (wire=%.2fs) stats=%s other_reasons=%s",
            target_uid,
            resolved_region,
            resolved_cluster.name,
            len(tokens),
            likes_added,
            total_duration,
            dispatch_seconds,
            stats,
            dict(other_reasons),
        )

        # 6. Non-blocking Telegram report
        self._notifier.schedule_report(
            format_like_delivery_report(
                name=nickname,
                uid=target_uid,
                region=resolved_region,
                level=level,
                before=likes_before,
                added=likes_added,
                after=likes_after,
                duration=total_duration,
                dispatched=len(tokens),
                http_200=stats["http_200"],
                http_429=stats["http_429"],
                quarantined_401=stats["quarantined_401"],
                http_other=stats["http_other"],
                http_400_daily_limit=stats["http_400_daily_limit"],
            )
        )

        return {
            "status": "success",
            "player": {
                "uid": target_uid,
                "nickname": nickname,
                "region": resolved_region,
                "level": level,
            },
            "likes_before": likes_before,
            "likes_after": likes_after,
            "likes_added": likes_added,
            "tokens_dispatched": len(tokens),
            "requests_successful": stats["http_200"],
            "duration_seconds": total_duration,
            "delivery_stats": delivery_stats,
        }


like_dispatcher = LikeDispatcher()
