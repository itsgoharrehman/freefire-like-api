# -*- coding: utf-8 -*-
"""FastAPI application factory and process entrypoint."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI

from api.routes import API_VERSION, create_router
from config.settings import SettingsManager, settings
from core.dispatcher import LikeDispatcher, like_dispatcher
from core.notifier import Notifier, notifier
from core.refresh_service import RefreshCoordinator, refresh_coordinator
from core.token_store import TokenStore, token_store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


def create_app(
    settings_mgr: Optional[SettingsManager] = None,
    store: Optional[TokenStore] = None,
    coordinator: Optional[RefreshCoordinator] = None,
    dispatcher: Optional[LikeDispatcher] = None,
    notifier_inst: Optional[Notifier] = None,
) -> FastAPI:
    mgr = settings_mgr or settings
    tok_store = store or token_store
    notif = notifier_inst or notifier
    ref_coord = coordinator or refresh_coordinator
    disp = dispatcher or like_dispatcher

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await tok_store.load_async()
        await disp.init_session()
        await notif.init_session()
        ref_coord.start_auto_scheduler()
        yield
        await ref_coord.stop()
        await disp.close_session()
        await notif.close_session()

    application = FastAPI(
        title="Free Fire Like API",
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.include_router(
        create_router(
            settings_mgr=mgr,
            store=tok_store,
            coordinator=ref_coord,
            dispatcher=disp,
            notifier_inst=notif,
        )
    )
    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn

    rt = settings.runtime
    uvicorn.run("app:app", host=rt.host, port=rt.port, reload=False, workers=1)
