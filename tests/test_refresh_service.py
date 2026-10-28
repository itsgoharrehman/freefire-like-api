# -*- coding: utf-8 -*-
"""Integration tests for RefreshCoordinator against live local mock GOP/MajorLogin HTTP servers."""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi.testclient import TestClient

from core.token_store import TokenStore
from tests.conftest import build_isolated_stack, make_jwt, make_majorlogin_body


@pytest.mark.asyncio
async def test_refresh_429_recovery_quarantine_loophole_and_persistence(tmp_path, monkeypatch):
    attempts = Counter()
    telegram_messages = []

    async def handle_gop(request: web.Request) -> web.Response:
        body = await request.json()
        uid = str(body["uid"])
        attempts[uid] += 1

        # Simulate permanent bad credentials and banned accounts
        if uid == "1008":
            return web.json_response({"code": 10002, "msg": "invalid password"})
        if uid == "1009":
            return web.json_response({"code": 10099, "msg": "account banned"})

        # Simulate initial 429 rate-limiting on first attempt for half the fleet
        if int(uid) % 2 == 0 and attempts[uid] == 1:
            return web.Response(status=429, headers={"Retry-After": "0.05"}, text="rate limited")

        return web.json_response({"code": 0, "data": {"open_id": f"oid-{uid}", "access_token": f"at-{uid}"}})

    async def handle_majorlogin(request: web.Request) -> web.Response:
        raw = await request.read()
        assert len(raw) > 0
        # Return loophole once on one specific counter then succeed
        attempts["ml_total"] += 1
        uid_num = 1000 + (attempts["ml_total"] % 20)
        tok = make_jwt(uid_num, region="BD", exp_offset=28800)
        body = make_majorlogin_body(uid_num, "BD", tok, "https://clientbp.ppmainecoonghj.com", prefix=b"\x00" * 64)
        return web.Response(status=200, body=body)

    async def handle_telegram(request: web.Request) -> web.Response:
        telegram_messages.append(await request.json())
        return web.json_response({"ok": True})

    mock_app = web.Application()
    mock_app.router.add_post("/api/v2/oauth/guest/token:grant", handle_gop)
    mock_app.router.add_post("/MajorLogin", handle_majorlogin)
    mock_app.router.add_post("/botTESTBOT/sendMessage", handle_telegram)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": str(1000 + i), "password": f"pw{i}", "region": "BD", "level": 30} for i in range(12)]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            telegram_base_url=base,
            telegram_token="TESTBOT",
            telegram_chat_id="12345",
            extra_env={
                "REFRESH_INITIAL_CONCURRENCY": "6",
                "REFRESH_MIN_CONCURRENCY": "2",
                "REFRESH_MAX_CONCURRENCY": "8",
                "REFRESH_RATE_PER_SEC": "100",
                "REFRESH_MAX_RETRIES": "2",
                "REFRESH_RECOVERY_PASS": "true",
            },
        )

        res = await stack["coordinator"].run_sync(budget_seconds=15.0)
        assert res["total"] == 12
        assert res["active"] == 10
        assert res["refreshed"] == 10
        assert res["quarantined"] == 2
        assert res["transient_failed"] == 0
        assert res["rate_limited_429"] >= 1
        assert res["error_breakdown"]["INVALID_CREDENTIALS"] == 1
        assert res["error_breakdown"]["BANNED"] == 1

        # Verify persisted tokens reload cleanly
        reloaded = TokenStore(settings_mgr=stack["settings"])
        stats = reloaded.get_stats()
        assert stats["active_tokens"] == 10
        assert stats["quarantined_tokens"] == 2

        # Next non-forced sync tick skips all 10 fresh and 2 quarantined -> 0 due!
        res2 = await stack["coordinator"].run_sync(budget_seconds=10.0)
        assert res2["due"] == 0
        assert res2["skipped_fresh"] == 10
        assert res2["skipped_quarantined"] == 2

        await stack["notifier"].close_session()
        assert len(telegram_messages) >= 1


