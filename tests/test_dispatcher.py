# -*- coding: utf-8 -*-
"""Integration tests for LikeDispatcher: keep-alive reuse, 401 eviction, 429 retry, settle polling, non-blocking notifier, and OB hot-reload."""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from httpx import ASGITransport, AsyncClient

from core.token_store import TokenStore
from tests.conftest import build_isolated_stack, make_jwt, make_profile_body


@pytest.mark.asyncio
async def test_dispatcher_keepalive_401_eviction_429_retry_settle_and_nonblocking_telegram(tmp_path, monkeypatch):
    peer_ports = set()
    token_429_seen = set()
    profile_state = {"likes": 500, "likes_received": 0, "settle_scheduled": False}
    seen_release_versions = set()
    telegram_hits = []

    dead_tok_profile = make_jwt(8000, "BD", 20000)
    flaky_429_tok = make_jwt(8001, "BD", 20000)
    slow_tok = make_jwt(8002, "BD", 20000)
    dead_tok_like = make_jwt(8015, "BD", 20000)

    async def handle_profile(request: web.Request) -> web.Response:
        await request.read()
        seen_release_versions.add(request.headers.get("ReleaseVersion"))
        auth = request.headers.get("Authorization", "")
        if auth == f"Bearer {dead_tok_profile}":
            return web.Response(status=401, text="expired")
        body = make_profile_body(
            uid=777888999,
            nickname="TargetHero",
            region="BD",
            level=65,
            likes=profile_state["likes"],
        )
        return web.Response(status=200, body=body)

    async def handle_like(request: web.Request) -> web.Response:
        await request.read()
        seen_release_versions.add(request.headers.get("ReleaseVersion"))
        peer = request.transport.get_extra_info("peername")
        if peer:
            peer_ports.add(peer[1])

        auth = request.headers.get("Authorization", "")
        if auth in (f"Bearer {dead_tok_profile}", f"Bearer {dead_tok_like}"):
            return web.Response(status=401, text="expired")

        if auth == f"Bearer {flaky_429_tok}" and flaky_429_tok not in token_429_seen:
            token_429_seen.add(flaky_429_tok)
            return web.Response(status=429, headers={"Retry-After": "0.05"}, text="too many")

        if auth == f"Bearer {slow_tok}":
            await asyncio.sleep(0.25)

        async def _commit_one():
            await asyncio.sleep(0.12)
            profile_state["likes"] += 1

        asyncio.create_task(_commit_one())
        return web.Response(status=200, body=b"ok")

    async def handle_slow_telegram(request: web.Request) -> web.Response:
        await asyncio.sleep(2.0)
        telegram_hits.append(await request.json())
        return web.json_response({"ok": True})

    mock_app = web.Application()
    mock_app.router.add_post("/GetPlayerPersonalShow", handle_profile)
    mock_app.router.add_post("/LikeProfile", handle_like)
    mock_app.router.add_post("/botSLOWTG/sendMessage", handle_slow_telegram)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [{"uid": str(8000 + i), "password": f"pw{i}", "region": "BD", "level": 30} for i in range(40)]
        tokens = []
        for i in range(40):
            uid_s = str(8000 + i)
            if uid_s == "8000":
                tok = dead_tok_profile
            elif uid_s == "8001":
                tok = flaky_429_tok
            elif uid_s == "8002":
                tok = slow_tok
            elif uid_s == "8015":
                tok = dead_tok_like
            else:
                tok = make_jwt(8000 + i, "BD", 20000)
            tokens.append({"uid": uid_s, "token": tok, "status": "ACTIVE"})

        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            tokens=tokens,
            api_key="disp-key",
            gop_base_url=base,
            global_login_url=base,
            global_gateway_url=base,
            telegram_base_url=base,
            telegram_token="SLOWTG",
            telegram_chat_id="999",
            extra_env={
                "LIKE_MAX_CONCURRENCY": "10",
                "LIKE_MIN_CONCURRENCY": "4",
                "LIKE_MAX_CONNECTIONS": "10",
                "LIKE_RETRY_MAX": "1",
                "SETTLE_INITIAL_WAIT": "0.18",
                "SETTLE_POLL_INTERVAL": "0.15",
                "SETTLE_MAX_WAIT": "1.2",
            },
        )

        app = stack["app"]
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                t0 = time.monotonic()
                resp = await client.get(
                    "/api/v1/like?uid=777888999&region=PK&count=40",
                    headers={"X-API-Key": "disp-key"},
                )
                elapsed = time.monotonic() - t0
                assert resp.status_code == 200
                data = resp.json()

                # Non-blocking Telegram: API returned well before 2.0s Telegram delay
                assert elapsed < 1.8

                # 8000 evicted during profile check; 8015 evicted during LikeProfile -> 38 succeeded
                assert data["likes_before"] == 500
                assert data["likes_after"] == 538
                assert data["likes_added"] == 38
                assert data["requests_successful"] == 38
                assert data["delivery_stats"]["http_429"] == 1
                assert data["delivery_stats"]["retried"] == 1
                assert data["delivery_stats"]["quarantined_401"] == 1
                assert data["delivery_stats"]["cluster"] == "GLOBAL_BP"

                # Proof of HTTP keep-alive reuse: <=10 TCP sockets served ~40 requests
                assert len(peer_ports) <= 10

                # Verify both 401 evictions persisted to disk
                reloaded = TokenStore(settings_mgr=stack["settings"])
                assert reloaded.get_stats()["active_tokens"] == 38
                assert reloaded.get_stats()["expired_tokens"] == 2

                # Cluster mismatch (IND has 0 tokens) fails loudly with 503
                ind_resp = await client.get(
                    "/api/v1/like?uid=777888999&region=IND&count=10",
                    headers={"X-API-Key": "disp-key"},
                )
                assert ind_resp.status_code == 503
                assert "IND" in ind_resp.json()["error"]

                # OB Profile hot-reload check: update ob_profile.json -> POST /api/v1/admin/reload
                prof_data = json.loads(stack["profile_path"].read_text(encoding="utf-8"))
                prof_data["ob_version"] = "OB56"
                stack["profile_path"].write_text(json.dumps(prof_data, indent=2), encoding="utf-8")

                reload_resp = await client.post("/api/v1/admin/reload", headers={"X-API-Key": "disp-key"})
                assert reload_resp.status_code == 200
                assert reload_resp.json()["ob_version"] == "OB56"

                root_resp = await client.get("/")
                assert root_resp.json()["ob_version"] == "OB56"

                # Verify subsequent profile call sends updated ReleaseVersion: OB56 header
                prof_resp = await client.get(
                    "/api/v1/profile?uid=777888999&region=BD",
                    headers={"X-API-Key": "disp-key"},
                )
                assert prof_resp.status_code == 200
                assert "OB56" in seen_release_versions


