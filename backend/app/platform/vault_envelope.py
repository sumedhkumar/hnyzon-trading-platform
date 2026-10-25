"""Envelope-encrypted key vault (FR-M11-04): a data key per secret, wrapped by a key-encryption key held by a KMS.

* Every secret is encrypted with AES-256-GCM under its OWN random data key (DEK). The ciphertext is bound to the secret's name
  (AES-GCM associated data), so swapping two stored entries makes both fail to decrypt instead of returning the wrong secret.
* The DEK is stored only wrapped by the KEK. The KEK never touches the vault file: ``LocalKms`` derives it from ``HNYZON_SECRET_KEY``
  (self-host); ``AwsKms`` calls AWS KMS (SaaS). Rotating the KEK rewraps every DEK without decrypting a single secret.
* Decryption happens at call time, inside the process that needs the secret (``VaultCredentials`` in the broker adapters); values are
  never cached, logged or returned by the API (``masked`` is for display only).
* Revocation deletes the entry. The file is written atomically.

``EnvelopeVault`` implements the same ``KeyVault`` protocol as the old ``LocalEncryptedVault`` and can import its file.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.core.errors import ConfigError
from app.core.logging import get_logger
from app.platform.vault_local import VaultError

log = get_logger(__name__)
MASK = "•" * 8


class Kms(Protocol):
    key_id: str

    async def wrap(self, dek: bytes) -> bytes: ...

    async def unwrap(self, blob: bytes) -> bytes: ...


class LocalKms:
    """Self-host KMS: the KEK is the Fernet master key from the environment."""

    def __init__(self, master_key: SecretStr | None, key_id: str = "local-1") -> None:
        if master_key is None or not master_key.get_secret_value():
            raise ConfigError(
                "HNYZON_SECRET_KEY is required for the key vault", missing_input="secret_key"
            )
        try:
            self._fernet = Fernet(master_key.get_secret_value().encode())
        except ValueError:
            raise ConfigError(
                "HNYZON_SECRET_KEY is not a valid Fernet key", missing_input="secret_key"
            ) from None
        self.key_id = key_id

    async def wrap(self, dek: bytes) -> bytes:
        return self._fernet.encrypt(dek)

    async def unwrap(self, blob: bytes) -> bytes:
        try:
            return self._fernet.decrypt(blob)
        except InvalidToken:
            raise VaultError(
                "the key-encryption key does not match this vault (wrong HNYZON_SECRET_KEY?)"
            ) from None


class AwsKms:
    """AWS KMS adapter. ``client`` is a boto3 ``kms`` client (anything with ``encrypt``/``decrypt``); calls run in a worker thread."""

    def __init__(self, client: Any, key_arn: str) -> None:
        self._client, self._arn = client, key_arn
        self.key_id = key_arn

    async def wrap(self, dek: bytes) -> bytes:
        out = await asyncio.to_thread(self._client.encrypt, KeyId=self._arn, Plaintext=dek)
        return bytes(out["CiphertextBlob"])

    async def unwrap(self, blob: bytes) -> bytes:
        try:
            out = await asyncio.to_thread(
                self._client.decrypt, KeyId=self._arn, CiphertextBlob=blob
            )
        except Exception as exc:
            raise VaultError(f"KMS refused to unwrap a data key ({type(exc).__name__})") from None
        return bytes(out["Plaintext"])


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode())


class EnvelopeVault:
    """``legacy_master`` (optional) makes the vault migrate a file written by ``LocalEncryptedVault`` the first time it is used; the old
    file is kept next to it as ``<name>.legacy`` so nothing is lost if the master key turns out not to match."""

    def __init__(self, path: Path, kms: Kms, legacy_master: SecretStr | None = None) -> None:
        self._path, self._kms, self._legacy_master = path, kms, legacy_master
        self._lock = asyncio.Lock()
        self._migrate_lock = asyncio.Lock()
        self._ready = legacy_master is None

    async def _ensure(self) -> None:
        if self._ready:
            return
        async with self._migrate_lock:
            if self._ready:
                return
            assert self._legacy_master is not None
            legacy = await asyncio.to_thread(_peek_legacy, self._path)
            if legacy is not None:
                backup = self._path.with_name(self._path.name + ".legacy")
                await asyncio.to_thread(os.replace, self._path, backup)
                imported = await self._import(legacy, self._legacy_master)
                if imported < len(legacy):
                    log.warning(
                        "vault_migration_skipped_entries",
                        skipped=len(legacy) - imported,
                        backup=str(backup),
                    )
            self._ready = True

    # ---- storage ---------------------------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"version": 2, "entries": {}}
        data: dict[str, Any] = json.loads(self._path.read_text(encoding="utf-8"))
        if data.get("version") != 2:
            raise VaultError("unrecognised vault file (is this a legacy vault? use import_legacy)")
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    # ---- KeyVault protocol -----------------------------------------------------------------------
    async def put_secret(self, key_ref: str, value: str) -> None:
        await self._ensure()
        await self._put(key_ref, value)

    async def _put(self, key_ref: str, value: str) -> None:
        dek, nonce = AESGCM.generate_key(bit_length=256), secrets.token_bytes(12)
        ciphertext = AESGCM(dek).encrypt(nonce, value.encode(), key_ref.encode())
        wrapped = await self._kms.wrap(dek)
        async with self._lock:
            data = self._load()
            data["entries"][key_ref] = {
                "wrapped_dek": _b64(wrapped), "nonce": _b64(nonce), "ciphertext": _b64(ciphertext), "kek_id": self._kms.key_id,
                "updated": datetime.now(UTC).isoformat(),
            }  # fmt: skip
            self._save(data)

    async def get_secret(self, key_ref: str) -> str:
        await self._ensure()
        async with self._lock:
            entry = self._load()["entries"].get(key_ref)
        if entry is None:
            raise KeyError(key_ref)
        dek = await self._kms.unwrap(_unb64(entry["wrapped_dek"]))
        try:
            return (
                AESGCM(dek)
                .decrypt(_unb64(entry["nonce"]), _unb64(entry["ciphertext"]), key_ref.encode())
                .decode()
            )
        except Exception:
            raise VaultError(
                f"secret '{key_ref}' failed authentication (the vault file was altered)"
            ) from None

    async def revoke(self, key_ref: str) -> None:
        await self._ensure()
        async with self._lock:
            data = self._load()
            if data["entries"].pop(key_ref, None) is not None:
                self._save(data)

    # ---- management ------------------------------------------------------------------------------
    async def refs(self) -> list[str]:
        await self._ensure()
        async with self._lock:
            return sorted(self._load()["entries"])

    async def masked(self, key_ref: str) -> str:
        """Display form: never the value. Long secrets reveal their last 4 characters (to tell two keys apart), short ones nothing."""
        value = await self.get_secret(key_ref)
        return MASK + value[-4:] if len(value) >= 16 else MASK

    async def rotate(self, new_kms: Kms) -> int:
        """Rewrap every data key under ``new_kms`` (secrets are not decrypted). Returns how many entries were rewrapped."""
        await self._ensure()
        async with self._lock:
            data = self._load()
            for entry in data["entries"].values():
                dek = await self._kms.unwrap(_unb64(entry["wrapped_dek"]))
                entry["wrapped_dek"] = _b64(await new_kms.wrap(dek))
                entry["kek_id"] = new_kms.key_id
            self._save(data)
            self._kms = new_kms
            return len(data["entries"])

    async def import_legacy(self, legacy_path: Path, master_key: SecretStr) -> int:
        """Re-encrypt a ``LocalEncryptedVault`` file (key_ref -> Fernet token) into this vault. Returns the number imported."""
        await self._ensure()
        return await self._import(await asyncio.to_thread(_read_legacy, legacy_path), master_key)

    async def _import(self, legacy: dict[str, str], master_key: SecretStr) -> int:
        fernet = Fernet(master_key.get_secret_value().encode())
        imported = 0
        for ref, token in legacy.items():
            try:
                value = fernet.decrypt(token.encode()).decode()
            except InvalidToken:
                continue
            await self._put(ref, value)
            imported += 1
        return imported


def _peek_legacy(path: Path) -> dict[str, str] | None:
    """The file's content when it is a legacy (un-versioned, ref -> token) vault, else None."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(data, dict)
        and "version" not in data
        and all(isinstance(v, str) for v in data.values())
    ):
        return {str(k): v for k, v in data.items()}
    return None


def _read_legacy(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return data
