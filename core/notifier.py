# -*- coding: utf-8 -*-
"""Non-blocking async Telegram broadcast notifier powered by persistent aiohttp."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Set
import aiohttp

from config.settings import SettingsManager, settings

logger = logging.getLogger("like_api.notifier")


class Notifier:
    """Optional non-blocking Telegram notifier for delivery and refresh events."""

    def __init__(
        self,
        settings_mgr: Optional[SettingsManager] = None,
        api_base_url: str = "https://api.telegram.org",
    ) -> None:
        self._settings = settings_mgr or settings
        self._api_base_url = api_base_url.rstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None
        self._pending_tasks: Set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        rt = self._settings.runtime
        return bool(rt.telegram_bot_token and rt.telegram_chat_id)

    async def init_session(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=10, keepalive_timeout=60.0)
            timeout = aiohttp.ClientTimeout(total=5.0)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)

    async def close_session(self, drain_timeout: float = 2.0) -> None:
        if self._pending_tasks:
            done, pending = await asyncio.wait(self._pending_tasks, timeout=drain_timeout)
            for task in pending:
                task.cancel()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def send_report(self, text: str) -> bool:
        rt = self._settings.runtime
        if not rt.telegram_bot_token or not rt.telegram_chat_id:
            return False

        await self.init_session()
        assert self._session is not None
        url = f"{self._api_base_url}/bot{rt.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": rt.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            async with self._session.post(url, json=payload) as resp:
                await resp.read()
                if resp.status != 200:
                    logger.warning("Telegram report returned HTTP %d", resp.status)
                    return False
                return True
        except Exception as exc:
            logger.warning("Telegram report delivery failed: %s", exc)
            return False

    def schedule_report(self, text: str) -> Optional[asyncio.Task]:
        """Schedules Telegram delivery without blocking the caller's HTTP response."""
        if not self.enabled:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(self.send_report(text))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task


def format_like_delivery_report(
    name: str,
    uid: int,
    region: str,
    level: int,
    before: int,
    added: int,
    after: int,
    duration: float,
    dispatched: int = 0,
    http_200: int = 0,
    http_429: int = 0,
    quarantined_401: int = 0,
) -> str:
    lines = [
        "<b>Like Delivery Complete</b>",
        f"Name: {name}",
        f"UID: {uid}",
        f"Region: {region}",
        f"Level: {level}",
        f"Before: {before}",
        f"Added: +{added}",
        f"After: {after}",
        f"Time: {duration:.1f}s",
    ]
    if dispatched > 0:
        lines.append(f"Dispatched: {dispatched} (200={http_200}, 429={http_429}, 401={quarantined_401})")
    return "\n".join(lines)


def format_token_refresh_report(
    total: int,
    active: int,
    failed: int,
    duration: float,
    refreshed: Optional[int] = None,
    skipped_fresh: int = 0,
    transient_failed: int = 0,
    quarantined: int = 0,
    rate_limited: int = 0,
    remaining_due: int = 0,
) -> str:
    lines = [
        "<b>Token Refresh Complete</b>",
        f"Total Accounts: {total}",
        f"Active Pool: {active}",
        f"Failed/Inactive: {failed}",
    ]
    if refreshed is not None:
        lines.append(f"Refreshed Now: {refreshed} (Skipped Fresh: {skipped_fresh})")
    if transient_failed or quarantined or rate_limited:
        lines.append(
            f"Transient: {transient_failed} | Quarantined: {quarantined} | 429 Hits: {rate_limited}"
        )
    if remaining_due > 0:
        lines.append(f"Remaining Due (Next Tick): {remaining_due}")
    lines.append(f"Duration: {duration:.1f}s")
    return "\n".join(lines)


notifier = Notifier()
