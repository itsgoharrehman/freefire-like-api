# -*- coding: utf-8 -*-
"""Garena protocol payload builders and response parsers."""
from __future__ import annotations

import hashlib
import random
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from config.settings import OBProfile, settings
from core.crypto import encrypt_message
from core.wire_proto import decode_message, encode_message

_DEVICE_MODELS = (
    "Samsung SM-S928B",
    "Xiaomi 2409BRN2CY",
    "OnePlus CPH2581",
    "Google Pixel 8 Pro",
    "Samsung SM-A546B",
)
_DEVICE_GPUS = (
    ("Mali-G715 MC11", "OpenGL ES 3.2 v1.r38p1"),
    ("Adreno (TM) 750", "OpenGL ES 3.2 V@0615.0"),
)
_CARRIERS = ("Grameenphone", "Robi", "Jio", "Airtel", "Vodafone")


def create_like_payload(
    target_uid: int,
    region: str,
    profile: Optional[OBProfile] = None,
) -> bytes:
    """Serializes and AES-CBC encrypts the LikeProfile protobuf frame."""
    serialized = encode_message(
        {
            1: int(target_uid),
            2: str(region).strip().upper(),
        },
        omit_defaults=True,
    )
    return encrypt_message(serialized, profile=profile)


def create_profile_payload(
    target_uid: int,
    profile: Optional[OBProfile] = None,
) -> bytes:
    """Serializes and AES-CBC encrypts the GetPlayerPersonalShow protobuf frame."""
    serialized = encode_message(
        {
            1: int(target_uid),
            2: 1,
        },
        omit_defaults=True,
    )
    return encrypt_message(serialized, profile=profile)


def parse_profile_response(binary_data: bytes) -> Optional[Dict[str, Any]]:
    """Decodes Garena GetPlayerPersonalShow binary response (Info.AccountInfo)."""
    if not binary_data:
        return None
    try:
        outer = decode_message(binary_data)
        acc_entry = outer.get(1)
        if not acc_entry or acc_entry[0] != 2 or not acc_entry[1]:
            return None

        info = decode_message(acc_entry[1])
        uid_entry = info.get(1)
        uid = int(uid_entry[1]) if uid_entry and uid_entry[0] == 0 else 0
        if uid <= 0:
            return None

        nick_entry = info.get(3)
        nickname = nick_entry[1].decode("utf-8", errors="replace") if nick_entry and nick_entry[0] == 2 else ""

        reg_entry = info.get(5)
        region = reg_entry[1].decode("utf-8", errors="replace") if reg_entry and reg_entry[0] == 2 else ""

        lvl_entry = info.get(6)
        level = int(lvl_entry[1]) if lvl_entry and lvl_entry[0] == 0 else 0

        likes_entry = info.get(21)
        likes = int(likes_entry[1]) if likes_entry and likes_entry[0] == 0 else 0

        return {
            "uid": uid,
            "nickname": nickname,
            "region": region,
            "level": level,
            "likes": likes,
        }
    except Exception:
        return None


def _deterministic_uuid(rng: random.Random) -> uuid.UUID:
    return uuid.UUID(int=rng.getrandbits(128), version=4)


def _deterministic_hex(rng: random.Random, length: int) -> str:
    chars = "0123456789abcdef"
    return "".join(rng.choice(chars) for _ in range(length))


def build_majorlogin_fields(
    uid: str,
    open_id: str,
    access_token: str,
    region: Optional[str] = None,
    profile: Optional[OBProfile] = None,
    platform: int = 4,
) -> Dict[int, Any]:
    """Builds a deterministic per-account Android hardware fingerprint for MajorLogin."""
    prof = profile or settings.ob
    seed = hashlib.sha256(f"ff-device-fp:{uid}".encode("utf-8")).digest()
    rng = random.Random(seed)

    model = rng.choice(_DEVICE_MODELS)
    gpu, gl_ver = rng.choice(_DEVICE_GPUS)
    carrier = rng.choice(_CARRIERS)
    local_ip = f"103.108.140.{rng.randint(10, 250)}"
    build_tag = _deterministic_hex(rng, 12).upper()
    gaid = str(_deterministic_uuid(rng))
    apk_dir_hash = _deterministic_hex(rng, 10)
    apk_sig_hash = _deterministic_hex(rng, 32)
    effective_region = (region or prof.default_region).strip().upper()
    timestamp_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    fields: Dict[int, Any] = {
        3: timestamp_str,
        4: "free fire",
        5: "1",
        7: prof.app_version,
        8: f"Android OS 14 / API-34 ({build_tag})",
        9: "Handheld",
        10: carrier,
        11: "CarrierDataNetwork",
        12: "2400",
        13: "1080",
        14: "440",
        15: "ARM64 FP ASIMD AES | 2000 | 8",
        16: "8000",
        17: gpu,
        18: gl_ver,
        19: f"Google|{gaid}",
        20: local_ip,
        21: "en",
        22: str(open_id),
        23: "4",
        24: "Handheld",
        25: model,
        26: effective_region,
        29: str(access_token),
        30: "1",
        41: carrier,
        42: "4G",
        57: prof.signature_md5,
        60: "109278",
        61: "55402",
        62: "868",
        64: "55927",
        65: "109278",
        66: "55927",
        67: "109278",
        70: int(platform),
        73: "2",
        74: f"/data/app/~~{apk_dir_hash}==/com.dts.freefireth/lib/arm64",
        76: "1",
        77: f"{apk_sig_hash}|/data/app/~~{apk_dir_hash}==/com.dts.freefireth/base.apk",
        78: "3",
        79: "2",
        81: "64",
        83: prof.client_version_code,
        85: "3",
        86: "OpenGLES2",
        87: "8191",
        88: "4",
        90: prof.default_city,
        91: prof.default_city,
        92: prof.default_asn,
        93: prof.release_channel,
        94: prof.login_token_blob,
        95: prof.engine_init_flag,
        96: '{"cur_rate":[60,90,120],"support_etc2":false}',
        97: "1",
        98: "1",
        99: "4",
        100: "4",
        102: prof.field_102_bytes,
        103: "1",
        104: "52837",
        105: "1",
        106: prof.hot_update_urls,
        107: prof.client_hash,
    }
    if prof.field_108_bytes:
        fields[108] = prof.field_108_bytes
    return fields


def create_majorlogin_payload(
    uid: str,
    open_id: str,
    access_token: str,
    region: Optional[str] = None,
    profile: Optional[OBProfile] = None,
    platform: int = 4,
) -> bytes:
    """Serializes and AES-CBC encrypts the MajorLogin protobuf payload."""
    fields = build_majorlogin_fields(
        uid,
        open_id,
        access_token,
        region=region,
        profile=profile,
        platform=platform,
    )
    raw = encode_message(fields, omit_defaults=False)
    return encrypt_message(raw, profile=profile)
