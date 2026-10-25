"""FR-M11-04: envelope encryption, rotation, revocation, tamper detection, legacy import."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.core.errors import ConfigError
from app.platform.vault_envelope import MASK, AwsKms, EnvelopeVault, LocalKms
from app.platform.vault_local import LocalEncryptedVault, VaultError, generate_key


def _kms(key_id: str = "k1") -> LocalKms:
    return LocalKms(SecretStr(generate_key()), key_id)


async def test_a_secret_round_trips_and_the_file_never_holds_the_plaintext(tmp_path: Path) -> None:
    vault = EnvelopeVault(tmp_path / "v.json", _kms())
    await vault.put_secret("bybit:key", "super-secret-api-key-123456")
    assert await vault.get_secret("bybit:key") == "super-secret-api-key-123456"
    raw = (tmp_path / "v.json").read_text()
    assert "super-secret" not in raw
    assert json.loads(raw)["entries"]["bybit:key"]["kek_id"] == "k1"


async def test_every_secret_gets_its_own_data_key(tmp_path: Path) -> None:
    vault = EnvelopeVault(tmp_path / "v.json", _kms())
    await vault.put_secret("a", "same-value-same-value")
    await vault.put_secret("b", "same-value-same-value")
    entries = json.loads((tmp_path / "v.json").read_text())["entries"]
    assert entries["a"]["wrapped_dek"] != entries["b"]["wrapped_dek"]
    assert entries["a"]["ciphertext"] != entries["b"]["ciphertext"]


async def test_missing_and_revoked_secrets_raise_key_error(tmp_path: Path) -> None:
    vault = EnvelopeVault(tmp_path / "v.json", _kms())
    with pytest.raises(KeyError):
        await vault.get_secret("nope")
    await vault.put_secret("x", "value")
    await vault.revoke("x")
    await vault.revoke("x")  # idempotent
    with pytest.raises(KeyError):
        await vault.get_secret("x")
    assert await vault.refs() == []


async def test_masked_display_never_reveals_short_secrets_and_only_the_tail_of_long_ones(
    tmp_path: Path,
) -> None:
    vault = EnvelopeVault(tmp_path / "v.json", _kms())
    await vault.put_secret("short", "abc123")
    await vault.put_secret("long", "abcdefghijklmnopqrstuvwxyz")
    assert await vault.masked("short") == MASK
    assert await vault.masked("long") == MASK + "wxyz"
    assert await vault.refs() == ["long", "short"]


async def test_swapping_two_entries_makes_both_fail_instead_of_returning_the_wrong_secret(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v.json"
    vault = EnvelopeVault(path, _kms())
    await vault.put_secret("live:key", "live-secret-value-1")
    await vault.put_secret("paper:key", "paper-secret-value-2")
    data = json.loads(path.read_text())
    e = data["entries"]
    e["live:key"], e["paper:key"] = e["paper:key"], e["live:key"]
    path.write_text(json.dumps(data))
    for ref in ("live:key", "paper:key"):
        with pytest.raises(VaultError):
            await vault.get_secret(ref)


async def test_a_flipped_ciphertext_bit_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "v.json"
    vault = EnvelopeVault(path, _kms())
    await vault.put_secret("k", "value-value-value")
    data = json.loads(path.read_text())
    ct = bytearray(__import__("base64").b64decode(data["entries"]["k"]["ciphertext"]))
    ct[0] ^= 1
    data["entries"]["k"]["ciphertext"] = __import__("base64").b64encode(bytes(ct)).decode()
    path.write_text(json.dumps(data))
    with pytest.raises(VaultError, match="altered"):
        await vault.get_secret("k")


async def test_the_wrong_master_key_cannot_open_the_vault(tmp_path: Path) -> None:
    path = tmp_path / "v.json"
    await EnvelopeVault(path, _kms()).put_secret("k", "value-value-value")
    with pytest.raises(VaultError, match="key-encryption key"):
        await EnvelopeVault(path, _kms()).get_secret("k")


async def test_rotating_the_kek_rewraps_every_secret_and_retires_the_old_key(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v.json"
    old, new = _kms("old"), _kms("new")
    vault = EnvelopeVault(path, old)
    for i in range(3):
        await vault.put_secret(f"s{i}", f"value-number-{i}-xxxxxxxx")
    assert await vault.rotate(new) == 3
    assert {e["kek_id"] for e in json.loads(path.read_text())["entries"].values()} == {"new"}
    assert await vault.get_secret("s1") == "value-number-1-xxxxxxxx"
    with pytest.raises(VaultError):  # the old key no longer opens anything
        await EnvelopeVault(path, old).get_secret("s1")
    assert await EnvelopeVault(path, new).get_secret("s2") == "value-number-2-xxxxxxxx"


async def test_a_legacy_vault_is_imported_and_a_legacy_file_is_not_silently_misread(
    tmp_path: Path,
) -> None:
    master = SecretStr(generate_key())
    legacy_path = tmp_path / "legacy.json"
    legacy = LocalEncryptedVault(legacy_path, master)
    await legacy.put_secret("old:ref", "legacy-secret-value")
    # a token made with some other key is skipped, not fatal
    data = json.loads(legacy_path.read_text())
    data["foreign"] = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    legacy_path.write_text(json.dumps(data))

    new_path = tmp_path / "new.json"
    vault = EnvelopeVault(new_path, LocalKms(master))
    assert await vault.import_legacy(legacy_path, master) == 1
    assert await vault.get_secret("old:ref") == "legacy-secret-value"
    assert await vault.import_legacy(tmp_path / "missing.json", master) == 0
    with pytest.raises(VaultError, match="legacy"):
        await EnvelopeVault(legacy_path, LocalKms(master)).refs()


def test_the_local_kms_refuses_a_missing_or_invalid_master_key() -> None:
    with pytest.raises(ConfigError):
        LocalKms(None)
    with pytest.raises(ConfigError):
        LocalKms(SecretStr(""))
    with pytest.raises(ConfigError):
        LocalKms(SecretStr("not-a-fernet-key"))


class _FakeAwsClient:
    """Stands in for boto3's kms client: 'encrypts' by XOR so a different key id cannot decrypt."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def encrypt(self, *, KeyId: str, Plaintext: bytes) -> dict[str, Any]:
        self.calls.append("encrypt")
        pad = KeyId.encode()
        return {
            "CiphertextBlob": bytes(b ^ pad[i % len(pad)] for i, b in enumerate(Plaintext))
            + b"|"
            + pad
        }

    def decrypt(self, *, KeyId: str, CiphertextBlob: bytes) -> dict[str, Any]:
        self.calls.append("decrypt")
        body, _, tag = CiphertextBlob.rpartition(b"|")
        if tag != KeyId.encode():
            raise RuntimeError("AccessDenied")
        return {"Plaintext": bytes(b ^ tag[i % len(tag)] for i, b in enumerate(body))}


async def test_the_aws_kms_adapter_wraps_and_unwraps_and_maps_failures_to_vault_errors(
    tmp_path: Path,
) -> None:
    client = _FakeAwsClient()
    vault = EnvelopeVault(tmp_path / "v.json", AwsKms(client, "arn:aws:kms:eu-1:1:key/abc"))
    await vault.put_secret("k", "cloud-secret-value-1")
    assert await vault.get_secret("k") == "cloud-secret-value-1"
    assert client.calls == ["encrypt", "decrypt"]
    other = EnvelopeVault(tmp_path / "v.json", AwsKms(client, "arn:aws:kms:eu-1:1:key/zzz"))
    with pytest.raises(VaultError, match="KMS refused"):
        await other.get_secret("k")


async def test_rotating_from_local_to_aws_kms(tmp_path: Path) -> None:
    vault = EnvelopeVault(tmp_path / "v.json", _kms())
    await vault.put_secret("k", "move-me-to-the-cloud")
    assert await vault.rotate(AwsKms(_FakeAwsClient(), "arn:key")) == 1
    assert await vault.get_secret("k") == "move-me-to-the-cloud"
