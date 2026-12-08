# -*- coding: utf-8 -*-
"""Garena GOP guest token grant and MajorLogin async HTTP client."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from enum import Enum
from typing import Optional
import aiohttp

from config.settings import OBProfile
from core.crypto import sign_gop_payload
from core.protocol import create_majorlogin_payload
from core.wire_proto import parse_majorlogin_response


class AuthOutcome(str, Enum):
    SUCCESS = "SUCCESS"
    RATE_LIMITED = "RATE_LIMITED"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    LOOPHOLE = "LOOPHOLE"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    BANNED = "BANNED"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"


PERMANENT_OUTCOMES = frozenset({AuthOutcome.INVALID_CREDENTIALS, AuthOutcome.BANNED})
RETRYABLE_OUTCOMES = frozenset(
    {AuthOutcome.RATE_LIMITED, AuthOutcome.TRANSIENT_ERROR, AuthOutcome.LOOPHOLE}
)


@dataclass
class AuthResult:
    uid: str
    outcome: AuthOutcome
    token: str = ""
    exp: int = 0
    region: str = ""
    cluster: str = ""
    server_url: str = ""
    http_status: int = 0
    gop_code: Optional[int] = None
    retry_after: Optional[float] = None
    error_detail: str = ""


def _parse_retry_after(headers: aiohttp.typedefs.LooseHeaders) -> Optional[float]:
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        return val if val > 0 else None
    except ValueError:
        return None


def _classify_gop_error(code: int, message: str) -> AuthOutcome:
    msg = (message or "").lower()
    if any(k in msg for k in ("rate", "limit", "too many", "busy", "freq", "throttle")):
        return AuthOutcome.RATE_LIMITED
    if any(k in msg for k in ("ban", "suspend", "freeze", "blocked", "forbid")):
        return AuthOutcome.BANNED
    if any(k in msg for k in ("password", "invalid", "not found", "auth", "uid", "guest", "credential")):
        return AuthOutcome.INVALID_CREDENTIALS
    return AuthOutcome.TRANSIENT_ERROR


class GarenaAuthClient:
    """Stateless protocol client performing GOP grant + MajorLogin exchange."""

    def __init__(self, profile: OBProfile) -> None:
        self.profile = profile

    async def authenticate(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        password: str,
        account_region: str = "",
    ) -> AuthResult:
        uid_clean = str(uid).strip()
        pwd_clean = str(password).strip()
        if not uid_clean or not pwd_clean:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.INVALID_CREDENTIALS,
                error_detail="Missing uid or password",
            )

        try:
            uid_int = int(uid_clean)
        except ValueError:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.INVALID_CREDENTIALS,
                error_detail=f"Non-numeric uid: {uid_clean!r}",
            )

        # Step 1: GOP Guest OAuth Token Grant
        grant_payload = json.dumps(
            {
                "client_id": self.profile.gop_client_id,
                "client_secret": self.profile.gop_client_secret_hex,
                "client_type": 2,
                "device_id": f"02-dev-{uid_clean[-6:]}",
                "password": pwd_clean,
                "response_type": "token",
                "uid": uid_int,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        grant_sig = sign_gop_payload(grant_payload, profile=self.profile)
        grant_headers = self.profile.gop_headers(grant_sig)

        try:
            async with session.post(
                self.profile.gop_grant_url,
                headers=grant_headers,
                data=grant_payload,
            ) as r1:
                body1 = await r1.read()
                status1 = r1.status
                retry_after1 = _parse_retry_after(r1.headers)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.TRANSIENT_ERROR,
                error_detail=f"GOP network error ({type(exc).__name__}: {exc})",
            )

        if status1 in (429, 503):
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.RATE_LIMITED,
                http_status=status1,
                retry_after=retry_after1,
                error_detail=f"GOP HTTP {status1}",
            )
        if status1 >= 500:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.TRANSIENT_ERROR,
                http_status=status1,
                error_detail=f"GOP HTTP {status1}",
            )

        try:
            d1 = json.loads(body1.decode("utf-8", errors="replace"))
        except Exception as exc:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.MALFORMED_RESPONSE if status1 == 200 else AuthOutcome.TRANSIENT_ERROR,
                http_status=status1,
                error_detail=f"GOP invalid JSON (HTTP {status1}): {exc}",
            )

        gop_code = d1.get("code")
        if status1 != 200 or gop_code != 0:
            err_msg = str(d1.get("msg") or d1.get("error") or d1.get("message") or "")
            outcome = (
                _classify_gop_error(int(gop_code) if isinstance(gop_code, int) else -1, err_msg)
                if status1 in (200, 400, 401, 403)
                else AuthOutcome.TRANSIENT_ERROR
            )
            return AuthResult(
                uid=uid_clean,
                outcome=outcome,
                http_status=status1,
                gop_code=gop_code if isinstance(gop_code, int) else None,
                error_detail=f"GOP rejected (HTTP {status1}, code={gop_code}, msg={err_msg})",
            )

        g_data = d1.get("data") or {}
        open_id = g_data.get("open_id")
        access_token = g_data.get("access_token")
        if not open_id or not access_token:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.MALFORMED_RESPONSE,
                http_status=status1,
                error_detail="GOP response missing open_id or access_token",
            )

        # Step 2: MajorLogin Exchange
        cluster_cfg = self.profile.resolve_cluster(account_region or self.profile.default_region)
        ml_url = f"{cluster_cfg.login_url}{self.profile.major_login_path}"
        ml_payload = create_majorlogin_payload(
            uid=uid_clean,
            open_id=str(open_id),
            access_token=str(access_token),
            region=account_region or self.profile.default_region,
            profile=self.profile,
        )
        ml_headers = self.profile.login_headers()

        try:
            async with session.post(ml_url, headers=ml_headers, data=ml_payload) as r2:
                body2 = await r2.read()
                status2 = r2.status
                retry_after2 = _parse_retry_after(r2.headers)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.TRANSIENT_ERROR,
                error_detail=f"MajorLogin network error ({type(exc).__name__}: {exc})",
            )

        if status2 in (429, 503):
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.RATE_LIMITED,
                http_status=status2,
                retry_after=retry_after2,
                error_detail=f"MajorLogin HTTP {status2}",
            )
        if status2 >= 500:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.TRANSIENT_ERROR,
                http_status=status2,
                error_detail=f"MajorLogin HTTP {status2}",
            )
        if b"loophole" in body2.lower():
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.LOOPHOLE,
                http_status=status2,
                error_detail="MajorLogin returned loophole anti-abuse rejection",
            )

        parsed = parse_majorlogin_response(body2)
        tok = parsed.get("token")
        exp = int(parsed.get("exp", 0))
        if not tok or exp <= 0:
            return AuthResult(
                uid=uid_clean,
                outcome=AuthOutcome.MALFORMED_RESPONSE,
                http_status=status2,
                error_detail=f"MajorLogin unparseable payload (HTTP {status2}, {len(body2)} bytes)",
            )

        resolved_region = (parsed.get("region") or account_region or self.profile.default_region).strip().upper()
        resolved_cluster = self.profile.resolve_cluster(resolved_region)
        server_url = parsed.get("server_url") or resolved_cluster.gateway_url

        return AuthResult(
            uid=uid_clean,
            outcome=AuthOutcome.SUCCESS,
            token=tok,
            exp=exp,
            region=resolved_region,
            cluster=resolved_cluster.name,
            server_url=server_url,
            http_status=status2,
            gop_code=0,
        )
