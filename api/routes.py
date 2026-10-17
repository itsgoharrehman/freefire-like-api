# -*- coding: utf-8 -*-
"""FastAPI route definitions for like dispatch, profiles, token refresh, and admin reload."""
from __future__ import annotations

import time
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from api.security import build_api_key_verifier
from config.settings import SettingsManager
from core.dispatcher import LikeDispatcher
from core.notifier import Notifier, notifier
from core.refresh_service import RefreshCoordinator
from core.token_store import TokenStore

API_VERSION = "3.0.0"


def create_router(
    settings_mgr: SettingsManager,
    store: TokenStore,
    coordinator: RefreshCoordinator,
    dispatcher: LikeDispatcher,
    notifier_inst: Optional[Notifier] = None,
) -> APIRouter:
    router = APIRouter()
    verify_api_key = build_api_key_verifier(settings_mgr)
    notif = notifier_inst or notifier

    @router.get("/")
    async def root():
        return {
            "service": "Free Fire Like API",
            "version": API_VERSION,
            "ob_version": settings_mgr.ob.ob_version,
            "status": "online",
        }

    @router.get("/health")
    async def health():
        return {
            "status": "healthy",
            "timestamp": int(time.time()),
            "active_tokens": store.get_stats()["active_tokens"],
        }

    async def _handle_like(uid: int, region: str, count: Optional[int]):
        rt = settings_mgr.runtime
        effective_count = rt.default_like_count if count is None else count
        if effective_count < 1 or effective_count > rt.max_like_count:
            raise HTTPException(
                status_code=422,
                detail=f"count must be between 1 and {rt.max_like_count}",
            )
        res = await dispatcher.dispatch_likes(
            target_uid=uid,
            region=region.upper(),
            requested_count=effective_count,
        )
        if res.get("status") == "error":
            http_status = int(res.pop("http_status", 400))
            return JSONResponse(status_code=http_status, content=res)
        return res

    async def _handle_refresh(
        mode: Optional[str],
        budget: Optional[float],
        force: bool,
        include_quarantined: bool,
    ):
        rt = settings_mgr.runtime
        effective_mode = (mode or rt.refresh_default_mode).lower()
        if effective_mode == "background":
            trigger = await coordinator.trigger_background(
                force=force,
                include_quarantined=include_quarantined,
            )
            return JSONResponse(
                status_code=202,
                content={
                    "status": "accepted",
                    "action": (
                        "token_refresh_already_running"
                        if trigger["already_running"]
                        else "token_refresh_started"
                    ),
                    "already_running": trigger["already_running"],
                    "job": trigger["job"],
                },
            )

        effective_budget = rt.refresh_sync_budget_seconds if budget is None else budget
        res = await coordinator.run_sync(
            budget_seconds=effective_budget,
            force=force,
            include_quarantined=include_quarantined,
        )
        if res.get("already_running"):
            return JSONResponse(
                status_code=202,
                content={
                    "status": "accepted",
                    "action": "token_refresh_already_running",
                    **res,
                },
            )
        return {
            "status": "success",
            "action": "token_refresh_completed",
            **res,
        }

    @router.get("/api/v1/like")
    async def give_likes(
        uid: int = Query(..., description="Target player UID", ge=1),
        region: str = Query("GLOBAL", description="Target region"),
        count: Optional[int] = Query(None, description="Sender token count", ge=1),
        _auth: str = Depends(verify_api_key),
    ):
        return await _handle_like(uid=uid, region=region, count=count)

    @router.get("/api/v1/profile")
    async def get_player_profile(
        uid: int = Query(..., description="Target player UID", ge=1),
        region: str = Query("GLOBAL", description="Target region"),
        _auth: str = Depends(verify_api_key),
    ):
        profile, err = await dispatcher.query_player_profile(target_uid=uid, region=region.upper())
        if profile:
            return {"status": "success", "profile": profile}
        if err == "PLAYER_NOT_FOUND":
            raise HTTPException(status_code=404, detail="Player profile not found")
        raise HTTPException(status_code=503, detail=err or "Upstream profile query failed")

    @router.get("/api/v1/tokens/status")
    async def get_tokens_status(_auth: str = Depends(verify_api_key)):
        return {
            "status": "success",
            "metrics": store.get_stats(),
            "refresh": coordinator.get_status(),
            "last_dispatch": dispatcher.last_dispatch_stats,
            "notifier": notif.get_status(),
        }

    @router.get("/api/v1/tokens/failures")
    async def get_tokens_failures(_auth: str = Depends(verify_api_key)):
        return {
            "status": "success",
            **store.get_failed_accounts(),
        }

    @router.get("/api/v1/cron/refresh")
    async def cron_refresh_tokens(
        mode: Optional[str] = Query(None, pattern="^(background|sync)$"),
        budget: Optional[float] = Query(None, ge=2.0, le=120.0),
        force: bool = Query(False),
        include_quarantined: bool = Query(False),
        _auth: str = Depends(verify_api_key),
    ):
        return await _handle_refresh(
            mode=mode,
            budget=budget,
            force=force,
            include_quarantined=include_quarantined,
        )

    @router.get("/api/v1/cron/refresh/status")
    async def cron_refresh_status(_auth: str = Depends(verify_api_key)):
        return {
            "status": "success",
            **coordinator.get_status(),
        }

    @router.get("/api/v1/cron/ping")
    async def cron_health_ping(_auth: str = Depends(verify_api_key)):
        stats = store.get_stats()
        return {
            "status": "healthy",
            "timestamp": int(time.time()),
            "ob_version": stats["ob_version"],
            "active_tokens": stats["active_tokens"],
            "expiring_soon_tokens": stats["expiring_soon_tokens"],
        }

    @router.post("/api/v1/admin/reload")
    async def admin_reload(_auth: str = Depends(verify_api_key)):
        try:
            _rt, ob = settings_mgr.reload()
            await store.load_async()
            await dispatcher.reload_session()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Reload failed: {exc}") from exc
        return {
            "status": "success",
            "action": "reloaded",
            "ob_version": ob.ob_version,
            "clusters": list(ob.clusters.keys()),
            "total_accounts": len(store.accounts),
        }

    # Authenticated Legacy Route Aliases
    @router.get("/refresh")
    async def legacy_refresh(
        mode: Optional[str] = Query(None, pattern="^(background|sync)$"),
        budget: Optional[float] = Query(None, ge=2.0, le=120.0),
        force: bool = Query(False),
        include_quarantined: bool = Query(False),
        _auth: str = Depends(verify_api_key),
    ):
        return await _handle_refresh(
            mode=mode,
            budget=budget,
            force=force,
            include_quarantined=include_quarantined,
        )

    @router.get("/like")
    async def legacy_like(
        uid: int = Query(..., ge=1),
        region: str = Query("GLOBAL"),
        count: Optional[int] = Query(None, ge=1),
        _auth: str = Depends(verify_api_key),
    ):
        return await _handle_like(uid=uid, region=region, count=count)

    return router
