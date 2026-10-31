# -*- coding: utf-8 -*-
"""Runtime settings and single-file OB profile loader with environment overrides."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENV_PATH = os.path.join(BASE_DIR, ".env")
if os.path.exists(_ENV_PATH):
    load_dotenv(dotenv_path=_ENV_PATH, override=False)


def _env_str(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    return default if val is None else val.strip()


def _env_int(key: str, default: int, fallback_key: Optional[str] = None) -> int:
    raw = os.environ.get(key)
    if raw is None and fallback_key:
        raw = os.environ.get(fallback_key)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(key: str, default: float, fallback_key: Optional[str] = None) -> float:
    raw = os.environ.get(key)
    if raw is None and fallback_key:
        raw = os.environ.get(fallback_key)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _validate_url(name: str, url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        raise ValueError(f"Invalid URL for {name}: {url!r}")
    return cleaned


@dataclass(frozen=True)
class ClusterConfig:
    name: str
    login_url: str
    gateway_url: str
    regions: Tuple[str, ...]


@dataclass(frozen=True)
class OBProfile:
    ob_version: str
    app_version: str
    client_version_code: str
    unity_version: str
    like_unity_version: str
    msdk_version: str
    msdk_build: str
    ga_version: str
    ga_sv: str
    aes_key: bytes
    aes_iv: bytes
    gop_client_id: int
    gop_client_secret_hex: str
    gop_base_url: str
    gop_grant_path: str
    major_login_path: str
    like_profile_path: str
    player_profile_path: str
    like_user_agent: str
    login_user_agent: str
    signature_md5: str
    hot_update_urls: str
    client_hash: str
    login_token_blob: str
    field_102_bytes: bytes
    default_region: str
    default_city: str
    default_asn: str
    clusters: Dict[str, ClusterConfig]
    region_to_cluster: Dict[str, str] = field(default_factory=dict)
    release_channel: str = "android"
    engine_init_flag: str = "111207"
    field_108_bytes: bytes = b""
    extra_login_headers: Dict[str, str] = field(default_factory=dict)
    extra_like_headers: Dict[str, str] = field(default_factory=dict)

    @property
    def gop_client_secret_bytes(self) -> bytes:
        return self.gop_client_secret_hex.encode("utf-8")

    @property
    def gop_grant_url(self) -> str:
        return f"{self.gop_base_url}{self.gop_grant_path}"

    def resolve_cluster(self, region: str) -> ClusterConfig:
        reg = (region or "GLOBAL").strip().upper()
        cluster_name = self.region_to_cluster.get(reg)
        if not cluster_name:
            cluster_name = self.region_to_cluster.get("GLOBAL") or next(iter(self.clusters))
        return self.clusters[cluster_name]

    def resolve_cluster_name(self, region: str) -> str:
        return self.resolve_cluster(region).name

    def like_headers(self) -> Dict[str, str]:
        hdrs = {
            "User-Agent": self.like_user_agent,
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Unity-Version": self.like_unity_version,
            "X-GA": self.ga_version,
            "ReleaseVersion": self.ob_version,
        }
        if self.extra_like_headers:
            hdrs.update(self.extra_like_headers)
        return hdrs

    def login_headers(self) -> Dict[str, str]:
        ga_sv_val = (
            str(int(time.time()))
            if self.ga_sv.strip().lower() in ("", "auto", "now")
            else self.ga_sv
        )
        hdrs = {
            "User-Agent": self.login_user_agent,
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Unity-Version": self.unity_version,
            "X-GA-SV": ga_sv_val,
            "X-GA": self.ga_version,
            "ReleaseVersion": self.ob_version,
        }
        if self.extra_login_headers:
            hdrs.update(self.extra_login_headers)
        return hdrs

    def gop_headers(self, signature: str) -> Dict[str, str]:
        return {
            "User-Agent": (
                f"GarenaMSDK/{self.msdk_version}"
                f"(SM-E135F ;Android 14;en;GB;app {self.app_version} {self.msdk_build};)"
            ),
            "Authorization": f"Signature {signature}",
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        }


@dataclass(frozen=True)
class RuntimeConfig:
    api_key: str
    host: str
    port: int
    ob_profile_path: str
    data_dir: str
    accounts_files: Tuple[str, ...]
    tokens_file: str
    telegram_bot_token: str
    telegram_chat_id: str

    # Like dispatcher tuning
    like_max_concurrency: int
    like_min_concurrency: int
    like_max_connections: int
    like_request_timeout: float
    like_retry_max: int
    default_like_count: int
    max_like_count: int
    settle_initial_wait: float
    settle_poll_interval: float
    settle_max_wait: float
    daily_reset_utc_offset_hours: float
    daily_reset_hour_local: int
    sender_daily_limit_cooldown_seconds: int

    # Token refresh tuning
    refresh_initial_concurrency: int
    refresh_min_concurrency: int
    refresh_max_concurrency: int
    refresh_rate_per_sec: float
    refresh_max_retries: int
    refresh_recovery_pass: bool
    refresh_expiry_buffer_seconds: int
    refresh_sync_budget_seconds: float
    refresh_request_timeout: float
    refresh_default_mode: str

    # Optional internal auto-refresh scheduler
    auto_refresh_enabled: bool
    auto_refresh_interval_seconds: int


def load_ob_profile(profile_path: str) -> OBProfile:
    if not os.path.exists(profile_path):
        raise FileNotFoundError(f"OB profile file not found: {profile_path}")

    with open(profile_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    crypto = raw["crypto"]
    endpoints = raw["endpoints"]
    headers = raw["headers"]
    fp = raw["fingerprint"]

    aes_key_str = _env_str("GAME_AES_KEY", crypto["aes_key_utf8"])
    aes_iv_str = _env_str("GAME_AES_IV", crypto["aes_iv_utf8"])
    aes_key = aes_key_str.encode("utf-8")
    aes_iv = aes_iv_str.encode("utf-8")
    if len(aes_key) != 16:
        raise ValueError(f"AES key must be exactly 16 bytes, got {len(aes_key)}")
    if len(aes_iv) != 16:
        raise ValueError(f"AES IV must be exactly 16 bytes, got {len(aes_iv)}")

    gop_secret_hex = _env_str("GOP_CLIENT_SECRET", crypto["gop_client_secret_hex"])
    if not gop_secret_hex:
        raise ValueError("GOP client secret must not be empty")

    gop_base_url = _validate_url("gop_base_url", _env_str("GOP_BASE_URL", endpoints["gop_base_url"]))

    clusters: Dict[str, ClusterConfig] = {}
    region_to_cluster: Dict[str, str] = {}
    active_gateway_override = _env_str("ACTIVE_GATEWAY", "")
    login_gateway_override = _env_str("LOGIN_GATEWAY", "")

    for name, cdata in raw["clusters"].items():
        cname = name.strip().upper()
        env_gw = _env_str(f"GATEWAY_{cname}", "")
        env_login = _env_str(f"LOGIN_{cname}", "")
        gw = env_gw or (active_gateway_override if cname == "GLOBAL_BP" else "") or cdata["gateway_url"]
        lg = env_login or (login_gateway_override if cname == "GLOBAL_BP" else "") or cdata["login_url"]
        regs = tuple(r.strip().upper() for r in cdata["regions"])
        clusters[cname] = ClusterConfig(
            name=cname,
            login_url=_validate_url(f"clusters.{cname}.login_url", lg),
            gateway_url=_validate_url(f"clusters.{cname}.gateway_url", gw),
            regions=regs,
        )
        for r in regs:
            region_to_cluster[r] = cname

    if not clusters:
        raise ValueError("OB profile must define at least one server cluster")

    return OBProfile(
        ob_version=_env_str("OB_RELEASE_VERSION", raw["ob_version"]),
        app_version=_env_str("OB_APP_VERSION", raw["app_version"]),
        client_version_code=_env_str("OB_CLIENT_VERSION_CODE", str(raw["client_version_code"])),
        unity_version=_env_str("OB_UNITY_VERSION", raw["unity_version"]),
        like_unity_version=_env_str("OB_LIKE_UNITY_VERSION", raw["like_unity_version"]),
        msdk_version=_env_str("OB_MSDK_VERSION", raw["msdk_version"]),
        msdk_build=_env_str("OB_MSDK_BUILD", str(raw["msdk_build"])),
        ga_version=_env_str("OB_GA_VERSION", raw["ga_version"]),
        ga_sv=_env_str("OB_GA_SV", str(raw["ga_sv"])),
        aes_key=aes_key,
        aes_iv=aes_iv,
        gop_client_id=_env_int("GOP_CLIENT_ID", int(crypto["gop_client_id"])),
        gop_client_secret_hex=gop_secret_hex,
        gop_base_url=gop_base_url,
        gop_grant_path=endpoints["gop_grant_path"],
        major_login_path=endpoints["major_login_path"],
        like_profile_path=endpoints["like_profile_path"],
        player_profile_path=endpoints["player_profile_path"],
        like_user_agent=_env_str("OB_LIKE_USER_AGENT", headers["like_user_agent"]),
        login_user_agent=_env_str("OB_LOGIN_USER_AGENT", headers["login_user_agent"]),
        signature_md5=_env_str("OB_SIGNATURE_MD5", fp["signature_md5"]),
        hot_update_urls=_env_str("OB_HOT_UPDATE_URLS", fp["hot_update_urls"]),
        client_hash=_env_str("OB_CLIENT_HASH", fp["client_hash"]),
        login_token_blob=_env_str("OB_LOGIN_TOKEN_BLOB", fp["login_token_blob"]),
        field_102_bytes=bytes.fromhex(fp["field_102_hex"]),
        default_region=fp.get("default_region", "BD"),
        default_city=fp.get("default_city", "Dhaka"),
        default_asn=str(fp.get("default_asn", "14466")),
        clusters=clusters,
        region_to_cluster=region_to_cluster,
        release_channel=_env_str("OB_RELEASE_CHANNEL", str(fp.get("release_channel", "android"))),
        engine_init_flag=_env_str("OB_ENGINE_INIT_FLAG", str(fp.get("engine_init_flag", "111207"))),
        field_108_bytes=bytes.fromhex(str(fp.get("field_108_hex", "")).strip())
        if str(fp.get("field_108_hex", "")).strip()
        else b"",
        extra_login_headers={str(k): str(v) for k, v in (raw.get("extra_login_headers") or {}).items()},
        extra_like_headers={str(k): str(v) for k, v in (raw.get("extra_like_headers") or {}).items()},
    )


def load_runtime_config() -> RuntimeConfig:
    data_dir = _env_str("DATA_DIR", os.path.join(BASE_DIR, "data"))
    default_profile_path = os.path.join(BASE_DIR, "config", "ob_profile.json")
    ob_profile_path = _env_str("OB_PROFILE_PATH", default_profile_path)

    raw_acc_files = _env_str("ACCOUNTS_FILES", "")
    if raw_acc_files:
        acc_list: List[str] = []
        for entry in raw_acc_files.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if not os.path.isabs(entry):
                entry = os.path.join(BASE_DIR, entry)
            acc_list.append(entry)
        accounts_files = tuple(acc_list)
    else:
        accounts_files = (os.path.join(data_dir, "accounts.json"),)

    tokens_file = _env_str("TOKENS_FILE", os.path.join(data_dir, "tokens.json"))
    default_mode = _env_str("REFRESH_DEFAULT_MODE", "background").lower()
    if default_mode not in ("background", "sync"):
        raise ValueError(f"REFRESH_DEFAULT_MODE must be 'background' or 'sync', got {default_mode!r}")

    like_min_c = max(1, _env_int("LIKE_MIN_CONCURRENCY", 20))
    like_max_c = max(like_min_c, _env_int("LIKE_MAX_CONCURRENCY", 120))

    ref_min_c = max(1, _env_int("REFRESH_MIN_CONCURRENCY", 5))
    ref_max_c = max(ref_min_c, _env_int("REFRESH_MAX_CONCURRENCY", 45))
    ref_init_c = min(ref_max_c, max(ref_min_c, _env_int("REFRESH_INITIAL_CONCURRENCY", 25)))

    return RuntimeConfig(
        api_key=_env_str("API_KEY", ""),
        host=_env_str("HOST", "0.0.0.0"),
        port=_env_int("PORT", 8000),
        ob_profile_path=ob_profile_path,
        data_dir=data_dir,
        accounts_files=accounts_files,
        tokens_file=tokens_file,
        telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=_env_str("TELEGRAM_CHAT_ID", ""),
        like_max_concurrency=like_max_c,
        like_min_concurrency=like_min_c,
        like_max_connections=max(
            like_max_c,
            _env_int("LIKE_MAX_CONNECTIONS", 200, fallback_key="MAX_KEEPALIVE_CONNECTIONS"),
        ),
        like_request_timeout=_env_float("LIKE_REQUEST_TIMEOUT", 6.0, fallback_key="REQUEST_TIMEOUT"),
        like_retry_max=max(0, _env_int("LIKE_RETRY_MAX", 1)),
        default_like_count=max(1, _env_int("DEFAULT_LIKE_COUNT", 250)),
        max_like_count=max(1, _env_int("MAX_LIKE_COUNT", 5000)),
        settle_initial_wait=max(0.1, _env_float("SETTLE_INITIAL_WAIT", 1.2)),
        settle_poll_interval=max(0.2, _env_float("SETTLE_POLL_INTERVAL", 1.0)),
        settle_max_wait=max(0.5, _env_float("SETTLE_MAX_WAIT", 4.5)),
        daily_reset_utc_offset_hours=_env_float("DAILY_RESET_UTC_OFFSET_HOURS", 6.0),
        daily_reset_hour_local=_env_int("DAILY_RESET_HOUR_LOCAL", 0) % 24,
        sender_daily_limit_cooldown_seconds=max(
            60, _env_int("SENDER_DAILY_LIMIT_COOLDOWN_SECONDS", 21600)
        ),
        refresh_initial_concurrency=ref_init_c,
        refresh_min_concurrency=ref_min_c,
        refresh_max_concurrency=ref_max_c,
        refresh_rate_per_sec=max(1.0, _env_float("REFRESH_RATE_PER_SEC", 35.0)),
        refresh_max_retries=max(0, _env_int("REFRESH_MAX_RETRIES", 2)),
        refresh_recovery_pass=_env_bool("REFRESH_RECOVERY_PASS", True),
        refresh_expiry_buffer_seconds=max(60, _env_int("REFRESH_EXPIRY_BUFFER_SECONDS", 7200)),
        refresh_sync_budget_seconds=max(2.0, _env_float("REFRESH_SYNC_BUDGET_SECONDS", 24.0)),
        refresh_request_timeout=max(2.0, _env_float("REFRESH_REQUEST_TIMEOUT", 12.0)),
        refresh_default_mode=default_mode,
        auto_refresh_enabled=_env_bool("AUTO_REFRESH_ENABLED", False),
        auto_refresh_interval_seconds=max(300, _env_int("AUTO_REFRESH_INTERVAL_SECONDS", 3600)),
    )


class SettingsManager:
    """Holds live RuntimeConfig and OBProfile with atomic hot-reload support."""

    def __init__(self) -> None:
        self._runtime: RuntimeConfig = load_runtime_config()
        self._ob: OBProfile = load_ob_profile(self._runtime.ob_profile_path)

    @property
    def runtime(self) -> RuntimeConfig:
        return self._runtime

    @property
    def ob(self) -> OBProfile:
        return self._ob

    def reload(self) -> Tuple[RuntimeConfig, OBProfile]:
        """Reloads .env, runtime config, and OB profile cleanly."""
        if os.path.exists(_ENV_PATH):
            load_dotenv(dotenv_path=_ENV_PATH, override=False)
        new_runtime = load_runtime_config()
        new_ob = load_ob_profile(new_runtime.ob_profile_path)
        self._runtime = new_runtime
        self._ob = new_ob
        return new_runtime, new_ob


settings = SettingsManager()
