# -*- coding: utf-8 -*-
"""Constant-time API key authentication dependency."""
from __future__ import annotations

import hmac
from typing import Callable, Optional
from fastapi import HTTPException, Security
from fastapi.security.api_key import APIKeyHeader, APIKeyQuery

from config.settings import SettingsManager, settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
api_key_query = APIKeyQuery(name="key", auto_error=False)
api_key_legacy_query = APIKeyQuery(name="api_key", auto_error=False)


def build_api_key_verifier(settings_mgr: Optional[SettingsManager] = None) -> Callable:
    mgr = settings_mgr or settings

    def verify_api_key(
        key_hdr: Optional[str] = Security(api_key_header),
        key_qry: Optional[str] = Security(api_key_query),
        key_legacy: Optional[str] = Security(api_key_legacy_query),
    ) -> str:
        active_key = mgr.runtime.api_key.strip()
        if not active_key:
            raise HTTPException(status_code=503, detail="API_KEY is not configured on server")
        provided = (key_hdr or key_qry or key_legacy or "").strip()
        if not provided or not hmac.compare_digest(provided, active_key):
            raise HTTPException(status_code=401, detail="Invalid API key")
        return provided

    return verify_api_key
