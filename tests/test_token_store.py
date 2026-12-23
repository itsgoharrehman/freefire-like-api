# -*- coding: utf-8 -*-
"""Tests for TokenStore rotation, daily dedup, cluster isolation, priority selection, and atomic persistence."""
from __future__ import annotations

import json
import time
import pytest

from core.auth_client import AuthOutcome, AuthResult
from core.token_store import TokenStore, _next_reset_timestamp, _reset_cycle_key
from tests.conftest import build_isolated_stack, make_jwt


def test_rotation_and_per_target_daily_dedup(tmp_path, monkeypatch):
    accounts = [
        {"uid": str(1000 + i), "password": f"pw{i}", "region": "BD", "level": 20 + i}
        for i in range(6)
    ]
    tokens = [
        {
            "uid": str(1000 + i),
            "token": make_jwt(1000 + i, "BD", 20000),
            "status": "ACTIVE",
            "exp": int(time.time()) + 20000,
        }
        for i in range(6)
    ]
    stack = build_isolated_stack(tmp_path, monkeypatch, accounts=accounts, tokens=tokens)
    store: TokenStore = stack["store"]

    # First acquisition for target A picks top 3 by level (1005, 1004, 1003)
    batch1 = store.acquire_tokens("GLOBAL_BP", target_uid=999111, count=3)
    uids1 = [b["uid"] for b in batch1]
    assert uids1 == ["1005", "1004", "1003"]
    for u in uids1:
        store.record_like_sent(u, 999111)

    # Next acquisition for a DIFFERENT target B rotates to unused tokens (1002, 1001, 1000)
    batch2 = store.acquire_tokens("GLOBAL_BP", target_uid=999222, count=3)
    uids2 = [b["uid"] for b in batch2]
    assert uids2 == ["1002", "1001", "1000"]

    # Acquisition for target A again excludes uids1 (already liked target A today)
    batch3 = store.acquire_tokens("GLOBAL_BP", target_uid=999111, count=6)
    uids3 = [b["uid"] for b in batch3]
    assert set(uids3) == {"1002", "1001", "1000"}


def test_cluster_isolation_bd_pk_share_global_bp_ind_separate(tmp_path, monkeypatch):
    accounts = [
        {"uid": "2001", "password": "p1", "region": "BD", "level": 30},
        {"uid": "2002", "password": "p2", "region": "PK", "level": 25},
        {"uid": "2003", "password": "p3", "region": "IND", "level": 40},
    ]
    tokens = [
        {"uid": "2001", "token": make_jwt(2001, "BD"), "status": "ACTIVE"},
        {"uid": "2002", "token": make_jwt(2002, "PK"), "status": "ACTIVE"},
        {"uid": "2003", "token": make_jwt(2003, "IND"), "status": "ACTIVE"},
    ]
    stack = build_isolated_stack(tmp_path, monkeypatch, accounts=accounts, tokens=tokens)
    store: TokenStore = stack["store"]

    bp_tokens = store.acquire_tokens("GLOBAL_BP", target_uid=777, count=10)
    assert {t["uid"] for t in bp_tokens} == {"2001", "2002"}

    ind_tokens = store.acquire_tokens("IND", target_uid=777, count=10)
    assert {t["uid"] for t in ind_tokens} == {"2003"}

    am_tokens = store.acquire_tokens("AMERICAS", target_uid=777, count=10)
    assert am_tokens == []


def test_due_selection_priority_and_quarantine_skip(tmp_path, monkeypatch):
    now = int(time.time())
    accounts = [
        {"uid": "3001", "password": "p", "region": "BD"},  # missing
        {"uid": "3002", "password": "p", "region": "BD"},  # expired
        {"uid": "3003", "password": "p", "region": "BD"},  # expiring soon (1800s)
        {"uid": "3004", "password": "p", "region": "BD"},  # fresh (25000s)
        {"uid": "3005", "password": "p", "region": "BD"},  # quarantined
    ]
    tokens = [
        {"uid": "3002", "token": make_jwt(3002, "BD", -100), "status": "ACTIVE", "exp": now - 100},
        {"uid": "3003", "token": make_jwt(3003, "BD", 1800), "status": "ACTIVE", "exp": now + 1800},
        {"uid": "3004", "token": make_jwt(3004, "BD", 25000), "status": "ACTIVE", "exp": now + 25000},
        {"uid": "3005", "token": "", "status": "QUARANTINED", "exp": 0},
    ]
    stack = build_isolated_stack(tmp_path, monkeypatch, accounts=accounts, tokens=tokens)
    store: TokenStore = stack["store"]

    due, skipped_fresh, skipped_q = store.select_due_accounts(expiry_buffer_seconds=7200)
    assert [a["uid"] for a in due] == ["3001", "3002", "3003"]
    assert skipped_fresh == 1
    assert skipped_q == 1

    due_forced, skipped_fresh2, skipped_q2 = store.select_due_accounts(
        expiry_buffer_seconds=7200,
        force=True,
        include_quarantined=True,
    )
    assert {a["uid"] for a in due_forced} == {"3001", "3002", "3003", "3004", "3005"}
    assert skipped_fresh2 == 0
    assert skipped_q2 == 0


