"""The one place a key vault is built from settings (FR-M11-04).

Envelope encryption everywhere: a data key per secret, wrapped by a key-encryption key that lives in a KMS (``kms_provider=aws``) or is
derived from ``HNYZON_SECRET_KEY`` (self-host). A vault file written by the earlier ``LocalEncryptedVault`` is migrated on first use.
Without a master key the vault is the fail-closed ``UnconfiguredVault``.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.errors import ConfigError
from app.core.interfaces import KeyVault
from app.platform.vault_envelope import AwsKms, EnvelopeVault, Kms, LocalKms
from app.platform.vault_local import UnconfiguredVault


def build_kms(settings: Settings, aws_client: Any | None = None) -> Kms:
    if settings.kms_provider == "aws":
        assert settings.aws_kms_key_arn is not None  # validated by Settings
        if aws_client is None:
            try:
                boto3 = importlib.import_module("boto3")
            except ImportError as exc:
                raise ConfigError(
                    "kms_provider=aws needs the 'boto3' package", missing_input="boto3"
                ) from exc
            aws_client = boto3.client("kms")
        return AwsKms(aws_client, settings.aws_kms_key_arn)
    return LocalKms(settings.secret_key)


def build_vault(settings: Settings, aws_client: Any | None = None) -> KeyVault:
    try:
        kms = build_kms(settings, aws_client)
    except ConfigError:
        return UnconfiguredVault()
    return EnvelopeVault(Path(settings.vault_file), kms, legacy_master=settings.secret_key)
