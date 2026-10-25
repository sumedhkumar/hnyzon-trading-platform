"""Where the exact prompt context of a decision is kept (NFR reproducibility): stored by hash, referenced from the decision.

``context_hash`` alone proves WHAT was sent; the archived copy lets a person re-read it. Self-host uses a directory, the
SaaS edition will use the S3-compatible object store behind the same two methods.
"""

from __future__ import annotations

import gzip
import json
import uuid
from pathlib import Path
from typing import Protocol


class ContextArchive(Protocol):
    async def put(
        self, tenant_id: uuid.UUID, context_hash: str, payload: dict[str, object]
    ) -> str: ...

    async def get(self, ref: str) -> dict[str, object] | None: ...


class InMemoryArchive:
    def __init__(self) -> None:
        self._items: dict[str, dict[str, object]] = {}

    async def put(self, tenant_id: uuid.UUID, context_hash: str, payload: dict[str, object]) -> str:
        ref = f"mem:{tenant_id}/{context_hash}"
        self._items.setdefault(ref, payload)
        return ref

    async def get(self, ref: str) -> dict[str, object] | None:
        return self._items.get(ref)


class FileArchive:
    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, tenant_id: uuid.UUID, context_hash: str) -> Path:
        if not context_hash.isalnum():
            raise ValueError("context hash must be alphanumeric")
        return self._root / str(tenant_id) / f"{context_hash}.json.gz"

    async def put(self, tenant_id: uuid.UUID, context_hash: str, payload: dict[str, object]) -> str:
        path = self._path(tenant_id, context_hash)
        if not path.exists():  # content-addressed: identical context is stored once
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                gzip.compress(json.dumps(payload, sort_keys=True, default=str).encode())
            )
        return f"file:{tenant_id}/{context_hash}"

    async def get(self, ref: str) -> dict[str, object] | None:
        scheme, _, rest = ref.partition(":")
        if scheme != "file" or "/" not in rest:
            return None
        tenant, _, digest = rest.partition("/")
        try:
            path = self._path(uuid.UUID(tenant), digest)
        except ValueError:
            return None
        if not path.exists():
            return None
        data: dict[str, object] = json.loads(gzip.decompress(path.read_bytes()))
        return data