@pytest.mark.asyncio
async def test_profile_query_failover_across_401_tokens(tmp_path, monkeypatch):
    bad_tok = make_jwt(9001, "BD", 20000)
    good_tok = make_jwt(9002, "BD", 20000)
    seen_tokens = []

    async def handle_profile(request: web.Request) -> web.Response:
        await request.read()
        auth = request.headers.get("Authorization", "")
        seen_tokens.append(auth)
        if auth == f"Bearer {bad_tok}":
            return web.Response(status=401, text="expired")
        return web.Response(status=200, body=make_profile_body(112233, "ValidPlayer", "BD", 50, 1200))

    mock_app = web.Application()
    mock_app.router.add_post("/GetPlayerPersonalShow", handle_profile)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [
            {"uid": "9001", "password": "p1", "region": "BD"},
            {"uid": "9002", "password": "p2", "region": "BD"},
        ]
        tokens = [
            {"uid": "9001", "token": bad_tok, "status": "ACTIVE"},
            {"uid": "9002", "token": good_tok, "status": "ACTIVE"},
        ]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            tokens=tokens,
            global_gateway_url=base,
            global_login_url=base,
            gop_base_url=base,
        )
        prof, err = await stack["dispatcher"].query_player_profile(112233, "BD")
        await stack["dispatcher"].close_session()
        assert err is None
        assert prof is not None
        assert prof["nickname"] == "ValidPlayer"
        assert len(seen_tokens) == 2
        assert stack["store"].get_stats()["expired_tokens"] == 1


