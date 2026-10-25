"""Single-flight per (tenant, instrument) (FR-M2-06).

Only one trigger per instrument is processed at a time, so two near-simultaneous signals cannot
produce two concurrent judgments (and two orders) for the same market. The holder is stored in the
lease value so a waiting trigger can say what it is waiting for. A crashed holder frees itself when
the lease TTL lapses.
"""

from __future__ import annotations

import uuid

from app.platform.kv import KeyValueStore


class SingleFlight:
    def __init__(self, kv: KeyValueStore, *, lease_seconds: float = 180.0) -> None:
        self._kv = kv
        self._ttl = lease_seconds

    @staticmethod
    def _key(tenant_id: uuid.UUID, instrument: str) -> str:
        return f"sf:{tenant_id}:{instrument}"

    async def try_acquire(self, tenant_id: uuid.UUID, instrument: str, holder: uuid.UUID) -> bool:
        return await self._kv.set_if_absent(
            self._key(tenant_id, instrument), str(holder), ttl=self._ttl
        )

    async def heartbeat(self, tenant_id: uuid.UUID, instrument: str, holder: uuid.UUID) -> bool:
        return await self._kv.refresh_if_owner(
            self._key(tenant_id, instrument), str(holder), ttl=self._ttl
        )

    async def release(self, tenant_id: uuid.UUID, instrument: str, holder: uuid.UUID) -> bool:
        return await self._kv.release_if_owner(self._key(tenant_id, instrument), str(holder))

    async def holder(self, tenant_id: uuid.UUID, instrument: str) -> uuid.UUID | None:
        value = await self._kv.get(self._key(tenant_id, instrument))
        return uuid.UUID(value) if value else None