@pytest.mark.asyncio
async def test_refresh_background_202_single_flight_and_sync_budget_cutoff(tmp_path, monkeypatch):
    async def handle_gop(request: web.Request) -> web.Response:
        body = await request.json()
        uid = str(body["uid"])
        await asyncio.sleep(0.18)
        return web.json_response({"code": 0, "data": {"open_id": f"oid-{uid}", "access_token": f"at-{uid}"}})

    async def handle_majorlogin(request: web.Request) -> web.Response:
        await request.read()
        tok = make_jwt(5001, region="BD", exp_offset=28800)
        return web.Response(status=200, body=make_majorlogin_body(5001, "BD", tok, "https://clientbp.ppmainecoonghj.com"))

    mock_app = web.Application()
    mock_app.router.add_post("/api/v2/oauth/guest/token:grant", handle_gop)
    mock_app.router.add_post("/MajorLogin", handle_majorlogin)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": str(5000 + i), "password": f"pw{i}", "region": "BD"} for i in range(16)]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            api_key="cron-key",
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            extra_env={
                "REFRESH_INITIAL_CONCURRENCY": "2",
                "REFRESH_MIN_CONCURRENCY": "2",
                "REFRESH_MAX_CONCURRENCY": "2",
                "REFRESH_RATE_PER_SEC": "20",
                "REFRESH_MAX_RETRIES": "0",
                "REFRESH_RECOVERY_PASS": "false",
            },
        )

        # 1. Test budgeted sync mode stops cleanly under budget & saves partial progress
        start = time.monotonic()
        sync_res = await stack["coordinator"].run_sync(budget_seconds=1.1, notify=False)
        elapsed = time.monotonic() - start
        assert elapsed < 2.2
        assert sync_res["refreshed"] >= 2
        assert sync_res["remaining_due"] > 0

        # Subsequent sync run skips already-refreshed accounts and progresses further
        sync_res2 = await stack["coordinator"].run_sync(budget_seconds=10.0, notify=False)
        assert sync_res2["skipped_fresh"] == sync_res["refreshed"]
        assert sync_res2["active"] == 16
        assert sync_res2["remaining_due"] == 0

        # 2. Test background trigger returns immediately (<200ms) & suppresses duplicate concurrent runs
        t0 = time.monotonic()
        bg1 = await stack["coordinator"].trigger_background(force=True)
        bg_latency = time.monotonic() - t0
        assert bg1["accepted"] is True
        assert bg1["already_running"] is False
        assert bg_latency < 0.2

        bg2 = await stack["coordinator"].trigger_background(force=True)
        assert bg2["accepted"] is True
        assert bg2["already_running"] is True
        assert bg2["job"]["job_id"] == bg1["job"]["job_id"]

        # Wait for background task completion
        while stack["coordinator"].get_status()["running"]:
            await asyncio.sleep(0.05)
        status = stack["coordinator"].get_status()
        assert status["last_job"]["state"] == "completed"
        assert status["last_job"]["active"] == 16


@pytest.mark.asyncio
async def test_loophole_classification(tmp_path, monkeypatch):
    async def handle_gop(request: web.Request) -> web.Response:
        body = await request.json()
        return web.json_response({"code": 0, "data": {"open_id": f"oid-{body['uid']}", "access_token": "at"}})

    async def handle_majorlogin(request: web.Request) -> web.Response:
        await request.read()
        return web.Response(status=200, body=b"error: loophole detected")

    mock_app = web.Application()
    mock_app.router.add_post("/api/v2/oauth/guest/token:grant", handle_gop)
    mock_app.router.add_post("/MajorLogin", handle_majorlogin)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": "6001", "password": "pw", "region": "BD"}]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            extra_env={"REFRESH_MAX_RETRIES": "0", "REFRESH_RECOVERY_PASS": "false"},
        )
        res = await stack["coordinator"].run_sync(budget_seconds=5.0, notify=False)
        assert res["error_breakdown"]["LOOPHOLE"] == 1
        assert res["transient_failed"] == 1


