# -*- coding: utf-8 -*-
"""Standalone CLI runner for adaptive token pool refresh."""
from __future__ import annotations

import argparse
import asyncio
import sys

from config.settings import settings
from core.notifier import format_token_refresh_report, notifier
from core.refresh_service import refresh_coordinator
from core.token_store import token_store


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Refresh sender account tokens.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Refresh all accounts even if existing tokens are still fresh.",
    )
    parser.add_argument(
        "--include-quarantined",
        action="store_true",
        help="Retry previously quarantined accounts (invalid credentials/banned).",
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=None,
        help="Optional hard time budget in seconds (omit for full uncapped run).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Skip sending Telegram completion notification.",
    )
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    await token_store.load_async()
    ob = settings.ob
    print(f"OB Profile     : {ob.ob_version} ({ob.app_version})")
    print(f"Loaded Accounts: {len(token_store.accounts)}")

    res = await refresh_coordinator.run_sync(
        budget_seconds=args.budget,
        force=args.force,
        include_quarantined=args.include_quarantined,
        notify=False,
    )

    print(f"Total Accounts : {res['total']}")
    print(f"Due Accounts   : {res['due']} (Skipped Fresh: {res['skipped_fresh']})")
    print(f"Refreshed Now  : {res['refreshed']}")
    print(f"Active Pool    : {res['active']}")
    print(f"Transient Fail : {res['transient_failed']}")
    print(f"Quarantined    : {res['quarantined']}")
    print(f"429 Hits       : {res['rate_limited_429']}")
    print(f"Remaining Due  : {res['remaining_due']}")
    print(f"Errors         : {res['error_breakdown']}")
    print(f"Duration       : {res['duration']}s")

    if not args.no_notify and notifier.enabled:
        report = format_token_refresh_report(
            total=res["total"],
            active=res["active"],
            failed=res["failed"],
            duration=res["duration"],
            refreshed=res["refreshed"],
            skipped_fresh=res["skipped_fresh"],
            transient_failed=res["transient_failed"],
            quarantined=res["quarantined"],
            rate_limited=res["rate_limited_429"],
            remaining_due=res["remaining_due"],
        )
        sent = await notifier.send_report(report)
        print(f"Telegram Report: {'sent' if sent else 'failed'}")

    await notifier.close_session()
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(asyncio.run(main()))
