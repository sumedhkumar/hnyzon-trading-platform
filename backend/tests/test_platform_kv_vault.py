"""Key-value store conformance (in-memory AND real Redis) and the local encrypted vault."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.clock import FakeClock
from app.core.errors import ConfigError
from app.core.interfaces import KeyVault
from app.platform.kv import InMemoryKV, KeyValueStore, RedisKV
from app.platform.vault_local import LocalEncryptedVault, VaultError, generate_key


@dataclass
class KvEnv:
    kv: KeyValueStore
    kind: str
    clock: FakeClock

    async def advance(self, seconds: float) -> None:
        if self.kind == "memory":
            self.clock.advance(seconds=seconds)
        else:
            await asyncio.sleep(seconds)


@pytest.fixture(params=["memory", "redis"])
async def env(request: pytest.FixtureRequest) -> AsyncIterator[KvEnv]:
    clock = FakeClock()
    if request.param == "memory":
        yield KvEnv(InMemoryKV(clock), "memory", clock)
        return
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set (Redis conformance is mandatory in CI)")
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)
    yield KvEnv(RedisKV(client, prefix=f"t{uuid.uuid4().hex[:8]}:"), "redis", clock)
    await client.aclose()


async def test_protocol_and_incr_counts_atomically(env: KvEnv) -> None:
    assert isinstance(env.kv, KeyValueStore)
    results = await asyncio.gather(*(env.kv.incr("c", ttl=30) for _ in range(50)))
    assert sorted(results) == list(range(1, 51))
    assert await env.kv.get("c") == "50"


async def test_incr_ttl_set_on_creation_and_expiry_resets_the_counter(env: KvEnv) -> None:
    assert await env.kv.incr("w", ttl=1.0) == 1
    remaining = await env.kv.ttl("w")
    assert remaining is not None and 0 < remaining <= 1.0
    assert await env.kv.incr("w", ttl=1.0) == 2  # ttl is NOT extended by later increments
    await env.advance(1.3)
    assert await env.kv.get("w") is None and await env.kv.ttl("w") is None
    assert await env.kv.incr("w", ttl=1.0) == 1


async def test_set_if_absent_is_a_mutex(env: KvEnv) -> None:
    wins = await asyncio.gather(
        *(env.kv.set_if_absent("lock", f"owner{i}", ttl=30) for i in range(20))
    )
    assert sum(wins) == 1
    await env.kv.delete("lock")
    assert await env.kv.set_if_absent("lock", "again", ttl=30) is True


async def test_set_if_absent_expires(env: KvEnv) -> None:
    assert await env.kv.set_if_absent("k", "v", ttl=0.5)
    assert not await env.kv.set_if_absent("k", "v2", ttl=0.5)
    await env.advance(0.8)
    assert await env.kv.set_if_absent("k", "v3", ttl=0.5)
    assert await env.kv.get("k") == "v3"


async def test_lease_refresh_and_release_only_by_the_owner(env: KvEnv) -> None:
    assert await env.kv.set_if_absent("lease", "me", ttl=1.0)
    assert not await env.kv.refresh_if_owner("lease", "someone-else", ttl=30)
    assert not await env.kv.release_if_owner("lease", "someone-else")
    assert await env.kv.refresh_if_owner("lease", "me", ttl=30)
    remaining = await env.kv.ttl("lease")
    assert remaining is not None and remaining > 5
    assert await env.kv.release_if_owner("lease", "me")
    assert await env.kv.get("lease") is None
    assert not await env.kv.refresh_if_owner("lease", "me", ttl=5)  # gone


async def test_delete_and_missing_keys(env: KvEnv) -> None:
    assert await env.kv.get("nope") is None and await env.kv.ttl("nope") is None
    await env.kv.delete("nope")  # no error
    await env.kv.set_if_absent("x", "1", ttl=10)
    await env.kv.delete("x")
    assert await env.kv.get("x") is None


# ---- local vault ------------------------------------------------------------------------------
@pytest.fixture
def key() -> SecretStr:
    return SecretStr(generate_key())


async def test_vault_roundtrip_is_encrypted_on_disk(tmp_path: Path, key: SecretStr) -> None:
    path = tmp_path / "vault.json"
    v = LocalEncryptedVault(path, key)
    assert isinstance(v, KeyVault)
    await v.put_secret("dhan:access_token", "super-secret-jwt")
    await v.put_secret("bybit:key", "abc123")
    assert await v.get_secret("dhan:access_token") == "super-secret-jwt"
    raw = path.read_text(encoding="utf-8")
    assert "super-secret-jwt" not in raw and "abc123" not in raw  # never plaintext at rest
    assert set(json.loads(raw)) == {"dhan:access_token", "bybit:key"}
    assert await LocalEncryptedVault(path, key).get_secret("bybit:key") == "abc123"  # persists


async def test_vault_missing_revoke_and_overwrite(tmp_path: Path, key: SecretStr) -> None:
    v = LocalEncryptedVault(tmp_path / "v.json", key)
    with pytest.raises(KeyError):
        await v.get_secret("none")
    await v.put_secret("k", "one")
    await v.put_secret("k", "two")
    assert await v.get_secret("k") == "two"
    await v.revoke("k")
    await v.revoke("k")  # idempotent
    with pytest.raises(KeyError):
        await v.get_secret("k")


async def test_vault_detects_wrong_key_and_tampering(tmp_path: Path, key: SecretStr) -> None:
    path = tmp_path / "v.json"
    await LocalEncryptedVault(path, key).put_secret("k", "value")
    with pytest.raises(VaultError):
        await LocalEncryptedVault(path, SecretStr(generate_key())).get_secret("k")
    data = json.loads(path.read_text())
    data["k"] = data["k"][:-4] + "AAAA"
    path.write_text(json.dumps(data))
    with pytest.raises(VaultError):
        await LocalEncryptedVault(path, key).get_secret("k")
    path.write_text("not json")
    with pytest.raises(VaultError) as e:
        await LocalEncryptedVault(path, key).get_secret("k")
    assert e.value.missing_input == "vault_file"
    path.write_text("[1,2]")
    with pytest.raises(VaultError):
        await LocalEncryptedVault(path, key).get_secret("k")


def test_vault_requires_a_valid_master_key(tmp_path: Path) -> None:
    for bad in (None, SecretStr(""), SecretStr("not-a-fernet-key")):
        with pytest.raises(ConfigError) as e:
            LocalEncryptedVault(tmp_path / "v.json", bad)
        assert e.value.missing_input == "secret_key"


async def test_vault_rekey(tmp_path: Path, key: SecretStr) -> None:
    path = tmp_path / "v.json"
    v = LocalEncryptedVault(path, key)
    await v.put_secret("a", "1")
    await v.put_secret("b", "2")
    new = SecretStr(generate_key())
    await v.rekey(new)
    assert await v.get_secret("a") == "1"
    fresh = LocalEncryptedVault(path, new)
    assert (await fresh.get_secret("a"), await fresh.get_secret("b")) == ("1", "2")
    with pytest.raises(VaultError):
        await LocalEncryptedVault(path, key).get_secret("a")  # old key no longer works
