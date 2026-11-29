"""CASE — User-scoped integration vault (AES-256-GCM).

One row per (operator, provider). A fresh 96-bit IV is generated for every
write; the 128-bit authentication tag is stored beside the ciphertext. The AAD
binds the envelope to its owner and provider, so a ciphertext moved to another
operator's row can no longer be decrypted.

Nothing here returns plaintext to a browser: `VaultService.status()` exposes
connection booleans plus the provider's safe label only, and `decrypt_secret()`
is the internal just-in-time path used by the workflow engine.
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VAULT_KEY_BYTES = 32
VAULT_IV_BYTES = 12
VAULT_TAG_BYTES = 16
VAULT_MAX_PLAINTEXT_BYTES = 4096
VAULT_PROVIDERS = ("telegram", "gmail")


class VaultError(Exception):
    """The vault is not configured or an envelope is unusable."""


@dataclass(frozen=True, slots=True)
class SealedSecret:
    cipher_text: str
    iv: str
    auth_tag: str


def decode_master_key(material: str) -> bytes:
    """Accept 64 hex chars, base64/base64url of 32 bytes, or 32 raw bytes."""
    trimmed = (material or "").strip()
    if not trimmed:
        raise VaultError("VAULT_MASTER_KEY is not configured")

    if len(trimmed) == 64:
        try:
            key = bytes.fromhex(trimmed)
            if len(key) == VAULT_KEY_BYTES:
                return key
        except ValueError:
            pass

    for encoding in ("base64", "base64url"):
        try:
            key = base64.b64decode(trimmed + "=" * (-len(trimmed) % 4), altchars=b"-_" if encoding == "base64url" else None)
        except (binascii.Error, ValueError):
            continue
        if len(key) == VAULT_KEY_BYTES:
            return key

    raw = trimmed.encode("utf-8")
    if len(raw) == VAULT_KEY_BYTES:
        return raw
    raise VaultError("VAULT_MASTER_KEY must decode to exactly 32 bytes")


def vault_aad(operator_id: str, provider: str) -> str:
    return f"auth-vault:v1:{operator_id}:{provider}"


def workspace_aad(workspace_id: str, purpose: str) -> str:
    """Bind a workspace secret to the workspace and its use (ollama, smtp)."""
    return f"workspace-settings:v1:{workspace_id}:{purpose}"


class SecretVault:
    def __init__(self, master_key: str) -> None:
        self._key = decode_master_key(master_key)

    def encrypt(self, plaintext: str, *, operator_id: str, provider: str) -> SealedSecret:
        return self.seal(plaintext, aad=vault_aad(operator_id, provider))

    def decrypt(
        self,
        secret: SealedSecret,
        *,
        operator_id: str,
        provider: str,
    ) -> str:
        return self.unseal(secret, aad=vault_aad(operator_id, provider))

    def seal(self, plaintext: str, *, aad: str) -> SealedSecret:
        """Encrypt with a caller-supplied AAD (one AES-256-GCM implementation)."""
        raw = (plaintext or "").encode("utf-8")
        if not raw:
            raise VaultError("refusing to seal an empty secret")
        if len(raw) > VAULT_MAX_PLAINTEXT_BYTES:
            raise VaultError(f"secret exceeds {VAULT_MAX_PLAINTEXT_BYTES} bytes")

        iv = os.urandom(VAULT_IV_BYTES)
        envelope = AESGCM(self._key).encrypt(iv, raw, aad.encode("utf-8"))
        cipher_text, auth_tag = envelope[:-VAULT_TAG_BYTES], envelope[-VAULT_TAG_BYTES:]
        return SealedSecret(
            cipher_text=base64.b64encode(cipher_text).decode("ascii"),
            iv=base64.b64encode(iv).decode("ascii"),
            auth_tag=base64.b64encode(auth_tag).decode("ascii"),
        )

    def unseal(self, secret: SealedSecret, *, aad: str) -> str:
        try:
            iv = base64.b64decode(secret.iv, validate=True)
            auth_tag = base64.b64decode(secret.auth_tag, validate=True)
            cipher_text = base64.b64decode(secret.cipher_text, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise VaultError("malformed vault envelope") from exc
        if len(iv) != VAULT_IV_BYTES or len(auth_tag) != VAULT_TAG_BYTES:
            raise VaultError("malformed vault envelope")
        try:
            plaintext = AESGCM(self._key).decrypt(
                iv,
                cipher_text + auth_tag,
                aad.encode("utf-8"),
            )
        except Exception as exc:  # InvalidTag and friends: never leak crypto detail
            raise VaultError("stored vault secret could not be decrypted") from exc
        return plaintext.decode("utf-8")


__all__ = [
    "VAULT_PROVIDERS",
    "VAULT_MAX_PLAINTEXT_BYTES",
    "VaultError",
    "SealedSecret",
    "SecretVault",
    "decode_master_key",
    "vault_aad",
    "workspace_aad",
]
