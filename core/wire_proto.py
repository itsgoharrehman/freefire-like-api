# -*- coding: utf-8 -*-
"""Pure-Python Protobuf 3 wire codec and JWT / MajorLogin decoders."""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional, Tuple


def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def decode_varint(data: bytes, offset: int, end: Optional[int] = None) -> Tuple[int, int]:
    limit = len(data) if end is None else end
    result = 0
    shift = 0
    idx = offset
    while True:
        if idx >= limit:
            raise ValueError("Truncated varint")
        byte = data[idx]
        idx += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, idx
        shift += 7
        if shift >= 70:
            raise ValueError("Varint exceeds 10 bytes")


def encode_message(fields: Dict[int, Any], omit_defaults: bool = False) -> bytes:
    parts: List[bytes] = []
    for field_num in sorted(fields.keys()):
        val = fields[field_num]
        if val is None:
            continue
        if isinstance(val, int):
            if omit_defaults and val == 0:
                continue
            parts.append(encode_varint((field_num << 3) | 0) + encode_varint(val))
        elif isinstance(val, str):
            if omit_defaults and val == "":
                continue
            encoded = val.encode("utf-8")
            parts.append(encode_varint((field_num << 3) | 2) + encode_varint(len(encoded)) + encoded)
        elif isinstance(val, (bytes, bytearray)):
            if omit_defaults and len(val) == 0:
                continue
            raw = bytes(val)
            parts.append(encode_varint((field_num << 3) | 2) + encode_varint(len(raw)) + raw)
        else:
            raise TypeError(f"Unsupported protobuf field type for field {field_num}: {type(val).__name__}")
    return b"".join(parts)


def decode_message(data: bytes, offset: int = 0, end: Optional[int] = None) -> Dict[int, Tuple[int, Any]]:
    """Decodes top-level fields from a protobuf buffer, keeping last occurrence per field number."""
    limit = len(data) if end is None else end
    idx = offset
    fields: Dict[int, Tuple[int, Any]] = {}

    while idx < limit:
        tag, idx = decode_varint(data, idx, limit)
        wire_type = tag & 0x07
        field_num = tag >> 3
        if field_num <= 0 or field_num > 536870911:
            raise ValueError(f"Invalid field number: {field_num}")

        if wire_type == 0:
            val, idx = decode_varint(data, idx, limit)
            fields[field_num] = (0, val)
        elif wire_type == 1:
            if idx + 8 > limit:
                raise ValueError("Truncated 64-bit fixed field")
            fields[field_num] = (1, data[idx : idx + 8])
            idx += 8
        elif wire_type == 2:
            length, idx = decode_varint(data, idx, limit)
            if idx + length > limit:
                raise ValueError("Truncated length-delimited field")
            fields[field_num] = (2, data[idx : idx + length])
            idx += length
        elif wire_type == 5:
            if idx + 4 > limit:
                raise ValueError("Truncated 32-bit fixed field")
            fields[field_num] = (5, data[idx : idx + 4])
            idx += 4
        else:
            raise ValueError(f"Unsupported wire type: {wire_type}")

    return fields


def extract_jwt_payload(token: str) -> Dict[str, Any]:
    """Decodes the unverified JWT JSON payload section safely."""
    if not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def extract_jwt_exp(token: str) -> int:
    payload = extract_jwt_payload(token)
    try:
        return int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return 0


def parse_majorlogin_response(data: bytes) -> Dict[str, Any]:
    """Extracts account_id, region, JWT token, exp, and server_url from MajorLogin binary response."""
    if not data:
        return {}

    # MajorLogin responses may start at offset 0 or after a binary envelope header (commonly 64 bytes).
    seen = set()
    offsets: List[int] = []
    for cand in [0, 64] + list(range(1, min(128, len(data)))):
        if cand < len(data) and cand not in seen:
            seen.add(cand)
            offsets.append(cand)

    for off in offsets:
        try:
            fields = decode_message(data, off)
        except ValueError:
            continue

        f1 = fields.get(1)
        f8 = fields.get(8)
        if not f1 or f1[0] != 0 or not f8 or f8[0] != 2:
            continue

        try:
            token = f8[1].decode("utf-8")
        except UnicodeDecodeError:
            continue

        jwt_payload = extract_jwt_payload(token)
        try:
            exp = int(jwt_payload.get("exp", 0))
        except (TypeError, ValueError):
            exp = 0
        if exp <= 0:
            continue

        region = ""
        f2 = fields.get(2)
        if f2 and f2[0] == 2:
            region = f2[1].decode("utf-8", errors="ignore").strip().upper()
        if not region:
            region = str(jwt_payload.get("lock_region") or jwt_payload.get("noti_region") or "").strip().upper()

        server_url = ""
        f10 = fields.get(10)
        if f10 and f10[0] == 2:
            server_url = f10[1].decode("utf-8", errors="ignore").strip().rstrip("/")

        return {
            "account_id": int(f1[1]),
            "region": region,
            "token": token,
            "exp": exp,
            "server_url": server_url,
            "jwt_payload": jwt_payload,
        }

    return {}
