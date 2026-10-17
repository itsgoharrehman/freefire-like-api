# -*- coding: utf-8 -*-
"""Shared test helpers and isolated environment builders."""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import create_app
from config.settings import BASE_DIR, SettingsManager
from core.dispatcher import LikeDispatcher
from core.notifier import Notifier
from core.refresh_service import RefreshCoordinator
from core.token_store import TokenStore
from core.wire_proto import encode_message


def make_jwt(uid: int, region: str = "BD", exp_offset: int = 28800) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload_obj = {
        "account_id": uid,
        "lock_region": region,
        "noti_region": region,
        "release_version": "OB55",
        "exp": int(time.time()) + exp_offset,
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_obj).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(b"test-signature").decode().rstrip("=")
    return f"{header}.{payload}.{sig}"


def make_majorlogin_body(
    account_id: int,
    region: str,
    token: str,
    server_url: str,
    prefix: bytes = b"",
) -> bytes:
    body = encode_message(
        {
            1: int(account_id),
            2: region,
            8: token,
            10: server_url,
        }
    )
    return prefix + body


def make_profile_body(
    uid: int,
    nickname: str,
    region: str,
    level: int,
    likes: int,
    include_unknown_fields: bool = True,
) -> bytes:
    inner_fields: Dict[int, Any] = {
        1: int(uid),
        3: nickname,
        5: region,
        6: int(level),
        21: int(likes),
    }
    if include_unknown_fields:
        inner_fields[99] = "extra-ob-field"
        inner_fields[100] = 42
    inner = encode_message(inner_fields)
    outer = encode_message({1: inner})
    return outer


def write_test_ob_profile(
    dest: Path,
    gop_base_url: str = "http://127.0.0.1:9999",
    global_login_url: str = "http://127.0.0.1:9999",
    global_gateway_url: str = "http://127.0.0.1:9999",
    ind_gateway_url: str = "http://127.0.0.1:9998",
    ob_version: str = "OB55",
) -> Path:
    src = Path(BASE_DIR) / "config" / "ob_profile.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    data["ob_version"] = ob_version
    data["endpoints"]["gop_base_url"] = gop_base_url
    data["clusters"]["GLOBAL_BP"]["login_url"] = global_login_url
    data["clusters"]["GLOBAL_BP"]["gateway_url"] = global_gateway_url
    data["clusters"]["IND"]["login_url"] = global_login_url
    data["clusters"]["IND"]["gateway_url"] = ind_gateway_url
    data["clusters"]["AMERICAS"]["login_url"] = global_login_url
    data["clusters"]["AMERICAS"]["gateway_url"] = global_gateway_url
    dest.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return dest


def build_isolated_stack(
    tmp_path: Path,
    monkeypatch,
    accounts: Optional[List[Dict[str, Any]]] = None,
    tokens: Optional[List[Dict[str, Any]]] = None,
    api_key: str = "test-secret-key",
    gop_base_url: str = "http://127.0.0.1:9999",
    global_login_url: str = "http://127.0.0.1:9999",
    global_gateway_url: str = "http://127.0.0.1:9999",
    telegram_base_url: str = "http://127.0.0.1:9997",
    telegram_token: str = "",
    telegram_chat_id: str = "",
    extra_env: Optional[Dict[str, str]] = None,
):
    profile_path = write_test_ob_profile(
        tmp_path / "ob_profile.json",
        gop_base_url=gop_base_url,
        global_login_url=global_login_url,
        global_gateway_url=global_gateway_url,
    )
    acc_file = tmp_path / "accounts.json"
    tok_file = tmp_path / "tokens.json"

    acc_file.write_text(json.dumps(accounts or []), encoding="utf-8")
    if tokens is not None:
        tok_file.write_text(json.dumps({"updated_at": int(time.time()), "tokens": tokens}), encoding="utf-8")

    # Clear potentially inherited OB/runtime env overrides so each test is deterministic.
    for key in [
        "OB_RELEASE_VERSION",
        "OB_APP_VERSION",
        "ACTIVE_GATEWAY",
        "LOGIN_GATEWAY",
        "GOP_BASE_URL",
        "GATEWAY_GLOBAL_BP",
        "GATEWAY_IND",
        "GATEWAY_AMERICAS",
        "GAME_AES_KEY",
        "GAME_AES_IV",
        "GOP_CLIENT_SECRET",
        "AUTO_REFRESH_ENABLED",
    ]:
        monkeypatch.delenv(key, raising=False)

    env_map = {
        "API_KEY": api_key,
        "OB_PROFILE_PATH": str(profile_path),
        "DATA_DIR": str(tmp_path),
        "ACCOUNTS_FILES": str(acc_file),
        "TOKENS_FILE": str(tok_file),
        "TELEGRAM_BOT_TOKEN": telegram_token,
        "TELEGRAM_CHAT_ID": telegram_chat_id,
        "SETTLE_INITIAL_WAIT": "0.1",
        "SETTLE_POLL_INTERVAL": "0.1",
        "SETTLE_MAX_WAIT": "0.8",
    }
    if extra_env:
        env_map.update(extra_env)
    for k, v in env_map.items():
        monkeypatch.setenv(k, v)

    mgr = SettingsManager()
    store = TokenStore(settings_mgr=mgr)
    notif = Notifier(settings_mgr=mgr, api_base_url=telegram_base_url)
    coord = RefreshCoordinator(store=store, settings_mgr=mgr, notifier_inst=notif)
    disp = LikeDispatcher(store=store, settings_mgr=mgr, notifier_inst=notif)
    app = create_app(
        settings_mgr=mgr,
        store=store,
        coordinator=coord,
        dispatcher=disp,
        notifier_inst=notif,
    )
    return {
        "settings": mgr,
        "store": store,
        "notifier": notif,
        "coordinator": coord,
        "dispatcher": disp,
        "app": app,
        "profile_path": profile_path,
        "accounts_file": acc_file,
        "tokens_file": tok_file,
    }
