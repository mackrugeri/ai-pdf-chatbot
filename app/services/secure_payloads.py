"""Authenticated encryption for bounded answer inputs and result objects."""

from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class PayloadCipher:
    _MAGIC = b"AIPDFENC1"

    def __init__(self, key_hex: str | None) -> None:
        if key_hex is None or len(key_hex) != 64:
            raise ValueError("APP_DATA_ENCRYPTION_KEY must contain 32 bytes as hex")
        try:
            key = bytes.fromhex(key_hex)
        except ValueError:
            raise ValueError("APP_DATA_ENCRYPTION_KEY must contain valid hex") from None
        self._cipher = AESGCM(key)

    def encrypt(self, plaintext: bytes, *, context: str) -> bytes:
        nonce = os.urandom(12)
        return self._MAGIC + nonce + self._cipher.encrypt(
            nonce, plaintext, context.encode("utf-8")
        )

    def decrypt(self, ciphertext: bytes, *, context: str) -> bytes:
        if len(ciphertext) < len(self._MAGIC) + 12 + 16 or not ciphertext.startswith(self._MAGIC):
            raise ValueError("Encrypted payload format is invalid")
        nonce_start = len(self._MAGIC)
        nonce = ciphertext[nonce_start : nonce_start + 12]
        try:
            return self._cipher.decrypt(
                nonce,
                ciphertext[nonce_start + 12 :],
                context.encode("utf-8"),
            )
        except InvalidTag:
            raise ValueError("Encrypted payload authentication failed") from None
