"""Local encrypted secret store implementing the ``KeyVault`` Protocol (FR-M7-12, M11-04 precursor).

Single-file JSON of ``key_ref -> Fernet token`` (AES-128-CBC + HMAC-SHA256, authenticated), written
atomically. The master key comes from ``HNYZON_SECRET_KEY``. Intended for the self-hosted edition;
the SaaS edition swaps in a KMS-backed vault behind the same Protocol (Module 8).

Never log values returned by ``get_secret``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from app.core.errors import ConfigError, HnyzonError


class VaultError(HnyzonError):
    code = "vault_error"


def generate_key() -> str:
    return Fernet.generate_key().decode()


class VaultNotConfiguredError(HnyzonError):
    code = "vault_not_configured"
    status = 503


class UnconfiguredVault:
    """Stands in when HNYZON_SECRET_KEY is missing: every use fails closed with a clear 503."""

    async def get_secret(self, key_ref: str) -> str:
        raise VaultNotConfiguredError(
            "secret vault not configured: set HNYZON_SECRET_KEY", missing_input="secret_key"
        )

    async def put_secret(self, key_ref: str, value: str) -> None:
        await self.get_secret(key_ref)

    async def revoke(self, key_ref: str) -> None:
        await self.get_secret(key_ref)


class LocalEncryptedVault:
    def __init__(self, path: Path, master_key: SecretStr | None) -> None:
        if master_key is None or not master_key.get_secret_value():
            raise ConfigError(
                "HNYZON_SECRET_KEY is required for the local vault "
                '(generate one with `python -c "from app.platform.vault_local import generate_key; '
                'print(generate_key())"`)',
                missing_input="secret_key",
            )
        try:
            self._fernet = Fernet(master_key.get_secret_value().encode())
        except (ValueError, TypeError) as exc:
            raise ConfigError(
                "HNYZON_SECRET_KEY is not a valid Fernet key", missing_input="secret_key"
            ) from exc
        self._path = path
        self._lock = asyncio.Lock()

    def _load(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VaultError(
                "vault file unreadable or corrupt", missing_input="vault_file"
            ) from exc
        if not isinstance(data, dict):
            raise VaultError("vault file has unexpected structure", missing_input="vault_file")
        return {str(k): str(v) for k, v in data.items()}

    def _save(self, data: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".vault-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True)
            with contextlib.suppress(OSError):  # Windows: best effort
                os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    async def get_secret(self, key_ref: str) -> str:
        async with self._lock:
            token = self._load().get(key_ref)
        if token is None:
            raise KeyError(key_ref)
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise VaultError(
                f"secret {key_ref!r} cannot be decrypted (wrong master key or tampered file)",
                missing_input=key_ref,
            ) from exc

    async def put_secret(self, key_ref: str, value: str) -> None:
        async with self._lock:
            data = self._load()
            data[key_ref] = self._fernet.encrypt(value.encode()).decode()
            self._save(data)

    async def revoke(self, key_ref: str) -> None:
        async with self._lock:
            data = self._load()
            if data.pop(key_ref, None) is not None:
                self._save(data)

    async def rekey(self, new_key: SecretStr) -> None:
        """Re-encrypt every secret under a new master key (call after rotating HNYZON_SECRET_KEY)."""
        new = Fernet(new_key.get_secret_value().encode())
        async with self._lock:
            data = self._load()
            rotated = {
                k: new.encrypt(self._fernet.decrypt(v.encode())).decode() for k, v in data.items()
            }
            self._save(rotated)
            self._fernet = new
