# ADR 0005: Key-value abstraction for rate limits, dedupe markers, leases and nonces

* Status: accepted
* Context: the trigger pipeline needs atomic counters with TTL, set-if-absent locks, owner-checked lease
  refresh/release, and pub/sub, shared across API workers; the SQLite self-host edition has one process and no Redis.
* Decision: a small `KeyValueStore` Protocol (`incr`, `set_if_absent`, `get`, `delete`, `ttl`,
  `refresh_if_owner`, `release_if_owner`) with `InMemoryKV` (Clock-driven) and `RedisKV` (Lua scripts for the
  atomic compound operations). One conformance suite runs against both; the Redis half runs when `TEST_REDIS_URL`
  is set and is mandatory in CI. `EventBus` and `TaskQueue` follow the same pattern (in-memory + Redis/Arq).
* Dedupe: the **database** unique constraint `(tenant_id, dedupe_key)` is the source of truth; the KV "seen"
  marker only skips repeated round trips and a lost marker can never cause a duplicate.
* Single-flight: a lease key per `(tenant, instrument)` with TTL 180 s, heartbeat every 60 s and owner-checked
  release; a crashed holder frees itself on expiry.
* Consequences: with the in-memory KV, rate limits and leases are **per process**: fine for the single-node
  edition, wrong for several API workers (use Redis). `Dispatcher.recover` re-enqueues unfinished rows after a
  crash because the in-memory queue is lost on restart; at-least-once delivery relies on handler idempotency.
