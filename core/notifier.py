# -*- coding: utf-8 -*-
"""Non-blocking async Telegram broadcast notifier powered by persistent aiohttp."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from typing import Any, Dict, Optional, Set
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
        self._last_delivery: Optional[Dict[str, Any]] = None

    @property
    def enabled(self) -> bool:
        rt = self._settings.runtime
        return bool(rt.telegram_bot_token and rt.telegram_chat_id)

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "last_delivery": dict(self._last_delivery) if self._last_delivery else None,
        }

    async def init_session(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=10, keepalive_timeout=60.0)
            timeout = aiohttp.ClientTimeout(total=8.0, connect=4.0)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)

    async def close_session(self, drain_timeout: float = 2.0) -> None:
        if self._pending_tasks:
            _done, pending = await asyncio.wait(self._pending_tasks, timeout=drain_timeout)
            for task in pending:
                task.cancel()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    @staticmethod
    def _extract_error_description(body: bytes) -> str:
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                desc = parsed.get("description")
                if desc:
                    return str(desc)
        except Exception:
            pass
        return body.decode("utf-8", errors="replace")[:200].strip()

    async def send_report(self, text: str, retries: int = 1) -> bool:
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

        for attempt in range(max(0, retries) + 1):
            try:
                async with self._session.post(url, json=payload) as resp:
                    body = await resp.read()
                    if resp.status == 200:
                        self._last_delivery = {
                            "ok": True,
                            "http_status": 200,
                            "error": "",
                            "timestamp": int(time.time()),
                        }
                        return True

                    desc = self._extract_error_description(body)
                    self._last_delivery = {
                        "ok": False,
                        "http_status": resp.status,
                        "error": desc,
                        "timestamp": int(time.time()),
                    }
                    logger.warning("Telegram report returned HTTP %d: %s", resp.status, desc)
                    if resp.status >= 500 and attempt < retries:
                        await asyncio.sleep(0.5)
                        continue
                    return False
            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}"
                self._last_delivery = {
                    "ok": False,
                    "http_status": 0,
                    "error": err_str,
                    "timestamp": int(time.time()),
                }
                logger.warning("Telegram report delivery failed: %s", err_str)
                if attempt < retries:
                    await asyncio.sleep(0.5)
                    continue
                return False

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
    http_other: int = 0,
    http_400_daily_limit: int = 0,
) -> str:
    safe_name = html.escape(str(name or ""))
    safe_region = html.escape(str(region or ""))
    lines = [
        "❤️ <b>Like Delivery Complete</b>",
        "",
        f"👤 <b>Name:</b> {safe_name}",
        f"🆔 <b>UID:</b> <code>{uid}</code>",
        f"🌍 <b>Region:</b> {safe_region}",
        f"🎖 <b>Level:</b> {level}",
        f"📈 <b>Before:</b> {before:,}",
        f"🚀 <b>Added:</b> +{added:,}",
        f"💎 <b>After:</b> {after:,}",
    ]
    if dispatched > 0:
        lines.append(f"📤 <b>Dispatched:</b> {dispatched:,}")
        lines.append(f"✅ <b>Accepted:</b> {http_200:,}")
    if http_400_daily_limit > 0:
        lines.append(f"⛔ <b>Sender Limit (400):</b> {http_400_daily_limit:,}")
    remaining_other = max(0, http_other - http_400_daily_limit)
    if remaining_other > 0:
        lines.append(f"⚠️ <b>Other Rejected:</b> {remaining_other:,}")
    if http_429 > 0:
        lines.append(f"⚠️ <b>Rate Limited (429):</b> {http_429:,}")
    if quarantined_401 > 0:
        lines.append(f"🔒 <b>Expired (401/403):</b> {quarantined_401:,}")
    lines.append(f"⏱ <b>Time:</b> {duration:.1f}s")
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
        "⚡ <b>Token Refresh Complete</b>",
        "",
        f"📊 <b>Total:</b> {total:,}",
        f"🟢 <b>Active:</b> {active:,}",
        f"🔴 <b>Failed:</b> {failed:,}",
    ]
    if refreshed is not None:
        lines.append(f"🔄 <b>Refreshed:</b> {refreshed:,}")
        lines.append(f"⏭ <b>Skipped Fresh:</b> {skipped_fresh:,}")
    if transient_failed > 0:
        lines.append(f"🟡 <b>Transient Failed:</b> {transient_failed:,}")
    if quarantined > 0:
        lines.append(f"🚫 <b>Quarantined:</b> {quarantined:,}")
    if rate_limited > 0:
        lines.append(f"⚠️ <b>Rate Limited (429):</b> {rate_limited:,}")
    if remaining_due > 0:
        lines.append(f"⏳ <b>Remaining Due:</b> {remaining_due:,}")
    lines.append(f"⏱ <b>Duration:</b> {duration:.1f}s")
    return "\n".join(lines)


notifier = Notifier()
