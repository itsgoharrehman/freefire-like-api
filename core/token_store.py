# -*- coding: utf-8 -*-
"""Cluster-aware account and token pool manager with LRU rotation, dedup, and atomic persistence."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config.settings import OBProfile, RuntimeConfig, SettingsManager, settings
from core.auth_client import AuthOutcome, AuthResult, PERMANENT_OUTCOMES
from core.wire_proto import extract_jwt_exp, extract_jwt_payload

logger = logging.getLogger("like_api.token_store")


def _reset_cycle_key(
    now: Optional[float] = None,
    utc_offset_hours: float = 0.0,
    reset_hour_local: int = 0,
) -> str:
    ts = (time.time() if now is None else now) + (utc_offset_hours * 3600.0) - (reset_hour_local * 3600.0)
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _next_reset_timestamp(
    now: Optional[float] = None,
    utc_offset_hours: float = 0.0,
    reset_hour_local: int = 0,
) -> int:
    curr = time.time() if now is None else now
    shift_sec = (utc_offset_hours - reset_hour_local) * 3600.0
    shifted = curr + shift_sec
    next_midnight_shifted = (int(shifted // 86400) + 1) * 86400
    return int(next_midnight_shifted - shift_sec)


class TokenStore:
    """Manages sender accounts, active token pool, health status, rotation, and daily dedup."""

    def __init__(self, settings_mgr: Optional[SettingsManager] = None) -> None:
        self._settings = settings_mgr or settings
        self._save_lock = asyncio.Lock()
        self._accounts: List[Dict[str, Any]] = []
        self._accounts_by_uid: Dict[str, Dict[str, Any]] = {}
        self._tokens_by_uid: Dict[str, Dict[str, Any]] = {}
        self._daily_day: str = ""
        self._daily_liked: Dict[str, Set[str]] = defaultdict(set)
        self._profile_cursor: int = 0
        self.load_sync()
        self._daily_day = self._current_reset_cycle()

    @property
    def runtime(self) -> RuntimeConfig:
        return self._settings.runtime

    @property
    def ob(self) -> OBProfile:
        return self._settings.ob

    @property
    def accounts(self) -> List[Dict[str, Any]]:
        return list(self._accounts)

    def _read_disk_snapshot(
        self,
        accounts_files: Tuple[str, ...],
        tokens_file: str,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        raw_accounts: List[Dict[str, Any]] = []
        for path in accounts_files:
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    raw_accounts.extend(x for x in loaded if isinstance(x, dict))
                elif isinstance(loaded, dict) and isinstance(loaded.get("accounts"), list):
                    raw_accounts.extend(x for x in loaded["accounts"] if isinstance(x, dict))
            except Exception as exc:
                logger.warning("Failed reading accounts file %s: %s", path, exc)

        raw_tokens: List[Dict[str, Any]] = []
        if os.path.exists(tokens_file):
            try:
                with open(tokens_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    if isinstance(data.get("tokens"), list):
                        raw_tokens = [x for x in data["tokens"] if isinstance(x, dict)]
                    elif isinstance(data.get("regions"), dict):
                        for r_list in data["regions"].values():
                            if isinstance(r_list, list):
                                raw_tokens.extend(x for x in r_list if isinstance(x, dict))
            except Exception as exc:
                logger.warning("Failed reading tokens file %s: %s", tokens_file, exc)

        return raw_accounts, raw_tokens

    def _hydrate(self, raw_accounts: List[Dict[str, Any]], raw_tokens: List[Dict[str, Any]]) -> None:
        profile = self.ob
        accounts_by_uid: Dict[str, Dict[str, Any]] = {}
        ordered_accounts: List[Dict[str, Any]] = []

        for acc in raw_accounts:
            uid = str(acc.get("uid", "")).strip()
            pwd = str(acc.get("password", "")).strip()
            if not uid or not pwd or uid in accounts_by_uid:
                continue
            region = str(acc.get("region") or profile.default_region).strip().upper()
            cluster_cfg = profile.resolve_cluster(region)
            try:
                level = int(acc.get("level", 0) or 0)
            except (TypeError, ValueError):
                level = 0
            normalized = {
                "uid": uid,
                "password": pwd,
                "region": region,
                "cluster": cluster_cfg.name,
                "level": level,
            }
            accounts_by_uid[uid] = normalized
            ordered_accounts.append(normalized)

        existing_meta = {
            uid: {
                "last_used_at": float(entry.get("last_used_at", 0.0)),
                "daily_limited_until": int(entry.get("daily_limited_until", 0) or 0),
                "daily_limit_hits": int(entry.get("daily_limit_hits", 0) or 0),
            }
            for uid, entry in self._tokens_by_uid.items()
        }

        tokens_by_uid: Dict[str, Dict[str, Any]] = {}
        for item in raw_tokens:
            uid = str(item.get("uid", "")).strip()
            if not uid:
                continue
            # Keep tokens strictly aligned with configured accounts when accounts exist.
            if accounts_by_uid and uid not in accounts_by_uid:
                continue
            token = str(item.get("token", "") or "")
            jwt_payload = extract_jwt_payload(token) if token else {}
            exp = int(item.get("exp") or 0)
            if exp <= 0 and jwt_payload:
                exp = extract_jwt_exp(token)

            acc_meta = accounts_by_uid.get(uid, {})
            region = (
                str(item.get("region") or "").strip().upper()
                or str(jwt_payload.get("lock_region") or "").strip().upper()
                or str(acc_meta.get("region") or profile.default_region).strip().upper()
            )
            cluster_cfg = profile.resolve_cluster(region)
            server_url = str(item.get("server_url") or "").strip().rstrip("/") or cluster_cfg.gateway_url

            raw_status = str(item.get("status", "ACTIVE")).strip().upper()
            if raw_status == "BANNED":
                status = "QUARANTINED"
            elif raw_status in ("ACTIVE", "EXPIRED", "TRANSIENT_FAIL", "QUARANTINED"):
                status = raw_status
            else:
                status = "ACTIVE" if token else "EXPIRED"

            prev = existing_meta.get(uid, {})
            tokens_by_uid[uid] = {
                "uid": uid,
                "token": token,
                "status": status,
                "exp": exp,
                "region": region,
                "cluster": cluster_cfg.name,
                "server_url": server_url,
                "level": int(item.get("level") or acc_meta.get("level") or 0),
                "refreshed_at": int(item.get("refreshed_at") or 0),
                "last_used_at": max(float(item.get("last_used_at") or 0.0), float(prev.get("last_used_at", 0.0))),
                "daily_limited_until": max(
                    int(item.get("daily_limited_until") or 0),
                    int(prev.get("daily_limited_until", 0)),
                ),
                "daily_limit_hits": max(
                    int(item.get("daily_limit_hits") or 0),
                    int(prev.get("daily_limit_hits", 0)),
                ),
                "fail_count": int(item.get("fail_count") or 0),
                "last_error": str(item.get("last_error") or ""),
            }

        self._accounts = ordered_accounts
        self._accounts_by_uid = accounts_by_uid
        self._tokens_by_uid = tokens_by_uid

    def load_sync(self) -> None:
        raw_acc, raw_tok = self._read_disk_snapshot(self.runtime.accounts_files, self.runtime.tokens_file)
        self._hydrate(raw_acc, raw_tok)

    async def load_async(self) -> None:
        raw_acc, raw_tok = await asyncio.to_thread(
            self._read_disk_snapshot,
            self.runtime.accounts_files,
            self.runtime.tokens_file,
        )
        self._hydrate(raw_acc, raw_tok)

    def _current_reset_cycle(self, now: Optional[float] = None) -> str:
        rt = self.runtime
        return _reset_cycle_key(
            now=now,
            utc_offset_hours=rt.daily_reset_utc_offset_hours,
            reset_hour_local=rt.daily_reset_hour_local,
        )

    def _roll_dedup_day(self) -> None:
        today = self._current_reset_cycle()
        if today != self._daily_day:
            self._daily_day = today
            self._daily_liked.clear()

    def _is_entry_active(self, entry: Dict[str, Any], now: float, margin: int = 60) -> bool:
        return (
            entry.get("status") == "ACTIVE"
            and bool(entry.get("token"))
            and int(entry.get("exp", 0)) > now + margin
        )

    def acquire_tokens(
        self,
        cluster: str,
        target_uid: int,
        count: int = 0,
    ) -> List[Dict[str, Any]]:
        """Acquires rotated, non-expired, non-limited, deduplicated active tokens for a cluster."""
        self._roll_dedup_day()
        now = time.time()
        cluster_key = cluster.strip().upper()
        target_key = str(target_uid)
        already_sent = self._daily_liked.get(target_key, set())

        eligible = [
            entry
            for entry in self._tokens_by_uid.values()
            if entry.get("cluster") == cluster_key
            and self._is_entry_active(entry, now)
            and int(entry.get("daily_limited_until", 0) or 0) <= now
            and entry["uid"] not in already_sent
        ]

        # Prioritize empirically clean (lowest external daily-limit hits) accounts first,
        # then rotate fairly via LRU, breaking fresh ties by higher level.
        eligible.sort(
            key=lambda e: (
                int(e.get("daily_limit_hits", 0) or 0),
                float(e.get("last_used_at", 0.0)),
                -int(e.get("level", 0)),
                e["uid"],
            )
        )

        selected = eligible[:count] if count > 0 else eligible
        for entry in selected:
            entry["last_used_at"] = now

        return [
            {
                "uid": e["uid"],
                "token": e["token"],
                "region": e["region"],
                "cluster": e["cluster"],
                "server_url": e["server_url"],
            }
            for e in selected
        ]

    def mark_sender_daily_limited(
        self,
        uid: str,
        reason: str = "BR_ACCOUNT_DAILY_LIKE_PROFILE_LIMIT",
        cooldown_seconds: Optional[int] = None,
    ) -> int:
        """Cools down a sender that hit Garena's daily send cap and increments its drain score."""
        entry = self._tokens_by_uid.get(str(uid).strip())
        if not entry:
            return 0
        now = time.time()
        rt = self.runtime
        cd = rt.sender_daily_limit_cooldown_seconds if cooldown_seconds is None else max(60, int(cooldown_seconds))
        next_reset = _next_reset_timestamp(
            now=now,
            utc_offset_hours=rt.daily_reset_utc_offset_hours,
            reset_hour_local=rt.daily_reset_hour_local,
        )
        until_ts = int(now) + cd
        if next_reset > int(now):
            until_ts = min(until_ts, next_reset)
        entry["daily_limited_until"] = until_ts
        entry["daily_limit_hits"] = int(entry.get("daily_limit_hits", 0) or 0) + 1
        entry["last_error"] = reason[:120]
        return until_ts

    def record_like_sent(self, sender_uid: str, target_uid: int) -> None:
        """Marks sender_uid as having liked target_uid today (UTC) to avoid duplicate waste."""
        self._roll_dedup_day()
        self._daily_liked[str(target_uid)].add(str(sender_uid))

    def get_profile_tokens(self, cluster: str, limit: int = 3) -> List[Dict[str, Any]]:
        """Returns up to `limit` distinct active tokens in `cluster` using round-robin rotation."""
        now = time.time()
        cluster_key = cluster.strip().upper()
        active = [
            entry
            for entry in self._tokens_by_uid.values()
            if entry.get("cluster") == cluster_key and self._is_entry_active(entry, now)
        ]
        if not active:
            return []

        active.sort(key=lambda e: e["uid"])
        n = len(active)
        take = min(max(1, limit), n)
        start = self._profile_cursor % n
        self._profile_cursor = (start + 1) % n

        picked = [active[(start + i) % n] for i in range(take)]
        return [
            {
                "uid": e["uid"],
                "token": e["token"],
                "region": e["region"],
                "server_url": e["server_url"],
            }
            for e in picked
        ]

    def mark_token_expired(self, uid: str, reason: str = "HTTP 401/403") -> None:
        entry = self._tokens_by_uid.get(str(uid).strip())
        if not entry:
            return
        entry["status"] = "EXPIRED"
        entry["fail_count"] = int(entry.get("fail_count", 0)) + 1
        entry["last_error"] = reason

    def apply_auth_result(self, account: Dict[str, Any], result: AuthResult) -> None:
        """Updates in-memory token state from a structured GarenaAuthClient result."""
        uid = str(account["uid"]).strip()
        acc_region = str(account.get("region") or self.ob.default_region).strip().upper()
        acc_cluster = str(account.get("cluster") or self.ob.resolve_cluster_name(acc_region)).strip().upper()
        now = time.time()
        existing = self._tokens_by_uid.get(uid)

        if result.outcome == AuthOutcome.SUCCESS:
            eff_region = result.region or acc_region
            eff_cluster = result.cluster or self.ob.resolve_cluster_name(eff_region)
            self._tokens_by_uid[uid] = {
                "uid": uid,
                "token": result.token,
                "status": "ACTIVE",
                "exp": result.exp,
                "region": eff_region,
                "cluster": eff_cluster,
                "server_url": result.server_url or self.ob.resolve_cluster(eff_region).gateway_url,
                "level": int(account.get("level", 0) or 0),
                "refreshed_at": int(now),
                "last_used_at": float(existing.get("last_used_at", 0.0)) if existing else 0.0,
                "daily_limited_until": int(existing.get("daily_limited_until", 0) or 0) if existing else 0,
                "daily_limit_hits": int(existing.get("daily_limit_hits", 0) or 0) if existing else 0,
                "fail_count": 0,
                "last_error": "",
            }
            return

        if result.outcome in PERMANENT_OUTCOMES:
            self._tokens_by_uid[uid] = {
                "uid": uid,
                "token": "",
                "status": "QUARANTINED",
                "exp": 0,
                "region": acc_region,
                "cluster": acc_cluster,
                "server_url": self.ob.resolve_cluster(acc_region).gateway_url,
                "level": int(account.get("level", 0) or 0),
                "refreshed_at": int(existing.get("refreshed_at", 0)) if existing else 0,
                "last_used_at": float(existing.get("last_used_at", 0.0)) if existing else 0.0,
                "daily_limited_until": int(existing.get("daily_limited_until", 0) or 0) if existing else 0,
                "daily_limit_hits": int(existing.get("daily_limit_hits", 0) or 0) if existing else 0,
                "fail_count": (int(existing.get("fail_count", 0)) if existing else 0) + 1,
                "last_error": f"{result.outcome.value}: {result.error_detail}",
            }
            return

        # Transient error: preserve an existing valid non-expired token if one is still live.
        if existing and self._is_entry_active(existing, now):
            existing["fail_count"] = int(existing.get("fail_count", 0)) + 1
            existing["last_error"] = f"{result.outcome.value}: {result.error_detail}"
            return

        self._tokens_by_uid[uid] = {
            "uid": uid,
            "token": "",
            "status": "TRANSIENT_FAIL",
            "exp": 0,
            "region": acc_region,
            "cluster": acc_cluster,
            "server_url": self.ob.resolve_cluster(acc_region).gateway_url,
            "level": int(account.get("level", 0) or 0),
            "refreshed_at": int(existing.get("refreshed_at", 0)) if existing else 0,
            "last_used_at": float(existing.get("last_used_at", 0.0)) if existing else 0.0,
            "daily_limited_until": int(existing.get("daily_limited_until", 0) or 0) if existing else 0,
            "daily_limit_hits": int(existing.get("daily_limit_hits", 0) or 0) if existing else 0,
            "fail_count": (int(existing.get("fail_count", 0)) if existing else 0) + 1,
            "last_error": f"{result.outcome.value}: {result.error_detail}",
        }

    def select_due_accounts(
        self,
        expiry_buffer_seconds: int,
        force: bool = False,
        include_quarantined: bool = False,
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """
        Orders accounts that need token refresh by urgency:
        0=missing, 1=expired/transient_fail, 2=expiring_soon, 3=fresh (when force=True).
        """
        now = time.time()
        prioritized: List[Tuple[int, int, Dict[str, Any]]] = []
        skipped_fresh = 0
        skipped_quarantined = 0

        for acc in self._accounts:
            entry = self._tokens_by_uid.get(acc["uid"])
            if entry is None:
                prioritized.append((0, 0, acc))
                continue

            status = entry.get("status", "EXPIRED")
            exp = int(entry.get("exp", 0))

            if status == "QUARANTINED":
                if include_quarantined:
                    prioritized.append((1, 0, acc))
                else:
                    skipped_quarantined += 1
                continue

            if status != "ACTIVE" or not entry.get("token") or exp <= now + 60:
                prioritized.append((1, exp, acc))
            elif exp <= now + expiry_buffer_seconds:
                prioritized.append((2, exp, acc))
            elif force:
                prioritized.append((3, exp, acc))
            else:
                skipped_fresh += 1

        prioritized.sort(key=lambda item: (item[0], item[1], item[2]["uid"]))
        return [item[2] for item in prioritized], skipped_fresh, skipped_quarantined

    def get_stats(self) -> Dict[str, Any]:
        now = time.time()
        expiry_buffer = self.runtime.refresh_expiry_buffer_seconds
        active_cnt = 0
        expiring_soon_cnt = 0
        expired_cnt = 0
        transient_fail_cnt = 0
        quarantined_cnt = 0
        daily_limited_cnt = 0
        by_cluster: Dict[str, Dict[str, int]] = {}

        for entry in self._tokens_by_uid.values():
            cname = entry.get("cluster", "UNKNOWN")
            bucket = by_cluster.setdefault(
                cname,
                {"active": 0, "expiring_soon": 0, "expired": 0, "transient_fail": 0, "quarantined": 0},
            )
            status = entry.get("status", "EXPIRED")
            exp = int(entry.get("exp", 0))

            if status == "QUARANTINED":
                quarantined_cnt += 1
                bucket["quarantined"] += 1
            elif status == "TRANSIENT_FAIL":
                transient_fail_cnt += 1
                bucket["transient_fail"] += 1
            elif self._is_entry_active(entry, now):
                active_cnt += 1
                bucket["active"] += 1
                if int(entry.get("daily_limited_until", 0) or 0) > now:
                    daily_limited_cnt += 1
                if exp <= now + expiry_buffer:
                    expiring_soon_cnt += 1
                    bucket["expiring_soon"] += 1
            else:
                expired_cnt += 1
                bucket["expired"] += 1

        missing_cnt = max(0, len(self._accounts) - len(self._tokens_by_uid))
        return {
            "total_accounts": len(self._accounts),
            "total_tokens": len(self._tokens_by_uid),
            "active_tokens": active_cnt,
            "expiring_soon_tokens": expiring_soon_cnt,
            "expired_tokens": expired_cnt,
            "transient_failed_tokens": transient_fail_cnt,
            "quarantined_tokens": quarantined_cnt,
            "daily_limited_tokens": daily_limited_cnt,
            "missing_tokens": missing_cnt,
            "banned_tokens": quarantined_cnt,
            "clusters": by_cluster,
            "ob_version": self.ob.ob_version,
        }

    def get_active_count_for_cluster(self, cluster: str) -> int:
        now = time.time()
        cluster_key = cluster.strip().upper()
        return sum(
            1
            for e in self._tokens_by_uid.values()
            if e.get("cluster") == cluster_key and self._is_entry_active(e, now)
        )

    def get_failed_accounts(self) -> Dict[str, Any]:
        """Returns non-active accounts with error diagnostics (no tokens or passwords)."""
        now = time.time()
        failures: List[Dict[str, Any]] = []
        by_status: Counter[str] = Counter()

        for acc in self._accounts:
            uid = acc["uid"]
            entry = self._tokens_by_uid.get(uid)
            if entry is None:
                by_status["MISSING"] += 1
                failures.append(
                    {
                        "uid": uid,
                        "status": "MISSING",
                        "region": acc["region"],
                        "level": int(acc.get("level", 0) or 0),
                        "fail_count": 0,
                        "last_error": "Token not yet generated",
                    }
                )
                continue

            if self._is_entry_active(entry, now):
                continue

            status = str(entry.get("status", "EXPIRED")).upper()
            if status == "ACTIVE":
                status = "EXPIRED"
            by_status[status] += 1
            failures.append(
                {
                    "uid": uid,
                    "status": status,
                    "region": entry.get("region", acc["region"]),
                    "level": int(entry.get("level") or acc.get("level") or 0),
                    "fail_count": int(entry.get("fail_count") or 0),
                    "last_error": str(entry.get("last_error") or ""),
                }
            )

        failures.sort(key=lambda item: (-item["fail_count"], item["status"], item["uid"]))
        return {
            "total_failed": len(failures),
            "counts_by_status": dict(by_status),
            "failures": failures,
        }

    def _write_disk(self, target_path: str, payload: Dict[str, Any]) -> None:
        parent = os.path.dirname(target_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{target_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, target_path)

    async def atomic_save(self) -> None:
        async with self._save_lock:
            snapshot = {
                "updated_at": int(time.time()),
                "ob_version": self.ob.ob_version,
                "tokens": list(self._tokens_by_uid.values()),
            }
            await asyncio.to_thread(self._write_disk, self.runtime.tokens_file, snapshot)


token_store = TokenStore()