@pytest.mark.asyncio
async def test_notifier_html_escape_error_telemetry_and_failures_endpoint(tmp_path, monkeypatch):
    from core.notifier import format_like_delivery_report, format_token_refresh_report

    msg = format_like_delivery_report(
        name="<PRO>&Player",
        uid=12345,
        region="BD",
        level=50,
        before=9602,
        added=122,
        after=9724,
        duration=1.2,
        dispatched=1000,
        http_200=903,
        http_429=0,
        quarantined_401=0,
    )
    assert "❤️ <b>Like Delivery Complete</b>" in msg
    assert "&lt;PRO&gt;&amp;Player" in msg
    assert "<code>12345</code>" in msg
    assert "📈 <b>Before:</b> 9,602" in msg
    assert "📤 <b>Dispatched:</b> 1,000" in msg
    assert "✅ <b>Accepted:</b> 903" in msg
    assert "Rate Limited" not in msg
    assert "Expired" not in msg
    assert "|" not in msg

    msg_warn = format_like_delivery_report(
        name="P2",
        uid=99,
        region="PK",
        level=10,
        before=10,
        added=5,
        after=15,
        duration=0.5,
        dispatched=10,
        http_200=8,
        http_429=1,
        quarantined_401=1,
    )
    assert "⚠️ <b>Rate Limited (429):</b> 1" in msg_warn
    assert "🔒 <b>Expired (401/403):</b> 1" in msg_warn

    ref_clean = format_token_refresh_report(
        total=1000,
        active=1000,
        failed=0,
        duration=1.2,
        refreshed=14,
        skipped_fresh=986,
    )
    assert "⚡ <b>Token Refresh Complete</b>" in ref_clean
    assert "📊 <b>Total:</b> 1,000" in ref_clean
    assert "🔄 <b>Refreshed:</b> 14" in ref_clean
    assert "⏭ <b>Skipped Fresh:</b> 986" in ref_clean
    assert "Transient" not in ref_clean
    assert "Quarantined" not in ref_clean
    assert "|" not in ref_clean

    ref_err = format_token_refresh_report(
        total=1000,
        active=980,
        failed=20,
        duration=14.2,
        refreshed=100,
        skipped_fresh=880,
        transient_failed=15,
        quarantined=5,
        rate_limited=7,
        remaining_due=12,
    )
    assert "🟡 <b>Transient Failed:</b> 15" in ref_err
    assert "🚫 <b>Quarantined:</b> 5" in ref_err
    assert "⚠️ <b>Rate Limited (429):</b> 7" in ref_err
    assert "⏳ <b>Remaining Due:</b> 12" in ref_err
    assert "|" not in ref_err

    async def handle_tg_401(request: web.Request) -> web.Response:
        return web.json_response({"ok": False, "error_code": 401, "description": "Unauthorized"}, status=401)

    mock_app = web.Application()
    mock_app.router.add_post("/botBADTOK/sendMessage", handle_tg_401)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [
            {"uid": "9101", "password": "p1", "region": "BD", "level": 35},
            {"uid": "9102", "password": "p2", "region": "BD", "level": 28},
        ]
        tokens = [
            {"uid": "9101", "token": make_jwt(9101, "BD", 20000), "status": "ACTIVE"},
            {"uid": "9102", "token": "", "status": "QUARANTINED", "fail_count": 2, "last_error": "INVALID_CREDENTIALS: bad pw"},
        ]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            tokens=tokens,
            api_key="audit-key",
            telegram_base_url=base,
            telegram_token="BADTOK",
            telegram_chat_id="-1001234",
        )
        ok = await stack["notifier"].send_report("<b>Test</b>", retries=0)
        assert ok is False
        st = stack["notifier"].get_status()
        assert st["enabled"] is True
        assert st["last_delivery"]["http_status"] == 401
        assert st["last_delivery"]["error"] == "Unauthorized"

        app = stack["app"]
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.get("/api/v1/tokens/failures", headers={"X-API-Key": "audit-key"})
                assert r.status_code == 200
                body = r.json()
                assert body["total_failed"] == 1
                assert body["failures"][0]["uid"] == "9102"
                assert body["failures"][0]["status"] == "QUARANTINED"
                assert "password" not in body["failures"][0]
                assert "token" not in body["failures"][0]


