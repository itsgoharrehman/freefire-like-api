# -*- coding: utf-8 -*-
"""AES-CBC payload encryption and GOP HMAC-SHA256 signing."""
from __future__ import annotations

import hashlib
import hmac
from typing import Optional
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from config.settings import OBProfile, settings


def encrypt_cbc(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return cipher.encrypt(pad(plaintext, AES.block_size))


def decrypt_cbc(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return unpad(cipher.decrypt(ciphertext), AES.block_size)


def encrypt_message(plaintext: bytes, profile: Optional[OBProfile] = None) -> bytes:
    prof = profile or settings.ob
    return encrypt_cbc(plaintext, prof.aes_key, prof.aes_iv)


def decrypt_message(ciphertext: bytes, profile: Optional[OBProfile] = None) -> bytes:
    prof = profile or settings.ob
    return decrypt_cbc(ciphertext, prof.aes_key, prof.aes_iv)


def sign_gop_payload(payload: bytes, profile: Optional[OBProfile] = None) -> str:
    prof = profile or settings.ob
    return hmac.new(prof.gop_client_secret_bytes, payload, hashlib.sha256).hexdigest()