@pytest.mark.asyncio
async def test_transient_error_preserves_live_token_and_atomic_save_persists(tmp_path, monkeypatch):
    accounts = [{"uid": "4001", "password": "p", "region": "BD"}]
    live_tok = make_jwt(4001, "BD", 20000)
    tokens = [{"uid": "4001", "token": live_tok, "status": "ACTIVE", "exp": int(time.time()) + 20000}]
    stack = build_isolated_stack(tmp_path, monkeypatch, accounts=accounts, tokens=tokens)
    store: TokenStore = stack["store"]

    # Transient rate limit must NOT erase an already-valid active token
    store.apply_auth_result(
        accounts[0],
        AuthResult(uid="4001", outcome=AuthOutcome.RATE_LIMITED, http_status=429, error_detail="GOP 429"),
    )
    assert store.get_stats()["active_tokens"] == 1

    # Permanent credential failure quarantines and persists cleanly to disk
    store.apply_auth_result(
        accounts[0],
        AuthResult(uid="4001", outcome=AuthOutcome.INVALID_CREDENTIALS, error_detail="bad password"),
    )
    await store.atomic_save()

    reloaded = TokenStore(settings_mgr=stack["settings"])
    stats = reloaded.get_stats()
    assert stats["active_tokens"] == 0
    assert stats["quarantined_tokens"] == 1
    on_disk = json.loads(stack["tokens_file"].read_text(encoding="utf-8"))
    assert on_disk["tokens"][0]["status"] == "QUARANTINED"


@pytest.mark.asyncio
async def test_daily_limit_cooldown_drain_ranking_and_bd_reset_cycle(tmp_path, monkeypatch):
    # Check reset cycle rollover for BDT (UTC+6) resetting at 00:00 BDT (18:00 UTC)
    before_bd_midnight = 1798048790.0  # 2026-12-23 17:59:50 UTC == 23:59:50 BDT
    after_bd_midnight = 1798048810.0   # 2026-12-23 18:00:10 UTC == 00:00:10 BDT
    assert _reset_cycle_key(before_bd_midnight, utc_offset_hours=6.0, reset_hour_local=0) == "2026-12-23"
    assert _reset_cycle_key(after_bd_midnight, utc_offset_hours=6.0, reset_hour_local=0) == "2026-12-24"
    assert _next_reset_timestamp(before_bd_midnight, utc_offset_hours=6.0, reset_hour_local=0) == 1798048800

    accounts = [
        {"uid": "5001", "password": "p1", "region": "BD", "level": 40},
        {"uid": "5002", "password": "p2", "region": "BD", "level": 22},
        {"uid": "5003", "password": "p3", "region": "BD", "level": 21},
    ]
    tokens = [
        {"uid": "5001", "token": make_jwt(5001, "BD", 20000), "status": "ACTIVE"},
        {"uid": "5002", "token": make_jwt(5002, "BD", 20000), "status": "ACTIVE"},
        {"uid": "5003", "token": make_jwt(5003, "BD", 20000), "status": "ACTIVE"},
    ]
    stack = build_isolated_stack(tmp_path, monkeypatch, accounts=accounts, tokens=tokens)
    store: TokenStore = stack["store"]

    until_ts = store.mark_sender_daily_limited("5001", cooldown_seconds=3600)
    assert until_ts > int(time.time())
    assert store.get_stats()["daily_limited_tokens"] == 1

    # While 5001 is cooled down, acquire_tokens skips it and selects clean 5002, 5003
    picked = store.acquire_tokens("GLOBAL_BP", target_uid=888111, count=10)
    assert [t["uid"] for t in picked] == ["5002", "5003"]

    # Persistence keeps daily_limited_until and daily_limit_hits across reload
    await store.atomic_save()
    reloaded = TokenStore(settings_mgr=stack["settings"])
    assert reloaded.get_stats()["daily_limited_tokens"] == 1

    # Even once cooldown expires, 5001 has daily_limit_hits=1 so clean 0-hit tokens outrank it
    reloaded._tokens_by_uid["5001"]["daily_limited_until"] = int(time.time()) - 10
    reloaded._tokens_by_uid["5002"]["last_used_at"] = 0.0
    reloaded._tokens_by_uid["5003"]["last_used_at"] = 0.0
    picked_after = reloaded.acquire_tokens("GLOBAL_BP", target_uid=888222, count=10)
    assert [t["uid"] for t in picked_after] == ["5002", "5003", "5001"]
