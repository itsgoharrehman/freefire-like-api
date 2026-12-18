# -*- coding: utf-8 -*-
"""Unit tests for pure-Python protobuf wire codec, crypto, and deterministic fingerprints."""
from __future__ import annotations

import time
from core.crypto import decrypt_message, sign_gop_payload
from core.protocol import (
    build_majorlogin_fields,
    create_like_payload,
    create_profile_payload,
    parse_profile_response,
)
from core.wire_proto import (
    decode_message,
    encode_message,
    encode_varint,
    extract_jwt_exp,
    parse_majorlogin_response,
)
from tests.conftest import make_jwt, make_majorlogin_body, make_profile_body


def test_like_payload_encrypt_decrypt_roundtrip():
    enc = create_like_payload(1234567890, "bd")
    raw = decrypt_message(enc)
    fields = decode_message(raw)
    assert fields[1] == (0, 1234567890)
    assert fields[2] == (2, b"BD")


def test_profile_payload_encrypt_decrypt_roundtrip():
    enc = create_profile_payload(9876543210)
    raw = decrypt_message(enc)
    fields = decode_message(raw)
    assert fields[1] == (0, 9876543210)
    assert fields[2] == (0, 1)


def test_parse_profile_response_skips_unknown_fields_and_rejects_empty():
    wire = make_profile_body(
        uid=2233445566,
        nickname="PlayerOne",
        region="BD",
        level=75,
        likes=9911,
        include_unknown_fields=True,
    )
    # Append fixed64 (wire 1) and fixed32 (wire 5) unknown fields inside AccountInfo
    inner_with_fixed = decode_message(wire)[1][1] + encode_varint((88 << 3) | 1) + (b"\x01" * 8) + encode_varint((89 << 3) | 5) + (b"\x02" * 4)
    wrapped = encode_message({1: inner_with_fixed})

    parsed = parse_profile_response(wrapped)
    assert parsed == {
        "uid": 2233445566,
        "nickname": "PlayerOne",
        "region": "BD",
        "level": 75,
        "likes": 9911,
    }
    assert parse_profile_response(b"") is None
    assert parse_profile_response(b"\xff\xff\xff") is None
    # Zero UID should be treated as missing profile
    assert parse_profile_response(make_profile_body(0, "", "", 0, 0)) is None


def test_parse_majorlogin_response_offsets_and_corruption_rejection():
    tok = make_jwt(555001, region="BD", exp_offset=7200)
    url = "https://clientbp.ppmainecoonghj.com"

    # Offset 0
    body0 = make_majorlogin_body(555001, "BD", tok, url)
    parsed0 = parse_majorlogin_response(body0)
    assert parsed0["account_id"] == 555001
    assert parsed0["region"] == "BD"
    assert parsed0["token"] == tok
    assert parsed0["server_url"] == url
    assert parsed0["exp"] > int(time.time())

    # Offset 64 envelope prefix
    body64 = make_majorlogin_body(555001, "PK", tok, url, prefix=b"\x00" * 64)
    parsed64 = parse_majorlogin_response(body64)
    assert parsed64["account_id"] == 555001
    assert parsed64["region"] == "PK"
    assert parsed64["token"] == tok

    # Reject non-JWT garbage inside field 8
    bad_body = encode_message({1: 555001, 8: "not-a-valid-jwt"})
    assert parse_majorlogin_response(bad_body) == {}
    assert extract_jwt_exp("invalid.token") == 0


def test_deterministic_hardware_fingerprint_per_uid():
    fp_a1 = build_majorlogin_fields("100001", "oid-1", "tok-1", region="BD")
    fp_a2 = build_majorlogin_fields("100001", "oid-1", "tok-2", region="BD")
    fp_b1 = build_majorlogin_fields("100002", "oid-2", "tok-1", region="BD")

    # Same UID keeps consistent physical device identifiers across refreshes
    for key in (8, 10, 17, 18, 19, 20, 25, 74, 77):
        assert fp_a1[key] == fp_a2[key]

    # Different UIDs receive distinct device identifiers
    assert fp_a1[19] != fp_b1[19]
    assert fp_a1[74] != fp_b1[74]


def test_gop_signature_is_deterministic_sha256_hex():
    sig1 = sign_gop_payload(b'{"uid":1}')
    sig2 = sign_gop_payload(b'{"uid":1}')
    assert sig1 == sig2
    assert len(sig1) == 64


def test_ob56_profile_fields_and_dynamic_login_headers():
    from config.settings import settings

    prof = settings.ob
    assert prof.ob_version == "OB56"
    assert prof.app_version == "1.135.4"
    assert prof.aes_key == b"4>!?DMF*4U+:T$.4"
    assert prof.aes_iv == b"tru1*eN!tIC.b}j~"

    hdrs = prof.login_headers()
    assert hdrs["ReleaseVersion"] == "OB56"
    assert hdrs["X-GA-SV"].isdigit()
    assert abs(int(hdrs["X-GA-SV"]) - int(time.time())) <= 5
    assert hdrs["Accept"] == "*/*"
    assert hdrs["Accept-Encoding"] == "deflate, gzip"
    assert hdrs["Authorization"] == "Bearer"

    fields = build_majorlogin_fields("100001", "oid-1", "tok-1", region="BD", profile=prof, platform=7)
    assert fields[70] == 7
    assert fields[93] == prof.release_channel
    assert fields[95] == prof.engine_init_flag
    assert (108 in fields) == bool(prof.field_108_bytes)