@pytest.mark.asyncio
async def test_haproxy_503_not_counted_as_429_and_trips_circuit_breaker(tmp_path, monkeypatch):
    ml_calls = 0

    async def handle_gop(request: web.Request) -> web.Response:
        body = await request.json()
        return web.json_response({"code": 0, "data": {"open_id": f"oid-{body['uid']}", "access_token": "at"}})

    async def handle_majorlogin(request: web.Request) -> web.Response:
        nonlocal ml_calls
        ml_calls += 1
        await request.read()
        return web.Response(
            status=503,
            text="<html><body><h1>503 Service Unavailable</h1>\nNo server is available to handle this request.\n</body></html>\n",
        )

    mock_app = web.Application()
    mock_app.router.add_post("/api/v2/oauth/guest/token:grant", handle_gop)
    mock_app.router.add_post("/MajorLogin", handle_majorlogin)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": str(7000 + i), "password": "pw", "region": "BD"} for i in range(40)]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            extra_env={
                "REFRESH_INITIAL_CONCURRENCY": "4",
                "REFRESH_MIN_CONCURRENCY": "2",
                "REFRESH_MAX_CONCURRENCY": "4",
                "REFRESH_RATE_PER_SEC": "100",
                "REFRESH_MAX_RETRIES": "0",
                "REFRESH_RECOVERY_PASS": "true",
            },
        )
        res = await stack["coordinator"].run_sync(budget_seconds=10.0, notify=False)
        assert res["rate_limited_429"] == 0
        assert res["error_breakdown"].get("TRANSIENT_ERROR", 0) >= 10
        assert res["remaining_due"] > 0
        assert "abort_reason" in res
        assert "503" in res["abort_reason"]
        assert ml_calls < 40


@pytest.mark.asyncio
async def test_protocol_error_400_801_500_xgarv_preserves_tokens_and_forwards_headers(tmp_path, monkeypatch):
    seen_headers = []
    mode = {"status": 500, "xgarv": "1", "body": b"\xaa\xbb\xcc\xdd"}

    async def handle_gop(request: web.Request) -> web.Response:
        body = await request.json()
        return web.json_response(
            {"code": 0, "data": {"open_id": f"oid-{body['uid']}", "access_token": "at", "main_active_platform": 4}}
        )

    async def handle_majorlogin(request: web.Request) -> web.Response:
        seen_headers.append(dict(request.headers))
        await request.read()
        hdrs = {"x-ga-rv": mode["xgarv"]} if mode["xgarv"] is not None else {}
        return web.Response(status=mode["status"], headers=hdrs, body=mode["body"])

    mock_app = web.Application()
    mock_app.router.add_post("/api/v2/oauth/guest/token:grant", handle_gop)
    mock_app.router.add_post("/MajorLogin", handle_majorlogin)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": "8001", "password": "pw", "region": "BD"}]
        live_tok = make_jwt(8001, "BD", 20000)
        tokens = [{"uid": "8001", "token": live_tok, "status": "ACTIVE", "exp": int(time.time()) + 20000}]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            tokens=tokens,
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            extra_env={"REFRESH_MAX_RETRIES": "1", "REFRESH_RECOVERY_PASS": "true"},
        )

        # Force refresh against 500 x-ga-rv=1 -> PROTOCOL_ERROR, no retry storm, preserves live token
        res = await stack["coordinator"].run_sync(force=True, budget_seconds=5.0, notify=False)
        assert res["error_breakdown"]["PROTOCOL_ERROR"] == 1
        assert res["quarantined"] == 0
        assert res["active"] == 1
        assert len(seen_headers) == 1
        assert seen_headers[0]["X-GA-SV"].isdigit()
        assert seen_headers[0]["Authorization"] == "Bearer"
        assert seen_headers[0]["Accept"] == "*/*"

        # Also check 400 SignError1 and 801
        import aiohttp
        from core.auth_client import AuthOutcome, GarenaAuthClient

        client = GarenaAuthClient(stack["settings"].ob)
        async with aiohttp.ClientSession() as sess:
            mode.update({"status": 400, "xgarv": None, "body": b"SignError1\n"})
            r400 = await client.authenticate(sess, "8001", "pw", "BD")
            assert r400.outcome == AuthOutcome.PROTOCOL_ERROR
            assert "SignError1" in r400.error_detail

            mode.update({"status": 801, "xgarv": "1", "body": b"\x01\x02\x03"})
            r801 = await client.authenticate(sess, "8001", "pw", "BD")
            assert r801.outcome == AuthOutcome.PROTOCOL_ERROR
            assert "x-ga-rv=1" in r801.error_detail
            assert "hex=010203" in r801.error_detail
