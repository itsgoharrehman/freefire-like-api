# -*- coding: utf-8 -*-
"""Authentication and authorization tests across all v1 and legacy routes."""
from __future__ import annotations

from fastapi.testclient import TestClient
from tests.conftest import build_isolated_stack


PROTECTED_GET_ROUTES = [
    "/api/v1/like?uid=123456&region=BD",
    "/api/v1/profile?uid=123456&region=BD",
    "/api/v1/tokens/status",
    "/api/v1/tokens/failures",
    "/api/v1/cron/refresh",
    "/api/v1/cron/refresh/status",
    "/api/v1/cron/ping",
    "/like?uid=123456&region=BD",
    "/refresh",
]


def test_public_endpoints_accessible_without_api_key(tmp_path, monkeypatch):
    stack = build_isolated_stack(tmp_path, monkeypatch, api_key="super-secret")
    with TestClient(stack["app"]) as client:
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert r_root.json()["ob_version"] == "OB55"

        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "healthy"


def test_all_protected_and_legacy_routes_reject_missing_or_wrong_key(tmp_path, monkeypatch):
    stack = build_isolated_stack(tmp_path, monkeypatch, api_key="super-secret")
    with TestClient(stack["app"]) as client:
        for path in PROTECTED_GET_ROUTES:
            assert client.get(path).status_code == 401, f"Missing key should fail on {path}"
            sep = "&" if "?" in path else "?"
            assert client.get(f"{path}{sep}key=wrong-key").status_code == 401
            assert client.get(path, headers={"X-API-Key": "wrong-key"}).status_code == 401

        assert client.post("/api/v1/admin/reload").status_code == 401
        assert client.post("/api/v1/admin/reload", headers={"X-API-Key": "wrong"}).status_code == 401


def test_valid_auth_accepted_via_header_key_and_legacy_api_key(tmp_path, monkeypatch):
    stack = build_isolated_stack(tmp_path, monkeypatch, api_key="super-secret")
    with TestClient(stack["app"]) as client:
        assert client.get("/api/v1/cron/ping", headers={"X-API-Key": "super-secret"}).status_code == 200
        assert client.get("/api/v1/cron/ping?key=super-secret").status_code == 200
        assert client.get("/api/v1/cron/ping?api_key=super-secret").status_code == 200
        assert client.get("/refresh?api_key=super-secret").status_code == 202


def test_unconfigured_api_key_fails_loudly_with_503(tmp_path, monkeypatch):
    stack = build_isolated_stack(tmp_path, monkeypatch, api_key="")
    with TestClient(stack["app"]) as client:
        res = client.get("/api/v1/tokens/status", headers={"X-API-Key": "anything"})
        assert res.status_code == 503