@pytest.mark.asyncio
async def test_dispatcher_400_daily_limit_cooldown_persists_and_reports_to_telegram(tmp_path, monkeypatch):
    from core.notifier import format_like_delivery_report

    rep_with_400 = format_like_delivery_report(
        name="Hero",
        uid=12345,
        region="BD",
        level=50,
        before=100,
        added=1,
        after=101,
        duration=1.5,
        dispatched=2,
        http_200=1,
        http_400_daily_limit=1,
        http_other=1,
    )
    assert "⛔ <b>Sender Limit (400):</b> 1" in rep_with_400
    rep_clean = format_like_delivery_report(
        name="Hero", uid=12345, region="BD", level=50, before=100, added=1, after=101, duration=1.5
    )
    assert "Sender Limit" not in rep_clean

    tok_exhausted = make_jwt(9201, "BD", 20000)
    tok_clean = make_jwt(9202, "BD", 20000)
    likes_counter = {"target1": 500, "target2": 800}
    dispatched_auths = []
    telegram_payloads = []

    async def handle_profile(request: web.Request) -> web.Response:
        await request.read()
        body = make_profile_body(uid=777111, nickname="TestPlayer", region="BD", level=60, likes=likes_counter["target1"])
        return web.Response(status=200, body=body)

    async def handle_like(request: web.Request) -> web.Response:
        await request.read()
        auth = request.headers.get("Authorization", "")
        dispatched_auths.append(auth)
        if auth == f"Bearer {tok_exhausted}":
            return web.Response(status=400, text="BR_ACCOUNT_DAILY_LIKE_PROFILE_LIMIT\n")
        likes_counter["target1"] += 1
        return web.Response(status=200, body=b"")

    async def handle_tg(request: web.Request) -> web.Response:
        telegram_payloads.append(await request.json())
        return web.json_response({"ok": True, "result": {"message_id": 1}})

    mock_app = web.Application()
    mock_app.router.add_post("/GetPlayerPersonalShow", handle_profile)
    mock_app.router.add_post("/LikeProfile", handle_like)
    mock_app.router.add_post("/botTOK92/sendMessage", handle_tg)

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")
        accounts = [
            {"uid": "9201", "password": "p1", "region": "BD", "level": 35},
            {"uid": "9202", "password": "p2", "region": "BD", "level": 22},
        ]
        tokens = [
            {"uid": "9201", "token": tok_exhausted, "status": "ACTIVE"},
            {"uid": "9202", "token": tok_clean, "status": "ACTIVE"},
        ]
        stack = build_isolated_stack(
            tmp_path,
            monkeypatch,
            accounts=accounts,
            tokens=tokens,
            api_key="test-key",
            global_gateway_url=base,
            telegram_base_url=base,
            telegram_token="TOK92",
            telegram_chat_id="-100999",
        )
        app = stack["app"]
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/api/v1/like?uid=777111&region=BD&count=10", headers={"X-API-Key": "test-key"})
                assert r1.status_code == 200
                d1 = r1.json()
                assert d1["likes_added"] == 1
                assert d1["delivery_stats"]["http_400_daily_limit"] == 1
                assert d1["delivery_stats"]["http_other"] == 1
                assert d1["delivery_stats"]["other_reasons"] == {"400:BR_ACCOUNT_DAILY_LIKE_PROFILE_LIMIT": 1}

                # Second target must skip cooled-down 9201 completely
                dispatched_auths.clear()
                r2 = await client.get("/api/v1/like?uid=777222&region=BD&count=10", headers={"X-API-Key": "test-key"})
                assert r2.status_code == 200
                assert dispatched_auths == [f"Bearer {tok_clean}"]

                st = await client.get("/api/v1/tokens/status", headers={"X-API-Key": "test-key"})
                assert st.status_code == 200
                assert st.json()["metrics"]["daily_limited_tokens"] == 1

            await asyncio.sleep(0.1)

        assert any("Sender Limit (400)" in p["text"] for p in telegram_payloads)
        persisted = json.loads(stack["tokens_file"].read_text(encoding="utf-8"))
        by_uid = {t["uid"]: t for t in persisted["tokens"]}
        assert by_uid["9201"]["daily_limit_hits"] == 1
        assert by_uid["9201"]["daily_limited_until"] > int(time.time())

